from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .database import StateStore, now_iso
from .privacy import redact


ENTITY_TABLES = {
    "person": ("sales_people", "person_id"),
    "organization": ("sales_organizations", "organization_id"),
    "pipeline": ("sales_pipelines", "pipeline_id"),
    "stage": ("sales_stages", "stage_id"),
    "lead": ("sales_leads", "lead_id"),
    "deal": ("sales_deals", "deal_id"),
    "product": ("sales_products", "product_id"),
    "activity": ("sales_activities", "activity_id"),
    "communication": ("sales_communications", "communication_id"),
    "document": ("sales_documents", "document_id"),
    "project": ("sales_projects", "project_id"),
}

ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def stable_id(prefix: str, value: str = "") -> str:
    result = value.strip() or "{}-{}".format(prefix, uuid.uuid4().hex)
    if not ID_PATTERN.match(result):
        raise ValueError("Invalid stable identifier")
    return result


def normalize_channel(channel_type: str, value: str) -> str:
    clean = value.strip()
    if not clean:
        raise ValueError("Channel value is required")
    if channel_type == "email":
        return clean.lower()
    if channel_type in ("phone", "whatsapp"):
        prefix = "+" if clean.startswith("+") else ""
        digits = re.sub(r"\D", "", clean)
        if not digits:
            raise ValueError("Phone channel must contain digits")
        return prefix + digits
    return re.sub(r"\s+", " ", clean).lower()


@dataclass(frozen=True)
class SalesPersonInput:
    display_name: str
    person_id: str = ""
    first_name: str = ""
    last_name: str = ""
    preferred_language: str = ""
    owner_id: str = ""
    custom_fields: Dict[str, Any] = field(default_factory=dict)
    provenance: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SalesOrganizationInput:
    name: str
    organization_id: str = ""
    legal_name: str = ""
    website: str = ""
    primary_domain: str = ""
    owner_id: str = ""
    address: Dict[str, Any] = field(default_factory=dict)
    custom_fields: Dict[str, Any] = field(default_factory=dict)
    provenance: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SalesStageInput:
    name: str
    stage_id: str = ""
    position: int = 0
    probability: float = 0.0
    terminal_outcome: str = "none"
    required_fields: Sequence[str] = field(default_factory=tuple)


@dataclass(frozen=True)
class SalesDealInput:
    title: str
    pipeline_id: str
    stage_id: str
    deal_id: str = ""
    person_id: Optional[str] = None
    organization_id: Optional[str] = None
    owner_id: str = ""
    value_minor: Optional[int] = None
    currency: str = "CAD"
    probability: Optional[float] = None
    expected_close_at: Optional[str] = None
    source_case_key: str = ""
    custom_fields: Dict[str, Any] = field(default_factory=dict)
    provenance: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SalesActivityInput:
    activity_type: str
    subject: str
    activity_id: str = ""
    owner_id: str = ""
    person_id: Optional[str] = None
    organization_id: Optional[str] = None
    lead_id: Optional[str] = None
    deal_id: Optional[str] = None
    due_at: Optional[str] = None
    starts_at: Optional[str] = None
    ends_at: Optional[str] = None
    bead_id: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    provenance: Dict[str, Any] = field(default_factory=dict)


