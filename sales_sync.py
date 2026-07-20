from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from .crm import CRMConnector
from .crm_mcp import CRMIntegrationRegistry
from .database import StateStore, now_iso
from .privacy import redact
from .sales import (
    ENTITY_TABLES,
    SalesActivityInput,
    SalesDealInput,
    SalesOrganizationInput,
    SalesPersonInput,
    SalesRecordService,
    canonical_json,
)


SYNC_ENTITIES = {"person", "organization", "lead", "deal", "pipeline", "stage", "product", "activity", "document"}
SYSTEM_FIELDS = {"company_id", "created_at", "updated_at", "deleted_at"}
RELATION_FIELDS = {
    "lead": (("person_id", "person"), ("organization_id", "organization")),
    "deal": (
        ("pipeline_id", "pipeline"), ("stage_id", "stage"),
        ("person_id", "person"), ("organization_id", "organization"),
    ),
    "activity": (
        ("person_id", "person"), ("organization_id", "organization"),
        ("lead_id", "lead"), ("deal_id", "deal"),
    ),
    "stage": (("pipeline_id", "pipeline"),),
}


def payload_hash(value: Mapping[str, Any]) -> str:
    clean = {key: item for key, item in value.items() if not key.startswith("_")}
    return hashlib.sha256(canonical_json(clean).encode("utf-8")).hexdigest()


def deterministic_id(company_id: str, provider_id: str, entity_type: str, external_id: str) -> str:
    digest = hashlib.sha256(
        "\x1f".join((company_id, provider_id, entity_type, external_id)).encode("utf-8")
    ).hexdigest()[:24]
    return "{}-{}".format(entity_type, digest)


@dataclass(frozen=True)
class SyncResult:
    operation_id: str
    status: str
    entity_type: str
    external_id: str
    local_id: str = ""
    conflict_id: str = ""
    replayed: bool = False