class SalesRecordService:
    """Tenant-scoped canonical sales records behind every CRM adapter.

    This service stores normalized business records and provider references. It
    does not contact a CRM or bypass the revision-bound approval layer.
    """

    def __init__(self, state: StateStore, company_id: str = "gestion-velora") -> None:
        self.state = state
        self.company_id = company_id
        if not self.state.rows(
            "SELECT company_id FROM companies WHERE company_id=? AND status='active'",
            (company_id,),
        ):
            raise ValueError("Unknown or inactive company")

    def create_person(self, value: SalesPersonInput) -> Dict[str, Any]:
        person_id = stable_id("person", value.person_id)
        name = redact(value.display_name.strip())
        if not name:
            raise ValueError("Person display name is required")
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_people(
                company_id,person_id,display_name,first_name,last_name,preferred_language,
                status,owner_id,custom_fields_json,provenance_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,'active',?,?,?,?,?)""",
                (
                    self.company_id, person_id, name, redact(value.first_name),
                    redact(value.last_name), value.preferred_language.strip().lower(),
                    redact(value.owner_id), canonical_json(value.custom_fields),
                    canonical_json(value.provenance), timestamp, timestamp,
                ),
            )
        self._audit("create", "person", person_id, {"display_name": name})
        return self.get("person", person_id)

    def add_person_channel(
        self,
        person_id: str,
        channel_type: str,
        value: str,
        label: str = "",
        primary: bool = False,
        consent_status: str = "unknown",
        provenance: Optional[Dict[str, Any]] = None,
        channel_id: str = "",
    ) -> Dict[str, Any]:
        if channel_type not in {"email", "phone", "whatsapp", "other"}:
            raise ValueError("Unsupported person channel")
        self.get("person", person_id)
        normalized = normalize_channel(channel_type, value)
        # Contact channels are canonical CRM data, not free-form evidence. The
        # generic redactor treats an uninterrupted 10-digit phone number like a
        # bank account, which previously stored "[REDACTED_ACCOUNT]" as the
        # display value even though the normalized phone remained available.
        # Financial redaction still applies everywhere else, including audits.
        stored_value = (
            value.strip()
            if channel_type in {"email", "phone", "whatsapp"}
            else redact(value)
        )
        channel_id = stable_id("channel", channel_id)
        timestamp = now_iso()
        with self.state.connect() as connection:
            if primary:
                connection.execute(
                    """UPDATE sales_person_channels SET is_primary=0,updated_at=?
                    WHERE company_id=? AND person_id=? AND channel_type=?""",
                    (timestamp, self.company_id, person_id, channel_type),
                )
            connection.execute(
                """INSERT INTO sales_person_channels(
                company_id,channel_id,person_id,channel_type,value,normalized_value,label,
                is_primary,consent_status,provenance_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    self.company_id, channel_id, person_id, channel_type, stored_value,
                    normalized, redact(label), int(primary), consent_status,
                    canonical_json(provenance or {}), timestamp, timestamp,
                ),
            )
        self._audit("channel.add", "person", person_id, {
            "channel_id": channel_id, "channel_type": channel_type,
            "normalized_value": normalized, "consent_status": consent_status,
        })
        return self.state.rows(
            "SELECT * FROM sales_person_channels WHERE company_id=? AND channel_id=?",
            (self.company_id, channel_id),
        )[0]

    def create_organization(self, value: SalesOrganizationInput) -> Dict[str, Any]:
        organization_id = stable_id("organization", value.organization_id)
        name = redact(value.name.strip())
        if not name:
            raise ValueError("Organization name is required")
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_organizations(
                company_id,organization_id,name,legal_name,website,primary_domain,status,
                owner_id,address_json,custom_fields_json,provenance_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,'active',?,?,?,?,?,?)""",
                (
                    self.company_id, organization_id, name, redact(value.legal_name),
                    value.website.strip(), value.primary_domain.strip().lower(), redact(value.owner_id),
                    canonical_json(value.address), canonical_json(value.custom_fields),
                    canonical_json(value.provenance), timestamp, timestamp,
                ),
            )
        self._audit("create", "organization", organization_id, {"name": name})
        return self.get("organization", organization_id)

    def link_person_organization(
        self, person_id: str, organization_id: str, role: str = "", primary: bool = False,
    ) -> Dict[str, Any]:
        self.get("person", person_id)
        self.get("organization", organization_id)
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_organization_people(
                company_id,organization_id,person_id,relationship_role,is_primary,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(company_id,organization_id,person_id) DO UPDATE SET
                relationship_role=excluded.relationship_role,is_primary=excluded.is_primary,
                updated_at=excluded.updated_at""",
                (
                    self.company_id, organization_id, person_id, redact(role),
                    int(primary), timestamp, timestamp,
                ),
            )
        return self.state.rows(
            """SELECT * FROM sales_organization_people
            WHERE company_id=? AND organization_id=? AND person_id=?""",
            (self.company_id, organization_id, person_id),
        )[0]

    def create_pipeline(
        self,
        name: str,
        stages: Iterable[SalesStageInput],
        pipeline_id: str = "",
        entity_kind: str = "deal",
        currency: str = "CAD",
        default: bool = False,
    ) -> Dict[str, Any]:
        pipeline_id = stable_id("pipeline", pipeline_id)
        clean_name = redact(name.strip())
        if not clean_name:
            raise ValueError("Pipeline name is required")
        stage_values = list(stages)
        if not stage_values:
            raise ValueError("Pipeline requires at least one stage")
        positions = [value.position for value in stage_values]
        if len(positions) != len(set(positions)):
            raise ValueError("Pipeline stage positions must be unique")
        timestamp = now_iso()
        with self.state.connect() as connection:
            if default:
                connection.execute(
                    """UPDATE sales_pipelines SET is_default=0,updated_at=?
                    WHERE company_id=? AND entity_kind=?""",
                    (timestamp, self.company_id, entity_kind),
                )
            connection.execute(
                """INSERT INTO sales_pipelines(
                company_id,pipeline_id,name,entity_kind,status,default_currency,is_default,
                custom_fields_json,created_at,updated_at)
                VALUES(?,?,?,?,'active',?,?,'{}',?,?)""",
                (
                    self.company_id, pipeline_id, clean_name, entity_kind,
                    currency.upper(), int(default), timestamp, timestamp,
                ),
            )
            for value in sorted(stage_values, key=lambda item: item.position):
                stage_id = stable_id("stage", value.stage_id)
                connection.execute(
                    """INSERT INTO sales_stages(
                    company_id,pipeline_id,stage_id,name,position,probability,terminal_outcome,
                    required_fields_json,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        self.company_id, pipeline_id, stage_id, redact(value.name), value.position,
                        value.probability, value.terminal_outcome,
                        canonical_json(list(value.required_fields)), timestamp, timestamp,
                    ),
                )
        self._audit("create", "pipeline", pipeline_id, {
            "name": clean_name, "entity_kind": entity_kind, "stages": len(stage_values),
        })
        return self.pipeline(pipeline_id)

    def create_lead(
        self,
        title: str,
        lead_id: str = "",
        person_id: Optional[str] = None,
        organization_id: Optional[str] = None,
        owner_id: str = "",
        source_name: str = "",
        score: Optional[float] = None,
        expected_value_minor: Optional[int] = None,
        currency: str = "CAD",
        custom_fields: Optional[Dict[str, Any]] = None,
        provenance: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        lead_id = stable_id("lead", lead_id)
        if person_id:
            self.get("person", person_id)
        if organization_id:
            self.get("organization", organization_id)
        clean_title = redact(title.strip())
        if not clean_title:
            raise ValueError("Lead title is required")
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_leads(
                company_id,lead_id,title,person_id,organization_id,status,owner_id,source_name,
                score,expected_value_minor,currency,custom_fields_json,provenance_json,
                created_at,updated_at)
                VALUES(?,?,?,?,?,'open',?,?,?,?,?,?,?,?,?)""",
                (
                    self.company_id, lead_id, clean_title, person_id, organization_id,
                    redact(owner_id), redact(source_name), score, expected_value_minor,
                    currency.upper(), canonical_json(custom_fields or {}),
                    canonical_json(provenance or {}), timestamp, timestamp,
                ),
            )
        self._audit("create", "lead", lead_id, {"title": clean_title})
        return self.get("lead", lead_id)

    def create_deal(self, value: SalesDealInput) -> Dict[str, Any]:
        deal_id = stable_id("deal", value.deal_id)
        if value.person_id:
            self.get("person", value.person_id)
        if value.organization_id:
            self.get("organization", value.organization_id)
        stage = self._stage(value.pipeline_id, value.stage_id)
        clean_title = redact(value.title.strip())
        if not clean_title:
            raise ValueError("Deal title is required")
        probability = stage["probability"] if value.probability is None else value.probability
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_deals(
                company_id,deal_id,title,person_id,organization_id,pipeline_id,stage_id,status,
                owner_id,value_minor,currency,probability,expected_close_at,source_case_key,
                custom_fields_json,provenance_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,'open',?,?,?,?,?,?,?,?,?,?)""",
                (
                    self.company_id, deal_id, clean_title, value.person_id,
                    value.organization_id, value.pipeline_id, value.stage_id,
                    redact(value.owner_id), value.value_minor, value.currency.upper(), probability,
                    value.expected_close_at, value.source_case_key,
                    canonical_json(value.custom_fields), canonical_json(value.provenance),
                    timestamp, timestamp,
                ),
            )
        self._audit("create", "deal", deal_id, {
            "title": clean_title, "pipeline_id": value.pipeline_id, "stage_id": value.stage_id,
        })
        return self.get("deal", deal_id)

    def create_activity(self, value: SalesActivityInput) -> Dict[str, Any]:
        activity_id = stable_id("activity", value.activity_id)
        self._check_optional_links(
            value.person_id, value.organization_id, value.lead_id, value.deal_id
        )
        subject = redact(value.subject.strip())
        if not subject:
            raise ValueError("Activity subject is required")
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_activities(
                company_id,activity_id,activity_type,subject,status,owner_id,person_id,
                organization_id,lead_id,deal_id,due_at,starts_at,ends_at,bead_id,
                metadata_json,provenance_json,created_at,updated_at)
                VALUES(?,?,?,?,'open',?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    self.company_id, activity_id, value.activity_type, subject,
                    redact(value.owner_id), value.person_id, value.organization_id,
                    value.lead_id, value.deal_id, value.due_at, value.starts_at,
                    value.ends_at, value.bead_id, canonical_json(value.metadata),
                    canonical_json(value.provenance), timestamp, timestamp,
                ),
            )
        self._audit("create", "activity", activity_id, {
            "activity_type": value.activity_type, "deal_id": value.deal_id,
            "bead_id": value.bead_id,
        })
        return self.get("activity", activity_id)

    def record_communication(
        self,
        channel: str,
        direction: str,
        occurred_at: str,
        communication_id: str = "",
        subject: str = "",
        body_summary: str = "",
        person_id: Optional[str] = None,
        organization_id: Optional[str] = None,
        lead_id: Optional[str] = None,
        deal_id: Optional[str] = None,
        external_message_id: str = "",
        thread_id: str = "",
        sender: Optional[Dict[str, Any]] = None,
        recipients: Optional[List[Dict[str, Any]]] = None,
        consent_state: str = "unknown",
        metadata: Optional[Dict[str, Any]] = None,
        provenance: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        communication_id = stable_id("communication", communication_id)
        self._check_optional_links(person_id, organization_id, lead_id, deal_id)
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_communications(
                company_id,communication_id,channel,direction,subject,body_summary,occurred_at,
                person_id,organization_id,lead_id,deal_id,external_message_id,thread_id,
                sender_json,recipients_json,consent_state,metadata_json,provenance_json,
                created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    self.company_id, communication_id, channel, direction, redact(subject),
                    redact(body_summary), occurred_at, person_id, organization_id, lead_id,
                    deal_id, external_message_id, thread_id, canonical_json(sender or {}),
                    canonical_json(recipients or []), consent_state,
                    canonical_json(metadata or {}), canonical_json(provenance or {}),
                    timestamp, timestamp,
                ),
            )
        self._audit("create", "communication", communication_id, {
            "channel": channel, "direction": direction, "deal_id": deal_id,
            "external_message_id": external_message_id,
        })
        return self.get("communication", communication_id)

    def create_product(
        self,
        name: str,
        product_id: str = "",
        code: str = "",
        unit_price_minor: Optional[int] = None,
        currency: str = "CAD",
        provenance: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        product_id = stable_id("product", product_id)
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_products(
                company_id,product_id,code,name,status,currency,unit_price_minor,
                provenance_json,created_at,updated_at)
                VALUES(?,?,?,?,'active',?,?,?,?,?)""",
                (
                    self.company_id, product_id, code.strip(), redact(name), currency.upper(),
                    unit_price_minor, canonical_json(provenance or {}), timestamp, timestamp,
                ),
            )
        self._audit("create", "product", product_id, {"name": name, "code": code})
        return self.get("product", product_id)

    def create_project(
        self,
        title: str,
        project_id: str = "",
        deal_id: Optional[str] = None,
        owner_id: str = "",
        due_at: Optional[str] = None,
        bead_parent_id: str = "",
        provenance: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        project_id = stable_id("project", project_id)
        if deal_id:
            self.get("deal", deal_id)
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_projects(
                company_id,project_id,title,deal_id,status,owner_id,due_at,bead_parent_id,
                provenance_json,created_at,updated_at)
                VALUES(?,?,?,?,'planned',?,?,?,?,?,?)""",
                (
                    self.company_id, project_id, redact(title), deal_id, redact(owner_id),
                    due_at, bead_parent_id, canonical_json(provenance or {}), timestamp, timestamp,
                ),
            )
        self._audit("create", "project", project_id, {
            "title": title, "deal_id": deal_id, "bead_parent_id": bead_parent_id,
        })
        return self.get("project", project_id)

    def set_external_ref(
        self,
        provider_id: str,
        entity_type: str,
        local_id: str,
        external_id: str,
        remote_version: str = "",
        remote_updated_at: Optional[str] = None,
        payload_hash: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        self.get(entity_type, local_id)
        if not provider_id.strip() or not external_id.strip():
            raise ValueError("Provider and external identifiers are required")
        external_match = self.state.rows(
            """SELECT local_id FROM sales_external_refs WHERE company_id=? AND provider_id=?
            AND entity_type=? AND external_id=?""",
            (self.company_id, provider_id, entity_type, external_id),
        )
        if external_match and external_match[0]["local_id"] != local_id:
            raise ValueError("External record is already mapped to a different local record")
        local_match = self.state.rows(
            """SELECT external_id FROM sales_external_refs WHERE company_id=? AND provider_id=?
            AND entity_type=? AND local_id=?""",
            (self.company_id, provider_id, entity_type, local_id),
        )
        if local_match and local_match[0]["external_id"] != external_id:
            raise ValueError("Local record is already mapped to a different external record")
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_external_refs(
                company_id,provider_id,entity_type,external_id,local_id,remote_version,
                remote_updated_at,payload_hash,metadata_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(company_id,provider_id,entity_type,external_id) DO UPDATE SET
                local_id=excluded.local_id,remote_version=excluded.remote_version,
                remote_updated_at=excluded.remote_updated_at,payload_hash=excluded.payload_hash,
                metadata_json=excluded.metadata_json,updated_at=excluded.updated_at""",
                (
                    self.company_id, provider_id, entity_type, external_id, local_id,
                    remote_version, remote_updated_at, payload_hash,
                    canonical_json(metadata or {}), timestamp, timestamp,
                ),
            )
        self._audit("external_ref.set", entity_type, local_id, {
            "provider_id": provider_id, "external_id": external_id,
            "remote_version": remote_version,
        })
        return self.state.rows(
            """SELECT * FROM sales_external_refs WHERE company_id=? AND provider_id=?
            AND entity_type=? AND external_id=?""",
            (self.company_id, provider_id, entity_type, external_id),
        )[0]

    def record_provenance(
        self,
        entity_type: str,
        entity_id: str,
        event_type: str,
        source_type: str,
        source_id: str,
        evidence: Optional[Dict[str, Any]] = None,
        observed_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        self.get(entity_type, entity_id)
        provenance_id = stable_id("provenance")
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_provenance(
                provenance_id,company_id,entity_type,entity_id,event_type,source_type,
                source_id,evidence_json,observed_at,recorded_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    provenance_id, self.company_id, entity_type, entity_id, event_type,
                    source_type, source_id, canonical_json(evidence or {}),
                    observed_at or timestamp, timestamp,
                ),
            )
        return self.state.rows(
            "SELECT * FROM sales_provenance WHERE provenance_id=? AND company_id=?",
            (provenance_id, self.company_id),
        )[0]

    def get(self, entity_type: str, entity_id: str) -> Dict[str, Any]:
        definition = ENTITY_TABLES.get(entity_type)
        if not definition:
            raise ValueError("Unsupported sales entity type")
        table, key = definition
        rows = self.state.rows(
            "SELECT * FROM {} WHERE company_id=? AND {}=?".format(table, key),
            (self.company_id, entity_id),
        )
        if not rows:
            raise ValueError("Unknown {}".format(entity_type))
        return rows[0]

    def pipeline(self, pipeline_id: str) -> Dict[str, Any]:
        result = self.get("pipeline", pipeline_id)
        result["stages"] = self.state.rows(
            """SELECT * FROM sales_stages WHERE company_id=? AND pipeline_id=?
            ORDER BY position""",
            (self.company_id, pipeline_id),
        )
        return result

    def list_deals(self, status: str = "", owner_id: str = "", limit: int = 100) -> List[Dict[str, Any]]:
        clauses = ["company_id=?", "deleted_at IS NULL"]
        parameters: List[Any] = [self.company_id]
        if status:
            clauses.append("status=?")
            parameters.append(status)
        if owner_id:
            clauses.append("owner_id=?")
            parameters.append(owner_id)
        parameters.append(limit)
        return self.state.rows(
            "SELECT * FROM sales_deals WHERE {} ORDER BY updated_at DESC LIMIT ?".format(
                " AND ".join(clauses)
            ),
            parameters,
        )

    def _stage(self, pipeline_id: str, stage_id: str) -> Dict[str, Any]:
        rows = self.state.rows(
            """SELECT * FROM sales_stages
            WHERE company_id=? AND pipeline_id=? AND stage_id=?""",
            (self.company_id, pipeline_id, stage_id),
        )
        if not rows:
            raise ValueError("Unknown pipeline stage")
        return rows[0]

    def _check_optional_links(
        self,
        person_id: Optional[str],
        organization_id: Optional[str],
        lead_id: Optional[str],
        deal_id: Optional[str],
    ) -> None:
        for entity_type, entity_id in (
            ("person", person_id), ("organization", organization_id),
            ("lead", lead_id), ("deal", deal_id),
        ):
            if entity_id:
                self.get(entity_type, entity_id)

    def _audit(self, action: str, entity_type: str, entity_id: str, after: Dict[str, Any]) -> None:
        self.state.record_audit(
            "sales.{}.{}".format(entity_type, action), entity_type, entity_id, {}, after,
            actor="sales-record-service", company_id=self.company_id,
        )