class SalesSyncService:
    """Tenant-scoped CRM delta, webhook, outbound, and reconciliation engine."""

    def __init__(
        self,
        state: StateStore,
        company_id: str = "gestion-velora",
        crm_manifest: str = "config/crm-integrations.json",
    ) -> None:
        self.state = state
        self.company_id = company_id
        self.sales = SalesRecordService(state, company_id)
        self.registry = CRMIntegrationRegistry(crm_manifest)
        self.connector = CRMConnector(state, company_id, crm_manifest)

    def apply_delta_page(
        self,
        provider_id: str,
        entity_type: str,
        records: Iterable[Mapping[str, Any]],
        cursor: str,
        watermark_at: str = "",
        source: str = "delta",
    ) -> Dict[str, Any]:
        self._manifest(provider_id, entity_type)
        timestamp = now_iso()
        self._set_cursor(provider_id, entity_type, status="running", started_at=timestamp)
        results: List[SyncResult] = []
        for record in records:
            try:
                results.append(self.apply_remote(provider_id, entity_type, dict(record), source))
            except Exception as exc:
                raw = dict(record)
                skippable = "already bound to different arguments" in str(exc)
                operation_id = "sync-in:{}:{}:{}:invalid:{}".format(
                    provider_id, entity_type, source, payload_hash(raw)[:16],
                )
                self._begin_operation(
                    operation_id, provider_id, "inbound", entity_type, "upsert",
                    payload_hash(raw),
                )
                self._finish_operation(operation_id, "failed", error=redact(str(exc)))
                results.append(SyncResult(operation_id, "skipped" if skippable else "failed", entity_type, ""))
        unapplied = [item for item in results if item.status in ("failed", "skipped")]
        if unapplied:
            # "skipped" records were never applied either, so advancing the cursor past
            # them would drop them permanently — they are never re-fetched.
            self._set_cursor(
                provider_id, entity_type, status="failed",
                error="{} record(s) were not applied".format(len(unapplied)),
            )
        else:
            self._set_cursor(
                provider_id, entity_type, status="idle", cursor=cursor,
                watermark_at=watermark_at or timestamp, completed_at=now_iso(), error="",
            )
        return {
            "company_id": self.company_id,
            "provider_id": provider_id,
            "entity_type": entity_type,
            "cursor": cursor,
            "results": [item.__dict__ for item in results],
            "advanced": not any(item.status == "failed" for item in results),
        }

    def apply_remote(
        self,
        provider_id: str,
        entity_type: str,
        record: Dict[str, Any],
        source: str = "delta",
        force: bool = False,
    ) -> SyncResult:
        manifest = self._manifest(provider_id, entity_type)
        external_id = self._external_id(manifest, entity_type, record)
        remote_hash = payload_hash(record)
        version = str(record.get("_version") or record.get("update_time") or remote_hash[:16])
        event_id = str(record.get("_event_id") or "{}:{}".format(external_id, version))
        operation_id = "sync-in:{}:{}:{}:{}".format(provider_id, entity_type, source, event_id)
        prior = self._operation(operation_id)
        if prior and prior["status"] in {"succeeded", "conflict"}:
            if (
                prior["provider_id"] != provider_id
                or prior["entity_type"] != entity_type
                or prior["direction"] != "inbound"
                or prior["external_id"] != external_id
                or prior["payload_hash"] != remote_hash
            ):
                raise ValueError("Sync operation ID is already bound to different arguments")
            conflict_id = self._operation_conflict(operation_id)
            if prior["status"] == "conflict" and not conflict_id:
                open_conflicts = self.state.rows(
                    """SELECT conflict_id FROM sales_sync_conflicts WHERE company_id=? AND provider_id=?
                    AND entity_type=? AND external_id=? AND status='open'
                    ORDER BY detected_at DESC LIMIT 1""",
                    (self.company_id, provider_id, entity_type, external_id),
                )
                conflict_id = open_conflicts[0]["conflict_id"] if open_conflicts else ""
            return SyncResult(
                operation_id, prior["status"], entity_type, external_id,
                prior["local_id"], conflict_id, True,
            )
        self._begin_operation(
            operation_id, provider_id, "inbound", entity_type,
            "delete" if record.get("_deleted") or record.get("deleted") else "upsert",
            remote_hash, external_id=external_id, input_value=record,
        )
        self._mark_attempt(operation_id)
        try:
            reference = self._external_ref(provider_id, entity_type, external_id)
            local_id = str(reference.get("local_id") or "") if reference else ""
            if not local_id:
                local_id = self._resolve_identity(provider_id, entity_type, external_id, record)
            stage_scope = self._stage_pipeline(provider_id, {}, record) if entity_type == "stage" else ""
            local = self._record(entity_type, local_id, stage_scope)
            if local_id and local:
                bound = self.state.rows(
                    """SELECT external_id FROM sales_external_refs WHERE company_id=? AND provider_id=?
                    AND entity_type=? AND local_id=?""",
                    (self.company_id, provider_id, entity_type, local_id),
                )
                if bound and str(bound[0]["external_id"]) != external_id:
                    conflict_id = self._record_conflict(
                        operation_id, provider_id, entity_type, local_id, external_id,
                        reference or {}, local, record, remote_hash,
                    )
                    self._finish_operation(operation_id, "conflict", local_id=local_id)
                    return SyncResult(operation_id, "conflict", entity_type, external_id, local_id, conflict_id)
            if reference and local and not force and self._has_conflict(reference, local, remote_hash):
                conflict_id = self._record_conflict(
                    operation_id, provider_id, entity_type, local_id, external_id,
                    reference, local, record, remote_hash,
                )
                self._finish_operation(operation_id, "conflict", local_id=local_id)
                return SyncResult(operation_id, "conflict", entity_type, external_id, local_id, conflict_id)
            if record.get("_deleted") or record.get("deleted"):
                self._apply_tombstone(provider_id, entity_type, external_id, local_id, remote_hash, record)
            else:
                canonical = self._canonical_fields(manifest, entity_type, record)
                local_id = self._upsert_local(entity_type, local_id, canonical, record, provider_id)
                if entity_type == "stage":
                    current = self._record(entity_type, local_id, stage_scope) or self.sales.get(entity_type, local_id)
                else:
                    current = self.sales.get(entity_type, local_id)
                self.sales.set_external_ref(
                    provider_id, entity_type, local_id, external_id,
                    remote_version=version,
                    remote_updated_at=str(record.get("update_time") or record.get("_updated_at") or "") or None,
                    payload_hash=remote_hash,
                    metadata={"local_hash": self._local_hash(current), "source": source},
                )
                self.sales.record_provenance(
                    entity_type, local_id, "sync.inbound", "crm", event_id,
                    {"provider_id": provider_id, "payload_hash": remote_hash},
                )
            self._finish_operation(
                operation_id, "succeeded", local_id=local_id,
                result={"external_id": external_id, "local_id": local_id, "version": version},
            )
            return SyncResult(operation_id, "succeeded", entity_type, external_id, local_id)
        except Exception as exc:
            self._finish_operation(operation_id, "failed", error=redact(str(exc)))
            return SyncResult(operation_id, "failed", entity_type, external_id)

    def enqueue_outbound(
        self,
        provider_id: str,
        entity_type: str,
        local_id: str,
        action: str = "upsert",
        operation_id: str = "",
    ) -> Dict[str, Any]:
        if action not in {"upsert", "delete", "restore"}:
            raise ValueError("Unsupported sync action")
        record = self.sales.get(entity_type, local_id)
        reference = self.state.rows(
            """SELECT * FROM sales_external_refs WHERE company_id=? AND provider_id=?
            AND entity_type=? AND local_id=?""",
            (self.company_id, provider_id, entity_type, local_id),
        )
        external_id = str(reference[0]["external_id"] if reference else "")
        operation_id = operation_id or "sync-out:{}:{}:{}:{}".format(
            provider_id, entity_type, local_id, self._local_hash(record)[:16],
        )
        self._begin_operation(
            operation_id, provider_id, "outbound", entity_type, action,
            self._local_hash(record), local_id=local_id, external_id=external_id,
            input_value=record,
        )
        return self._operation(operation_id)

    def execute_outbound(self, operation_id: str, approval_id: str = "") -> Dict[str, Any]:
        operation = self._required_operation(operation_id, "outbound")
        if operation["status"] == "succeeded":
            result = json.loads(operation["result_json"] or "{}")
            return {"operation": operation, "result": result, "replayed": True}
        entity_type = operation["entity_type"]
        action = operation["action"]
        provider_action = "delete" if action == "delete" else "update" if operation["external_id"] else "create"
        plan = self.connector.plan_operation(operation["provider_id"], entity_type, provider_action)
        if not plan["supported"]:
            self._finish_operation(operation_id, "failed", error="Provider operation is unsupported")
            raise ValueError("Provider operation is unsupported")
        record = self.sales.get(entity_type, operation["local_id"])
        arguments = self._provider_payload(operation["provider_id"], entity_type, record)
        arguments["operation_id"] = operation_id
        if operation["external_id"]:
            arguments["id"] = operation["external_id"]
        with self.state.connect() as connection:
            connection.execute(
                """UPDATE sales_sync_operations SET status='running',attempts=attempts+1,
                approval_id=?,updated_at=? WHERE company_id=? AND operation_id=?""",
                (approval_id, now_iso(), self.company_id, operation_id),
            )
        try:
            call = self.connector.call(
                operation["provider_id"], plan["tool"], arguments, approval_id=approval_id,
            )
            if not call.executed:
                with self.state.connect() as connection:
                    connection.execute(
                        """UPDATE sales_sync_operations SET status='pending',approval_id=?,updated_at=?
                        WHERE company_id=? AND operation_id=?""",
                        (call.approval_id, now_iso(), self.company_id, operation_id),
                    )
                return {"operation": self._operation(operation_id), "approval_id": call.approval_id, "executed": False}
            self._sync_outbound_reference(operation, record, call.result)
            self._finish_operation(operation_id, "succeeded", result=call.result)
            return {"operation": self._operation(operation_id), "result": call.result, "executed": True, "replayed": call.replayed}
        except Exception as exc:
            self._finish_operation(operation_id, "failed", error=redact(str(exc)))
            raise

    def resolve_conflict(
        self,
        conflict_id: str,
        resolution: str,
        resolved_by: str,
        merged_fields: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        rows = self.state.rows(
            "SELECT * FROM sales_sync_conflicts WHERE company_id=? AND conflict_id=?",
            (self.company_id, conflict_id),
        )
        if not rows or rows[0]["status"] != "open":
            raise ValueError("Open sync conflict not found")
        conflict = rows[0]
        if resolution not in {"accept_remote", "keep_local", "merge"}:
            raise ValueError("Unsupported conflict resolution")
        outbound_operation_id = ""
        if resolution == "accept_remote":
            remote = json.loads(conflict["remote_json"])
            result = self.apply_remote(
                conflict["provider_id"], conflict["entity_type"],
                {**remote, "_event_id": "resolution:{}".format(conflict_id)},
                source="conflict_resolution", force=True,
            )
            if result.status != "succeeded":
                raise RuntimeError("Remote conflict resolution did not apply")
        elif resolution == "merge":
            if not merged_fields:
                raise ValueError("Merged fields are required")
            self._update_local(
                conflict["entity_type"], conflict["local_id"], dict(merged_fields), dict(merged_fields),
            )
            outbound_operation_id = "sync-resolution:{}:merge".format(conflict_id)
            self.enqueue_outbound(
                conflict["provider_id"], conflict["entity_type"], conflict["local_id"],
                operation_id=outbound_operation_id,
            )
            self._refresh_reference_baseline(conflict)
        else:
            outbound_operation_id = "sync-resolution:{}:keep-local".format(conflict_id)
            self.enqueue_outbound(
                conflict["provider_id"], conflict["entity_type"], conflict["local_id"],
                operation_id=outbound_operation_id,
            )
            self._refresh_reference_baseline(conflict)
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """UPDATE sales_sync_conflicts SET status='resolved',resolution=?,
                resolution_json=?,resolved_at=?,resolved_by=?
                WHERE company_id=? AND conflict_id=?""",
                (
                    resolution, canonical_json(merged_fields or {}), timestamp, redact(resolved_by),
                    self.company_id, conflict_id,
                ),
            )
        self.state.record_audit(
            "crm.sync.conflict.resolve", "sales_sync_conflict", conflict_id, {},
            {"resolution": resolution, "resolved_by": redact(resolved_by)},
            actor=redact(resolved_by), company_id=self.company_id,
        )
        result_row = self.state.rows(
            "SELECT * FROM sales_sync_conflicts WHERE conflict_id=? AND company_id=?",
            (conflict_id, self.company_id),
        )[0]
        result_row["outbound_operation_id"] = outbound_operation_id
        return result_row

    def _refresh_reference_baseline(self, conflict: Dict[str, Any]) -> None:
        reference = self._external_ref(
            conflict["provider_id"], conflict["entity_type"], conflict["external_id"],
        )
        if not reference:
            return
        current = self._record(conflict["entity_type"], conflict["local_id"])
        if not current:
            return
        metadata = json.loads(reference.get("metadata_json") or "{}")
        metadata["local_hash"] = self._local_hash(current)
        with self.state.connect() as connection:
            connection.execute(
                """UPDATE sales_external_refs SET metadata_json=?,updated_at=?
                WHERE company_id=? AND provider_id=? AND entity_type=? AND external_id=?""",
                (
                    canonical_json(metadata), now_iso(), self.company_id,
                    conflict["provider_id"], conflict["entity_type"], conflict["external_id"],
                ),
            )

    def pull(self, provider_id: str, entity_type: str, limit: int = 100) -> Dict[str, Any]:
        if limit < 1 or limit > 500:
            raise ValueError("Sync page size must be between 1 and 500")
        manifest = self._manifest(provider_id, entity_type)
        plan = self.connector.plan_operation(provider_id, entity_type, "list")
        if not plan["supported"] or not plan["read_only"]:
            raise ValueError("Provider does not declare a read-only list operation")
        cursors = self.state.rows(
            """SELECT * FROM sales_sync_cursors WHERE company_id=? AND provider_id=?
            AND entity_type=?""",
            (self.company_id, provider_id, entity_type),
        )
        current_cursor = str(cursors[0]["cursor"] if cursors else "")
        arguments: Dict[str, Any] = {"limit": limit}
        cursor_parameter = str(manifest.pagination.get("cursor_parameter") or "cursor")
        if current_cursor:
            arguments[cursor_parameter] = current_cursor
        call = self.connector.call(provider_id, plan["tool"], arguments)
        if not call.executed or not call.read_only:
            raise RuntimeError("Provider delta read did not execute")
        payload = self._provider_result(call.result)
        records = payload.get("data") or payload.get("items") or []
        if not isinstance(records, list):
            raise ValueError("Provider list response must contain a record list")
        additional = payload.get("additional_data") or payload.get("pagination") or {}
        next_cursor = str(
            additional.get("next_cursor")
            or (additional.get("pagination") or {}).get("next_cursor")
            or payload.get("next_cursor")
            or current_cursor
        )
        return self.apply_delta_page(
            provider_id, entity_type, records, next_cursor,
            watermark_at=str(payload.get("watermark_at") or now_iso()), source="delta",
        )

    def ingest_webhook(
        self,
        provider_id: str,
        entity_type: str,
        event_id: str,
        record: Dict[str, Any],
        action: str = "upsert",
        verified: bool = False,
    ) -> SyncResult:
        if not verified:
            raise PermissionError("Verified provider webhook is required")
        if not event_id.strip():
            raise ValueError("Webhook event ID is required")
        value = dict(record)
        value["_event_id"] = event_id
        if action == "delete":
            value["_deleted"] = True
        elif action != "upsert":
            raise ValueError("Unsupported webhook action")
        return self.apply_remote(provider_id, entity_type, value, "webhook")

    def retry(self, operation_id: str, approval_id: str = "") -> Dict[str, Any]:
        operation = self._operation(operation_id)
        if not operation:
            raise ValueError("Sync operation not found")
        if operation["status"] == "succeeded":
            return {"operation": operation, "replayed": True}
        if operation["direction"] == "outbound":
            return self.execute_outbound(operation_id, approval_id or operation["approval_id"])
        value = json.loads(operation.get("input_json") or "{}")
        if ":invalid:" in operation_id or not value:
            raise ValueError(
                "Sync operation {} stored an invalid or empty inbound record and is not retryable".format(operation_id)
            )
        result = self.apply_remote(
            operation["provider_id"], operation["entity_type"], value,
            "webhook" if ":webhook:" in operation_id else "delta",
        )
        return {"operation": self._operation(operation_id), "result": result.__dict__, "replayed": result.replayed}

    def report(self, provider_id: str = "") -> Dict[str, Any]:
        clause = " AND provider_id=?" if provider_id else ""
        parameters: Tuple[Any, ...] = (self.company_id, provider_id) if provider_id else (self.company_id,)
        operations = self.state.rows(
            """SELECT status,COUNT(*) AS count FROM sales_sync_operations
            WHERE company_id=?{} GROUP BY status""".format(clause), parameters,
        )
        return {
            "company_id": self.company_id,
            "provider_id": provider_id,
            "operations": {row["status"]: row["count"] for row in operations},
            "attempted": sum(row["count"] for row in operations),
            "accounted": sum(row["count"] for row in operations),
            "open_conflicts": self.state.rows(
                "SELECT COUNT(*) AS count FROM sales_sync_conflicts WHERE company_id=?{} AND status='open'".format(clause),
                parameters,
            )[0]["count"],
            "tombstones": self.state.rows(
                "SELECT COUNT(*) AS count FROM sales_sync_tombstones WHERE company_id=?{}".format(clause), parameters,
            )[0]["count"],
            "cursors": self.state.rows(
                "SELECT * FROM sales_sync_cursors WHERE company_id=?{} ORDER BY provider_id,entity_type".format(clause),
                parameters,
            ),
        }

    @staticmethod
    def _provider_result(result: Dict[str, Any]) -> Dict[str, Any]:
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        for item in result.get("content") or []:
            if item.get("type") != "text":
                continue
            try:
                value = json.loads(item.get("text") or "{}")
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
        raise ValueError("Provider returned no structured CRM data")

    def _sync_outbound_reference(
        self, operation: Dict[str, Any], record: Dict[str, Any], result: Dict[str, Any],
    ) -> None:
        if operation["action"] == "delete":
            return
        entity_type = operation["entity_type"]
        try:
            payload = self._provider_result(result)
        except ValueError:
            payload = {}
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        external_id = str(operation["external_id"] or "")
        if not external_id:
            manifest = self.connector.adapters.manifest(operation["provider_id"])
            provider_key = manifest.resources.get(entity_type, {}).get("field_mappings", {}).get(
                ENTITY_TABLES[entity_type][1], "id",
            )
            external_id = str(data.get(provider_key) or data.get("id") or "")
            if not external_id:
                raise ValueError("Provider result is missing the created record ID")
        reference = self._external_ref(operation["provider_id"], entity_type, external_id)
        remote_hash = payload_hash(data) if data else str(reference.get("payload_hash") or "")
        self.sales.set_external_ref(
            operation["provider_id"], entity_type, operation["local_id"], external_id,
            remote_version=str(data.get("update_time") or reference.get("remote_version") or ""),
            remote_updated_at=str(data.get("update_time") or "") or None,
            payload_hash=remote_hash,
            metadata={"local_hash": self._local_hash(record), "source": "outbound"},
        )

    def _manifest(self, provider_id: str, entity_type: str) -> Any:
        manifest = self.connector.adapters.manifest(provider_id)
        if entity_type not in SYNC_ENTITIES or entity_type not in manifest.resources:
            raise ValueError("Entity is not declared syncable by this provider")
        return manifest

    def _external_id(self, manifest: Any, entity_type: str, record: Dict[str, Any]) -> str:
        key_name = ENTITY_TABLES[entity_type][1]
        provider_key = manifest.resources[entity_type].get("field_mappings", {}).get(key_name, "id")
        value = str(record.get(provider_key) or record.get("id") or "")
        if not value:
            raise ValueError("Remote record is missing its provider ID")
        return value

    def _canonical_fields(self, manifest: Any, entity_type: str, record: Dict[str, Any]) -> Dict[str, Any]:
        mappings = manifest.resources[entity_type].get("field_mappings", {})
        result = {canonical: record[provider] for canonical, provider in mappings.items() if provider in record}
        result.pop(ENTITY_TABLES[entity_type][1], None)
        return result

    def _provider_payload(self, provider_id: str, entity_type: str, record: Dict[str, Any]) -> Dict[str, Any]:
        manifest = self.connector.adapters.manifest(provider_id)
        mappings = manifest.resources[entity_type].get("field_mappings", {})
        payload = {
            provider: record[canonical]
            for canonical, provider in mappings.items()
            if canonical in record and canonical != ENTITY_TABLES[entity_type][1] and record[canonical] is not None
        }
        relations = {name: relation for name, relation in RELATION_FIELDS.get(entity_type, ())}
        for canonical, provider in mappings.items():
            relation = relations.get(canonical)
            if relation and payload.get(provider):
                payload[provider] = self._relation_external_id(provider_id, relation, payload[provider])
        return payload

    def _relation_external_id(self, provider_id: str, relation: str, value: Any) -> str:
        local_id = str(value)
        rows = self.state.rows(
            """SELECT external_id FROM sales_external_refs WHERE company_id=? AND provider_id=?
            AND entity_type=? AND local_id=?""",
            (self.company_id, provider_id, relation, local_id),
        )
        if rows:
            return str(rows[0]["external_id"])
        raise ValueError(
            "Local {} {} has no external mapping for provider {}; sync it first".format(
                relation, local_id, provider_id,
            )
        )

    def _resolve_identity(
        self, provider_id: str, entity_type: str, external_id: str, record: Dict[str, Any],
    ) -> str:
        if entity_type == "person":
            emails = record.get("email") or record.get("emails") or []
            if isinstance(emails, str):
                emails = [emails]
            candidates = []
            for item in emails:
                value = item.get("value") if isinstance(item, dict) else item
                if value:
                    candidates.extend(self.state.rows(
                        """SELECT person_id FROM sales_person_channels WHERE company_id=?
                        AND channel_type='email' AND normalized_value=?""",
                        (self.company_id, str(value).strip().lower()),
                    ))
            ids = sorted({row["person_id"] for row in candidates})
            if len(ids) == 1:
                return ids[0]
            if len(ids) > 1:
                raise ValueError("Ambiguous person identity")
        if entity_type == "organization" and record.get("primary_domain"):
            matches = self.state.rows(
                """SELECT organization_id FROM sales_organizations
                WHERE company_id=? AND primary_domain=? AND deleted_at IS NULL""",
                (self.company_id, str(record["primary_domain"]).strip().lower()),
            )
            if len(matches) == 1:
                return matches[0]["organization_id"]
            if len(matches) > 1:
                raise ValueError("Ambiguous organization identity")
        return deterministic_id(self.company_id, provider_id, entity_type, external_id)

    def _upsert_local(
        self, entity_type: str, local_id: str, fields: Dict[str, Any],
        remote: Dict[str, Any], provider_id: str,
    ) -> str:
        stage_scope = self._stage_pipeline(provider_id, fields, remote) if entity_type == "stage" else ""
        if self._record(entity_type, local_id, stage_scope):
            self._update_local(entity_type, local_id, fields, remote, provider_id)
            return local_id
        if entity_type in {"lead", "deal", "activity"}:
            self._translate_relations(provider_id, entity_type, fields)
        provenance = {"provider_payload_hash": payload_hash(remote)}
        if entity_type == "person":
            name = str(fields.pop("display_name", "") or remote.get("name") or "CRM person")
            self.sales.create_person(SalesPersonInput(
                person_id=local_id, display_name=name,
                first_name=str(fields.pop("first_name", "")), last_name=str(fields.pop("last_name", "")),
                preferred_language=str(fields.pop("preferred_language", "")),
                owner_id=str(fields.pop("owner_id", "")), custom_fields=fields, provenance=provenance,
            ))
            emails = remote.get("email") or remote.get("emails") or []
            if isinstance(emails, str):
                emails = [emails]
            for index, item in enumerate(emails):
                value = item.get("value") if isinstance(item, dict) else item
                if value:
                    self.sales.add_person_channel(local_id, "email", str(value), primary=index == 0, provenance=provenance)
        elif entity_type == "organization":
            self.sales.create_organization(SalesOrganizationInput(
                organization_id=local_id, name=str(fields.pop("name", "") or remote.get("name") or "CRM organization"),
                legal_name=str(fields.pop("legal_name", "")), website=str(fields.pop("website", "")),
                primary_domain=str(fields.pop("primary_domain", "")), owner_id=str(fields.pop("owner_id", "")),
                address=fields.pop("address", {}) if isinstance(fields.get("address", {}), dict) else {},
                custom_fields=fields, provenance=provenance,
            ))
        elif entity_type == "lead":
            self.sales.create_lead(
                str(fields.pop("title", "") or remote.get("title") or "CRM lead"), lead_id=local_id,
                person_id=fields.pop("person_id", None), organization_id=fields.pop("organization_id", None),
                owner_id=str(fields.pop("owner_id", "")), source_name="crm:{}".format(provider_id),
                score=fields.pop("score", None), expected_value_minor=fields.pop("expected_value_minor", None),
                currency=str(fields.pop("currency", "CAD")), custom_fields=fields, provenance=provenance,
            )
        elif entity_type == "deal":
            self.sales.create_deal(SalesDealInput(
                title=str(fields.pop("title", "") or remote.get("title") or "CRM deal"),
                deal_id=local_id, pipeline_id=str(fields.pop("pipeline_id", "") or ""),
                stage_id=str(fields.pop("stage_id", "") or ""),
                person_id=fields.pop("person_id", None), organization_id=fields.pop("organization_id", None),
                owner_id=str(fields.pop("owner_id", "")), value_minor=fields.pop("value_minor", None),
                currency=str(fields.pop("currency", "CAD")),
                probability=self._normalize_probability(fields.pop("probability", None)),
                expected_close_at=fields.pop("expected_close_at", None), custom_fields=fields, provenance=provenance,
            ))
        elif entity_type == "activity":
            self.sales.create_activity(SalesActivityInput(
                activity_id=local_id, activity_type=str(fields.pop("activity_type", remote.get("type") or "task")),
                subject=str(fields.pop("subject", "") or remote.get("subject") or "CRM activity"),
                owner_id=str(fields.pop("owner_id", "")), person_id=fields.pop("person_id", None),
                organization_id=fields.pop("organization_id", None), lead_id=fields.pop("lead_id", None),
                deal_id=fields.pop("deal_id", None), due_at=fields.pop("due_at", None),
                starts_at=fields.pop("starts_at", None), ends_at=fields.pop("ends_at", None),
                metadata=fields, provenance=provenance,
            ))
        elif entity_type == "product":
            self.sales.create_product(
                str(fields.pop("name", "") or remote.get("name") or "CRM product"), product_id=local_id,
                code=str(fields.pop("code", "")), unit_price_minor=fields.pop("unit_price_minor", None),
                currency=str(fields.pop("currency", "CAD")), provenance=provenance,
            )
        elif entity_type == "document":
            external_id = str(remote.get("id") or remote.get("document_id") or "")
            linked_deal = str(
                fields.pop("deal_id", "") or fields.pop("linked_deal_id", "") or remote.get("deal_id") or ""
            )
            deal_ref = self._external_ref(provider_id, "deal", linked_deal) if linked_deal else {}
            deal_id = str(deal_ref.get("local_id") or linked_deal)
            if deal_id and not self._record("deal", deal_id):
                deal_id = ""
            file_name = redact(str(
                fields.pop("file_name", "") or fields.pop("title", "") or remote.get("name") or "CRM document"
            ))[:240]
            metadata = {
                "file_name": file_name,
                "content_type": str(remote.get("content_type") or remote.get("mime_type") or "")[:160],
                "size_bytes": max(0, int(remote.get("size") or remote.get("size_bytes") or 0)),
                "description": redact(str(remote.get("description") or ""))[:500],
            }
            document_type = str(remote.get("document_type") or "file").lower()
            status = str(remote.get("status") or "review").lower()
            if status not in {"draft", "review", "shared", "opened", "signed", "declined", "expired", "archived"}:
                status = "review"
            timestamp = now_iso()
            with self.state.connect() as connection:
                connection.execute(
                    """INSERT INTO sales_documents(
                    company_id,document_id,document_type,title,status,deal_id,storage_provider,
                    storage_ref,version,metadata_json,provenance_json,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        self.company_id, local_id, document_type[:80], file_name, status,
                        deal_id or None, provider_id, external_id,
                        max(1, int(remote.get("version") or 1)), canonical_json(metadata),
                        canonical_json(provenance), timestamp, timestamp,
                    ),
                )
        elif entity_type == "pipeline":
            timestamp = now_iso()
            with self.state.connect() as connection:
                connection.execute(
                    """INSERT INTO sales_pipelines(
                    company_id,pipeline_id,name,entity_kind,status,default_currency,is_default,
                    custom_fields_json,created_at,updated_at)
                    VALUES(?,?,?,'deal','active',?,0,?,?,?)""",
                    (
                        self.company_id, local_id,
                        redact(str(fields.pop("name", "") or remote.get("name") or "CRM pipeline")),
                        str(fields.pop("default_currency", "CAD")), canonical_json(fields),
                        timestamp, timestamp,
                    ),
                )
        elif entity_type == "stage":
            pipeline_external = str(fields.pop("pipeline_id", "") or remote.get("pipeline_id") or "")
            pipeline_ref = self._external_ref(provider_id, "pipeline", pipeline_external)
            if not pipeline_ref:
                pipeline_ref = next(iter(self.state.rows(
                    """SELECT * FROM sales_external_refs WHERE company_id=? AND entity_type='pipeline'
                    AND external_id=? ORDER BY updated_at DESC LIMIT 1""",
                    (self.company_id, pipeline_external),
                )), {})
            if not pipeline_ref:
                raise ValueError("Stage references an unsynchronized pipeline")
            probability_value = self._normalize_probability(
                fields.pop("probability", remote.get("deal_probability"))
            )
            timestamp = now_iso()
            with self.state.connect() as connection:
                connection.execute(
                    """INSERT INTO sales_stages(
                    company_id,pipeline_id,stage_id,name,position,probability,terminal_outcome,
                    required_fields_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'[]',?,?)""",
                    (
                        self.company_id, pipeline_ref["local_id"], local_id,
                        redact(str(fields.pop("name", "") or remote.get("name") or "CRM stage")),
                        int(fields.pop("position", remote.get("order_nr") or 0)),
                        float(probability_value or 0.0),
                        str(fields.pop("terminal_outcome", "none")), timestamp, timestamp,
                    ),
                )
        else:
            raise ValueError("Remote create is not implemented for this entity")
        return local_id

    def _update_local(
        self, entity_type: str, local_id: str, fields: Dict[str, Any],
        remote: Dict[str, Any], provider_id: str = "",
    ) -> None:
        if entity_type == "document":
            file_name = redact(str(
                fields.get("file_name") or fields.get("title") or remote.get("name") or "CRM document"
            ))[:240]
            metadata = {
                "file_name": file_name,
                "content_type": str(remote.get("content_type") or remote.get("mime_type") or "")[:160],
                "size_bytes": max(0, int(remote.get("size") or remote.get("size_bytes") or 0)),
                "description": redact(str(remote.get("description") or ""))[:500],
            }
            status = str(remote.get("status") or "review").lower()
            if status not in {"draft", "review", "shared", "opened", "signed", "declined", "expired", "archived"}:
                status = "review"
            with self.state.connect() as connection:
                connection.execute(
                    """UPDATE sales_documents SET title=?,status=?,version=?,metadata_json=?,
                    provenance_json=?,updated_at=? WHERE company_id=? AND document_id=?""",
                    (
                        file_name, status, max(1, int(remote.get("version") or 1)),
                        canonical_json(metadata), canonical_json({"provider_payload_hash": payload_hash(remote)}),
                        now_iso(), self.company_id, local_id,
                    ),
                )
            return
        fields = dict(fields)
        if provider_id:
            self._translate_relations(provider_id, entity_type, fields)
        stage_pipeline = ""
        if entity_type == "stage":
            candidate = str(fields.pop("pipeline_id", "") or "")
            if not candidate and provider_id:
                candidate = self._stage_pipeline(provider_id, {}, remote)
            if candidate and self._record("pipeline", candidate):
                stage_pipeline = candidate
        table, key = ENTITY_TABLES[entity_type]
        columns = {row["name"] for row in self.state.rows("PRAGMA table_info({})".format(table))}
        if "address_json" in columns and isinstance(fields.get("address"), dict):
            fields["address_json"] = canonical_json(fields.pop("address"))
        allowed = {
            name: value for name, value in fields.items()
            if name in columns and name not in SYSTEM_FIELDS and name != key
        }
        if entity_type in {"deal", "stage"} and "probability" in allowed:
            probability_value = self._normalize_probability(allowed["probability"])
            if probability_value is None:
                allowed.pop("probability")
            else:
                allowed["probability"] = probability_value
        leftover = {
            name: value for name, value in fields.items()
            if name not in columns and name not in SYSTEM_FIELDS and name != key and name != "address"
        }
        if leftover:
            merge_column = "custom_fields_json" if "custom_fields_json" in columns else (
                "metadata_json" if "metadata_json" in columns else ""
            )
            if merge_column:
                current = self._record(entity_type, local_id, stage_pipeline)
                merged = json.loads(current.get(merge_column) or "{}") if current else {}
                merged.update(leftover)
                allowed[merge_column] = canonical_json(merged)
        if "provenance_json" in columns:
            allowed["provenance_json"] = canonical_json({"provider_payload_hash": payload_hash(remote)})
        allowed["updated_at"] = now_iso()
        if "deleted_at" in columns:
            allowed["deleted_at"] = None
        assignments = ",".join("{}=?".format(name) for name in allowed)
        clause = " AND pipeline_id=?" if stage_pipeline else ""
        parameters = tuple(allowed.values()) + (self.company_id, local_id)
        if stage_pipeline:
            parameters += (stage_pipeline,)
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE {} SET {} WHERE company_id=? AND {}=?{}".format(table, assignments, key, clause),
                parameters,
            )
        if entity_type == "person" and remote:
            emails = remote.get("email") or remote.get("emails") or []
            if isinstance(emails, str):
                emails = [emails]
            for index, item in enumerate(emails):
                value = item.get("value") if isinstance(item, dict) else item
                if not value:
                    continue
                existing_channel = self.state.rows(
                    """SELECT channel_id FROM sales_person_channels WHERE company_id=?
                    AND person_id=? AND channel_type='email' AND normalized_value=?""",
                    (self.company_id, local_id, str(value).strip().lower()),
                )
                if not existing_channel:
                    self.sales.add_person_channel(
                        local_id, "email", str(value), primary=index == 0,
                        provenance={"provider_payload_hash": payload_hash(remote)},
                    )

    def _apply_tombstone(
        self, provider_id: str, entity_type: str, external_id: str,
        local_id: str, remote_hash: str, record: Dict[str, Any],
    ) -> None:
        timestamp = str(record.get("_deleted_at") or record.get("update_time") or now_iso())
        if local_id:
            table, key = ENTITY_TABLES[entity_type]
            columns = {row["name"] for row in self.state.rows("PRAGMA table_info({})".format(table))}
            if "deleted_at" in columns:
                with self.state.connect() as connection:
                    connection.execute(
                        "UPDATE {} SET deleted_at=?,updated_at=? WHERE company_id=? AND {}=?".format(table, key),
                        (timestamp, now_iso(), self.company_id, local_id),
                    )
            elif entity_type == "document":
                with self.state.connect() as connection:
                    connection.execute(
                        """UPDATE sales_documents SET status='archived',updated_at=?
                        WHERE company_id=? AND document_id=?""",
                        (now_iso(), self.company_id, local_id),
                    )
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_sync_tombstones(
                company_id,provider_id,entity_type,external_id,local_id,remote_deleted_at,
                payload_hash,processed_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(company_id,provider_id,entity_type,external_id) DO UPDATE SET
                local_id=excluded.local_id,remote_deleted_at=excluded.remote_deleted_at,
                payload_hash=excluded.payload_hash,processed_at=excluded.processed_at""",
                (
                    self.company_id, provider_id, entity_type, external_id, local_id,
                    timestamp, remote_hash, now_iso(), now_iso(),
                ),
            )

    def _has_conflict(self, reference: Dict[str, Any], local: Dict[str, Any], remote_hash: str) -> bool:
        metadata = json.loads(reference.get("metadata_json") or "{}")
        base_local_hash = str(metadata.get("local_hash") or "")
        if not reference.get("payload_hash"):
            return False
        if remote_hash == reference["payload_hash"]:
            # Remote is unchanged (typically a webhook redelivery under a fresh event
            # id, which the operation-id guard does not dedupe). It carries no new
            # information, so applying it would silently overwrite any local edit made
            # since the last sync. Diverged local state is the only conflict here.
            return bool(base_local_hash) and self._local_hash(local) != base_local_hash
        if not base_local_hash:
            return bool(local)
        return self._local_hash(local) != base_local_hash

    def _record_conflict(
        self, operation_id: str, provider_id: str, entity_type: str, local_id: str,
        external_id: str, reference: Dict[str, Any], local: Dict[str, Any],
        remote: Dict[str, Any], remote_hash: str,
    ) -> str:
        existing = self.state.rows(
            """SELECT conflict_id FROM sales_sync_conflicts WHERE company_id=? AND provider_id=?
            AND entity_type=? AND external_id=? AND status='open'""",
            (self.company_id, provider_id, entity_type, external_id),
        )
        if existing:
            return existing[0]["conflict_id"]
        # conflict_id is a global primary key, but the operation id is built only from
        # provider/entity/external id — values that collide across tenants sharing a
        # database (CRM record ids are per-account). The company must be in the hash.
        conflict_id = "conflict-{}".format(
            hashlib.sha256("{}:{}".format(self.company_id, operation_id).encode()).hexdigest()[:24]
        )
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_sync_conflicts(
                conflict_id,company_id,provider_id,entity_type,local_id,external_id,
                base_hash,local_hash,remote_hash,local_json,remote_json,detected_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    conflict_id, self.company_id, provider_id, entity_type, local_id, external_id,
                    reference.get("payload_hash") or "", self._local_hash(local), remote_hash,
                    canonical_json(local), canonical_json(remote), now_iso(),
                ),
            )
        return conflict_id

    def _local_hash(self, record: Mapping[str, Any]) -> str:
        clean = {
            key: value for key, value in record.items()
            if key not in SYSTEM_FIELDS and key not in {"provenance_json"}
        }
        return payload_hash(clean)

    def _record(self, entity_type: str, local_id: str, pipeline_id: str = "") -> Dict[str, Any]:
        if not local_id:
            return {}
        table, key = ENTITY_TABLES[entity_type]
        query = "SELECT * FROM {} WHERE company_id=? AND {}=?".format(table, key)
        parameters: Tuple[Any, ...] = (self.company_id, local_id)
        if pipeline_id and entity_type == "stage":
            query += " AND pipeline_id=?"
            parameters += (pipeline_id,)
        rows = self.state.rows(query, parameters)
        return rows[0] if rows else {}

    @staticmethod
    def _normalize_probability(value: Any) -> Optional[float]:
        if value is None or value == "":
            return None
        number = float(value)
        return number / 100.0 if number > 1 else number

    def _relation_local_id(self, provider_id: str, entity_type: str, value: Any) -> str:
        external = str(value or "")
        if not external:
            return external
        reference = self._external_ref(provider_id, entity_type, external)
        if reference:
            return str(reference["local_id"])
        candidate = deterministic_id(self.company_id, provider_id, entity_type, external)
        if self._record(entity_type, candidate):
            return candidate
        # The related entity is not synced yet. Returning the raw external id here would
        # write a foreign id into a local relation column, referencing nothing and
        # breaking the later outbound translation. Drop the link instead.
        return ""

    def _translate_relations(self, provider_id: str, entity_type: str, fields: Dict[str, Any]) -> None:
        for name, relation in RELATION_FIELDS.get(entity_type, ()):
            if name != ENTITY_TABLES[entity_type][1] and fields.get(name):
                fields[name] = self._relation_local_id(provider_id, relation, fields[name])

    def _stage_pipeline(
        self, provider_id: str, fields: Mapping[str, Any], remote: Mapping[str, Any],
    ) -> str:
        external = str(fields.get("pipeline_id", "") or remote.get("pipeline_id") or "")
        if not external:
            return ""
        reference = self._external_ref(provider_id, "pipeline", external)
        if not reference:
            reference = next(iter(self.state.rows(
                """SELECT * FROM sales_external_refs WHERE company_id=? AND entity_type='pipeline'
                AND external_id=? ORDER BY updated_at DESC LIMIT 1""",
                (self.company_id, external),
            )), {})
        if reference:
            return str(reference["local_id"])
        return external if self._record("pipeline", external) else ""

    def _external_ref(self, provider_id: str, entity_type: str, external_id: str) -> Dict[str, Any]:
        rows = self.state.rows(
            """SELECT * FROM sales_external_refs WHERE company_id=? AND provider_id=?
            AND entity_type=? AND external_id=?""",
            (self.company_id, provider_id, entity_type, external_id),
        )
        return rows[0] if rows else {}

    def _begin_operation(
        self, operation_id: str, provider_id: str, direction: str, entity_type: str,
        action: str, value_hash: str, local_id: str = "", external_id: str = "",
        input_value: Optional[Dict[str, Any]] = None,
    ) -> None:
        timestamp = now_iso()
        existing = self._operation(operation_id)
        if existing and any((
            existing["provider_id"] != provider_id,
            existing["direction"] != direction,
            existing["entity_type"] != entity_type,
            existing["action"] != action,
            existing["payload_hash"] != value_hash,
            bool(local_id) and existing["local_id"] not in {"", local_id},
            bool(external_id) and existing["external_id"] not in {"", external_id},
        )):
            raise ValueError("Sync operation ID is already bound to different arguments")
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_sync_operations(
                company_id,operation_id,provider_id,direction,entity_type,action,local_id,
                external_id,payload_hash,input_json,status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,'pending',?,?)
                ON CONFLICT(company_id,operation_id) DO UPDATE SET
                updated_at=excluded.updated_at""",
                (
                    self.company_id, operation_id, provider_id, direction, entity_type,
                    action, local_id, external_id, value_hash,
                    canonical_json(input_value or {}), timestamp, timestamp,
                ),
            )

    def _mark_attempt(self, operation_id: str) -> None:
        with self.state.connect() as connection:
            connection.execute(
                """UPDATE sales_sync_operations SET status='running',attempts=attempts+1,updated_at=?
                WHERE company_id=? AND operation_id=?""",
                (now_iso(), self.company_id, operation_id),
            )

    def _finish_operation(
        self, operation_id: str, status: str, local_id: str = "",
        result: Optional[Dict[str, Any]] = None, error: str = "",
    ) -> None:
        with self.state.connect() as connection:
            connection.execute(
                """UPDATE sales_sync_operations SET status=?,local_id=CASE WHEN ?!='' THEN ? ELSE local_id END,
                result_json=?,last_error=?,updated_at=?,completed_at=CASE WHEN ? IN ('succeeded','conflict') THEN ? ELSE NULL END
                WHERE company_id=? AND operation_id=?""",
                (
                    status, local_id, local_id, canonical_json(result or {}), error,
                    now_iso(), status, now_iso(), self.company_id, operation_id,
                ),
            )

    def _operation(self, operation_id: str) -> Dict[str, Any]:
        rows = self.state.rows(
            "SELECT * FROM sales_sync_operations WHERE company_id=? AND operation_id=?",
            (self.company_id, operation_id),
        )
        return rows[0] if rows else {}

    def _required_operation(self, operation_id: str, direction: str) -> Dict[str, Any]:
        value = self._operation(operation_id)
        if not value or value["direction"] != direction:
            raise ValueError("Sync operation not found")
        return value

    def _operation_conflict(self, operation_id: str) -> str:
        rows = self.state.rows(
            """SELECT conflict_id FROM sales_sync_conflicts WHERE company_id=?
            AND conflict_id=?""",
            (self.company_id, "conflict-{}".format(hashlib.sha256(operation_id.encode()).hexdigest()[:24])),
        )
        return rows[0]["conflict_id"] if rows else ""

    def _set_cursor(
        self, provider_id: str, entity_type: str, status: str,
        cursor: Optional[str] = None, watermark_at: Optional[str] = None,
        started_at: Optional[str] = None, completed_at: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        existing = self.state.rows(
            """SELECT * FROM sales_sync_cursors WHERE company_id=? AND provider_id=? AND entity_type=?""",
            (self.company_id, provider_id, entity_type),
        )
        previous = existing[0] if existing else {}
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_sync_cursors(
                company_id,provider_id,entity_type,cursor,watermark_at,status,last_started_at,
                last_completed_at,last_error,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(company_id,provider_id,entity_type) DO UPDATE SET
                cursor=excluded.cursor,watermark_at=excluded.watermark_at,status=excluded.status,
                last_started_at=excluded.last_started_at,last_completed_at=excluded.last_completed_at,
                last_error=excluded.last_error,updated_at=excluded.updated_at""",
                (
                    self.company_id, provider_id, entity_type,
                    previous.get("cursor", "") if cursor is None else cursor,
                    previous.get("watermark_at") if watermark_at is None else watermark_at,
                    status,
                    previous.get("last_started_at") if started_at is None else started_at,
                    previous.get("last_completed_at") if completed_at is None else completed_at,
                    previous.get("last_error", "") if error is None else error,
                    now_iso(),
                ),
            )
