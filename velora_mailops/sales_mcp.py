from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .agents import AgentSupervisor, argument_hash, canonical_json
from .beads import BeadsTaskStore, TaskStore
from .callops import CallOpsService
from .crm import CRMConnector
from .crm_mcp import CRMIntegrationRegistry, DEFAULT_MANIFEST
from .database import StateStore, now_iso
from .obligations import KINDS as OBLIGATION_KINDS, STATUSES as OBLIGATION_STATUSES, ObligationsLedger
from .verification import CATEGORIES as VERIFICATION_CATEGORIES, VerificationPackService
from .funding import CATEGORIES as FUNDING_CATEGORIES, JURISDICTIONS as FUNDING_JURISDICTIONS, REVIEW_STATUSES as FUNDING_REVIEW_STATUSES, FundingRadar
from .mail_sync import MailSyncService
from .sales import (
    ENTITY_TABLES,
    SalesActivityInput,
    SalesDealInput,
    SalesPersonInput,
    SalesRecordService,
    stable_id,
)
from .sales_sync import SalesSyncService


SERVER_VERSION = "0.1.0"
WRITE_OPERATIONS = {"person.create", "deal.create", "activity.create"}
#: Road-loop writes. They ride the same propose/approve/execute machinery, but
#: they are updates to existing records, not creates — no id is defaulted for
#: them and the created-record precheck does not apply.
ROAD_OPERATIONS = {"deal.next_action", "deal.move", "visit.schedule", "visit.outcome", "client.update"}
WRITE_OPERATIONS = WRITE_OPERATIONS | ROAD_OPERATIONS


class MCPProtocolError(ValueError):
    def __init__(self, code: int, message: str, data: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data or {}


def json_content(value: Dict[str, Any], is_error: bool = False) -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(value, indent=2, sort_keys=True, default=str)}],
        "structuredContent": value,
        "isError": is_error,
    }


def encode_cursor(updated_at: str, entity_id: str) -> str:
    payload = json.dumps([updated_at, entity_id], separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_cursor(value: str) -> Tuple[str, str]:
    if not value:
        return "", ""
    try:
        padding = "=" * (-len(value) % 4)
        result = json.loads(base64.urlsafe_b64decode(value + padding).decode("utf-8"))
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise MCPProtocolError(-32602, "Invalid pagination cursor") from exc
    if not isinstance(result, list) or len(result) != 2 or not all(isinstance(x, str) for x in result):
        raise MCPProtocolError(-32602, "Invalid pagination cursor")
    return result[0], result[1]


class SalesMCPServer:
    """Dependency-free local MCP server for Codex and Claude sales operations."""

    def __init__(
        self,
        state: StateStore,
        company_id: str = "gestion-velora",
        crm_manifest: str = DEFAULT_MANIFEST,
        task_store: Optional[TaskStore] = None,
        recording_root: str = "",
    ) -> None:
        self.state = state
        self.company_id = company_id
        self.sales = SalesRecordService(state, company_id)
        self.supervisor = AgentSupervisor(state, company_id)
        self.registry = CRMIntegrationRegistry(crm_manifest)
        self.crm = CRMConnector(state, company_id, crm_manifest)
        self.sync = SalesSyncService(state, company_id, crm_manifest)
        self.callops = CallOpsService(state, company_id, task_store, recording_root)
        self.funding = FundingRadar(state, company_id)
        self.obligations = ObligationsLedger(state, company_id)
        self.verification = VerificationPackService(state, company_id)
        # The config-aware portable server injects the provider-backed service
        # after construction. The standalone sales MCP has no mailbox config.
        self.mail_sync: Optional[MailSyncService] = None

    def handle(self, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(request, dict):
            raise MCPProtocolError(-32600, "Invalid JSON-RPC request")
        request_id = request.get("id")
        if request.get("jsonrpc") != "2.0":
            if request_id is None:
                raise MCPProtocolError(-32600, "Invalid JSON-RPC request")
            return {
                "jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32600, "message": "Invalid JSON-RPC request"},
            }
        method = request.get("method")
        if request_id is None:
            return None
        try:
            if method == "initialize":
                result = self.initialize(request.get("params") or {})
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.tools()}
            elif method == "tools/call":
                params = request.get("params") or {}
                result = self.call_tool(str(params.get("name") or ""), params.get("arguments") or {})
            elif method == "resources/list":
                result = {"resources": self.resources()}
            elif method == "resources/templates/list":
                result = {"resourceTemplates": self.resource_templates()}
            elif method == "resources/read":
                params = request.get("params") or {}
                result = self.read_resource(str(params.get("uri") or ""))
            else:
                raise MCPProtocolError(-32601, "Method not found")
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except MCPProtocolError as exc:
            error: Dict[str, Any] = {"code": exc.code, "message": exc.message}
            if exc.data:
                error["data"] = exc.data
            return {"jsonrpc": "2.0", "id": request_id, "error": error}
        except ValueError as exc:
            return {
                "jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32602, "message": str(exc)},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32603, "message": "Internal MailOps error", "data": {
                    "type": type(exc).__name__,
                }},
            }

    def initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {"listChanged": False}, "resources": {"subscribe": False}},
            "serverInfo": {"name": "company-mailops-sales", "version": SERVER_VERSION},
            "instructions": (
                "Read company evidence before proposing work. Protected operations use "
                "an exact proposal, sales_approval_decide, and the matching approved executor. "
                "Calls, recordings, CRM writes, prices, promises and commitments never bypass approval."
            ),
        }

    def tools(self) -> List[Dict[str, Any]]:
        tools = [
            self._tool(
                "sales_context_get", "Read one canonical sales record with provider and provenance evidence.",
                {"entity_type": self._string_enum(sorted(ENTITY_TABLES)), "entity_id": self._string()},
                ["entity_type", "entity_id"], read=True,
            ),
            self._tool(
                "sales_deals_list", "List tenant-scoped deals with stable cursor pagination.",
                {
                    "status": self._string_enum(["open", "won", "lost", "archived"]),
                    "owner_id": self._string(), "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "cursor": self._string(),
                }, [], read=True,
            ),
            self._tool(
                "sales_crm_capabilities_get", "Describe one CRM adapter and optionally compare live MCP tools.",
                {"integration_id": self._string(), "live": {"type": "boolean"}},
                ["integration_id"], read=True, open_world=True,
            ),
            self._tool(
                "sales_crm_operation_plan", "Check support, risk, idempotency, and fallback before proposing a CRM operation.",
                {"integration_id": self._string(), "entity": self._string(), "action": self._string()},
                ["integration_id", "entity", "action"], read=True,
            ),
            self._tool(
                "sales_sync_report", "Read tenant-scoped CRM cursor, operation, tombstone, and conflict reconciliation state.",
                {"integration_id": self._string()}, [], read=True,
            ),
            self._tool(
                "sales_sync_conflicts_list", "List unresolved CRM conflicts with both preserved versions for operator review.",
                {"integration_id": self._string()}, [], read=True,
            ),
            self._tool(
                "sales_followups_get",
                "Every open deal with its stage, next action, and follow-up health (on_track/stale/overdue/rotting) with the stage's suggested remedy.",
                {"rotting_only": {"type": "boolean"}}, [], read=True,
            ),
            self._tool(
                "sales_client_file_get",
                "Everything on one client: person, channels, deals with health, filed documents, cases, and visit history.",
                {"client": self._string()}, ["client"], read=True,
            ),
            self._tool(
                "sales_inquiries_list",
                "Recent listing inquiries and visit requests with sender resolution state and offered availability.",
                {"limit": {"type": "integer", "minimum": 1, "maximum": 500}}, [], read=True,
            ),
            self._tool(
                "sales_write_propose", "Create an exact approval-bound proposal for a local canonical sales write.",
                {
                    "operation_id": self._string(),
                    "operation": self._string_enum(sorted(WRITE_OPERATIONS)),
                    "input": {"type": "object", "additionalProperties": True},
                    "evidence": {"type": "array", "items": {"type": "object"}},
                    "reason": self._string(),
                },
                ["operation_id", "operation", "input", "evidence", "reason"],
                read=False, idempotent=True,
            ),
            self._tool(
                "sales_approval_decide", "Approve or reject the unchanged exact arguments of a pending proposal.",
                {
                    "approval_id": self._string(), "approve": {"type": "boolean"},
                    "decided_by": self._string(),
                    "arguments": {"type": "object", "additionalProperties": True},
                },
                ["approval_id", "approve", "decided_by", "arguments"],
                read=False, idempotent=True,
            ),
            self._tool(
                "sales_approved_execute", "Execute one already-approved canonical write exactly once.",
                {"approval_id": self._string()}, ["approval_id"], read=False, idempotent=True,
            ),
            self._tool(
                "call_capabilities_get", "Describe the tenant CallOps voice-provider and public-network boundary.",
                {}, [], read=True,
            ),
            self._tool(
                "call_configuration_get", "List configured agent voices, accents, playbooks and consent policy.",
                {}, [], read=True,
            ),
            self._tool(
                "call_sessions_list", "List recent tenant-scoped call sessions without exposing phone addresses.",
                {"limit": {"type": "integer", "minimum": 1, "maximum": 100}}, [], read=True,
            ),
            self._tool(
                "call_context_get", "Read one call, diarized transcript, identity evidence, recordings and outcome proposals.",
                {"call_id": self._string()}, ["call_id"], read=True,
            ),
            self._tool(
                "call_identity_resolve", "Resolve call participants against exact CRM channels and email identities; ambiguous matches remain reviewable.",
                {"call_id": self._string()}, ["call_id"], read=False,
            ),
            self._tool(
                "call_session_propose", "Create an exact approval-bound inbound answer or outbound call proposal.",
                {
                    "operation_id": self._string(), "direction": self._string_enum(["inbound", "outbound"]),
                    "from": self._string(), "to": self._string(), "playbook_id": self._string(),
                    "voice_profile_id": self._string(), "recording": {"type": "boolean"},
                    "person_id": self._string(), "deal_id": self._string(), "case_key": self._string(),
                    "purpose": self._string(), "reason": self._string(),
                    "do_not_call_checked": {"type": "boolean"}, "contact_basis": self._string(),
                    "evidence": {"type": "array", "items": {"type": "object"}},
                },
                ["operation_id", "direction", "from", "to", "playbook_id", "voice_profile_id", "recording", "reason", "evidence"],
                read=False, idempotent=True,
            ),
            self._tool(
                "call_session_approved_execute", "Prepare Voice Commander media only after the exact call proposal is approved.",
                {"approval_id": self._string()}, ["approval_id"], read=False, idempotent=True,
            ),
            self._tool(
                "call_transcript_append", "Ingest final or partial live transcript segments with speaker labels and Commander-1 cleanup.",
                {
                    "call_id": self._string(), "ingestion_id": self._string(),
                    "segments": {"type": "array", "minItems": 1, "maxItems": 100, "items": {"type": "object"}},
                }, ["call_id", "ingestion_id", "segments"], read=False, idempotent=True,
            ),
            self._tool(
                "call_consent_record", "Record consent or revocation with exact transcript evidence before recording.",
                {
                    "call_id": self._string(), "status": self._string_enum(["disclosed", "granted", "denied", "revoked"]),
                    "method": self._string(), "evidence_segment_id": self._string(), "actor": self._string(),
                }, ["call_id", "status", "method", "actor"], read=False,
            ),
            self._tool(
                "call_recording_ingest", "Store a consented audio recording locally with bounded size, byte validation and retention.",
                {
                    "call_id": self._string(), "content_type": self._string(), "audio_base64": self._string(),
                    "duration_ms": {"type": "integer", "minimum": 0},
                }, ["call_id", "content_type", "audio_base64"], read=False, idempotent=True,
            ),
            self._tool(
                "call_session_cancel", "Cancel or fail a proposed, approved, prepared, ringing, or active call session.",
                {
                    "call_id": self._string(), "reason": self._string(),
                    "failure": {"type": "boolean"},
                }, ["call_id"], read=False, idempotent=False,
            ),
            self._tool(
                "call_session_complete", "Record a provider call-completed event against the exact current call revision.",
                {"call_id": self._string(), "call_revision": {"type": "integer", "minimum": 1}},
                ["call_id", "call_revision"], read=False, idempotent=True,
            ),
            self._tool(
                "call_outcome_propose", "Propose revision-bound CRM activities and deduplicated Beads work from transcript evidence.",
                {
                    "operation_id": self._string(), "call_id": self._string(),
                    "call_revision": {"type": "integer", "minimum": 1},
                    "transcript_revision": {"type": "integer", "minimum": 1},
                    "summary": self._string(), "person_id": self._string(), "deal_id": self._string(),
                    "extracted": {"type": "object", "additionalProperties": True},
                    "tasks": {"type": "array", "items": {"type": "object"}},
                    "crm_operations": {"type": "array", "items": {"type": "object"}},
                    "evidence_segment_ids": {"type": "array", "items": self._string()},
                    "reason": self._string(),
                },
                ["operation_id", "call_id", "call_revision", "transcript_revision", "summary", "tasks", "crm_operations", "evidence_segment_ids", "reason"],
                read=False, idempotent=True,
            ),
            self._tool(
                "call_outcome_approved_execute", "Commit one approved unchanged call outcome to canonical CRM activities and Beads exactly once.",
                {"approval_id": self._string()}, ["approval_id"], read=False, idempotent=True,
            ),
            self._tool(
                "funding_ask",
                "Answer 'what public funding, tenders, programs, tax credits, or events can the company apply for right now?' from the daily Québec/Canada/Montréal radar: scored, evidence-linked opportunities with deadlines, reasons, source freshness, manual-check sources, and profile gaps. Read-only.",
                {
                    "question": self._string(), "category": self._string_enum(FUNDING_CATEGORIES),
                    "jurisdiction": self._string_enum(FUNDING_JURISDICTIONS),
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "min_score": {"type": "number"},
                    "include_reviewed": {"type": "boolean"},
                }, [], read=True,
            ),
            self._tool(
                "funding_sources_get",
                "List every public source the funding radar knows (SEAO, CanadaBuys, Québec.ca, Investissement Québec, PME MTL, Ville de Montréal, Canada news, watch and reference pages) with freshness and errors, plus the company funding profile and its gaps.",
                {}, [], read=True,
            ),
            self._tool(
                "funding_scan_run",
                "Run the read-only funding radar scan now (HTTP GET of public sources only; nothing is submitted). Optionally restrict to source ids. Can take a minute for SEAO/CanadaBuys files.",
                {"source_ids": {"type": "array", "items": self._string()}}, [], read=False, idempotent=True, open_world=True,
            ),
            self._tool(
                "funding_review_set",
                "Record the operator's decision on one funding opportunity (interested, applied, dismissed, not_eligible, new). Audited local annotation; it never applies or submits anything.",
                {"opportunity_id": self._string(), "status": self._string_enum(FUNDING_REVIEW_STATUSES), "note": self._string(), "by": self._string()},
                ["opportunity_id", "status", "by"], read=False, idempotent=True,
            ),
            self._tool(
                "obligations_brief",
                "Daily at-risk brief from the obligations ledger: breached, due in 2 days, due this week, waiting on a third party past its promise, next 30 days, payments due, missing evidence, plus live signals (invoice exceptions, waiting cases, funding deadlines). Read-only.",
                {"soon_days": {"type": "integer", "minimum": 1, "maximum": 60}, "watch_days": {"type": "integer", "minimum": 1, "maximum": 365}}, [], read=True,
            ),
            self._tool(
                "obligations_list",
                "List ledger obligations (payments, instalments, documents owed, renewals, expiries, decisions, applications, statutory dates) with owner, due date, counterparty, evidence, and risk. Open by default.",
                {"status": self._string_enum(OBLIGATION_STATUSES), "kind": self._string_enum(OBLIGATION_KINDS), "property_key": self._string(),
                 "include_closed": {"type": "boolean"}, "limit": {"type": "integer", "minimum": 1, "maximum": 1000}}, [], read=True,
            ),
            self._tool(
                "obligations_upsert",
                "Create or update one obligation the operator states (title, kind, due_at, counterparty, amount, owner, property_key, waiting_on, promised_at, consequence, notes, evidence, recurrence, external_ref, status). Closing as satisfied requires evidence. Audited; never pays or sends.",
                {"obligation_id": self._string(), "fields": {"type": "object", "additionalProperties": True}, "by": self._string()},
                ["fields", "by"], read=False, idempotent=True,
            ),
            self._tool(
                "obligations_sync",
                "Derive obligations from invoices, funding decisions, structured cases, contracts, and approved document facts; mark breached ones. Local, idempotent, audited.",
                {}, [], read=False, idempotent=True,
            ),
            self._tool(
                "verification_pack_preview",
                "Preview the monthly board verification model, including source coverage and unresolved exceptions. Missing accounting sources are reported, never treated as zero.",
                {"period": self._string(), "property_key": self._string()}, ["period", "property_key"], read=True,
            ),
            self._tool(
                "verification_input_upsert",
                "Record one reviewed monthly reconciliation control for deposits, condo fees, UpperBee, insurance/claims, maintenance, or budget variance. Reconciled entries require evidence.",
                {"fields": {"type": "object", "additionalProperties": True}, "by": self._string()}, ["fields", "by"], read=False, idempotent=True,
            ),
            self._tool(
                "verification_pack_generate",
                "Generate and receipt an evidence-linked monthly board PDF in the managed verification-pack directory. Does not pay, approve, promise, or notify.",
                {"period": self._string(), "property_key": self._string(), "by": self._string()}, ["period", "property_key", "by"], read=False, idempotent=True,
            ),
            self._tool(
                "verification_aga_generate",
                "Generate an annual AGA PDF roll-up from the twelve immutable monthly verification pack receipts; missing months remain exceptions.",
                {"year": {"type": "integer", "minimum": 2000, "maximum": 2200}, "property_key": self._string(), "by": self._string()}, ["year", "property_key", "by"], read=False, idempotent=True,
            ),
            self._tool(
                "funding_profile_update",
                "Merge facts into the company funding profile (ownership, size, founded_year, interests, keywords) so eligibility matching improves. Audited.",
                {"changes": {"type": "object", "additionalProperties": True}, "by": self._string()}, ["changes", "by"], read=False, idempotent=True,
            ),
        ]
        if self.mail_sync is not None:
            tools.extend([
                self._tool(
                    "mail_sync_status_get",
                    "Read tenant-scoped email sync cursors as fingerprints and recent runs; provider tokens are never returned and no provider call is made.",
                    {}, [], read=True,
                ),
                self._tool(
                    "mail_sync_run",
                    "Consume the configured provider's incremental mail pages into Company OS message, case, and evidence state. It never sends, moves, deletes, marks read, or changes provider categories.",
                    {
                        "folders": {"type": "array", "items": self._string()},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                        "max_pages": {"type": "integer", "minimum": 1, "maximum": 1000},
                        "full": {"type": "boolean"},
                    }, [], read=False, idempotent=True, open_world=True,
                ),
            ])
        return tools

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(arguments, dict):
            raise MCPProtocolError(-32602, "Tool arguments must be an object")
        if name == "mail_sync_status_get":
            if self.mail_sync is None:
                raise MCPProtocolError(-32601, "Unknown MailOps sales tool")
            return json_content(self.mail_sync.status())
        if name == "mail_sync_run":
            if self.mail_sync is None:
                raise MCPProtocolError(-32601, "Unknown MailOps sales tool")
            if self.mail_sync.engine is None:
                raise MCPProtocolError(-32004, "No email provider is configured for this tenant")
            folders = arguments.get("folders")
            if folders is None:
                selected_folders = ("inbox", "sentitems")
            elif (
                not isinstance(folders, list) or not folders
                or not all(isinstance(folder, str) and folder.strip() for folder in folders)
            ):
                raise MCPProtocolError(-32602, "folders must be a non-empty string array")
            else:
                selected_folders = tuple(folder.strip().lower() for folder in folders)
            result = self.mail_sync.sync(
                folders=selected_folders,
                limit=int(arguments.get("limit") or 100),
                max_pages=int(arguments.get("max_pages") or 100),
                full=bool(arguments.get("full", False)),
                options=None,
            )
            return json_content(result)
        if name == "sales_context_get":
            return json_content(self.context(
                self._required(arguments, "entity_type"), self._required(arguments, "entity_id")
            ))
        if name == "sales_deals_list":
            return json_content(self.deals_page(
                status=str(arguments.get("status") or ""),
                owner_id=str(arguments.get("owner_id") or ""),
                limit=int(arguments.get("limit") or 50),
                cursor=str(arguments.get("cursor") or ""),
            ))
        if name == "sales_crm_capabilities_get":
            return json_content(self.crm.capabilities(
                self._required(arguments, "integration_id"), bool(arguments.get("live", False))
            ))
        if name == "sales_crm_operation_plan":
            result = self.crm.plan_operation(
                self._required(arguments, "integration_id"),
                self._required(arguments, "entity"), self._required(arguments, "action"),
            )
            if not result["supported"]:
                result["fallbacks"] = [
                    "store_local_canonical_record", "prepare_manual_provider_update",
                    "choose_another_configured_adapter",
                ]
            return json_content(result)
        if name == "sales_sync_report":
            return json_content(self.sync.report(str(arguments.get("integration_id") or "")))
        if name == "sales_sync_conflicts_list":
            integration_id = str(arguments.get("integration_id") or "")
            clause = " AND provider_id=?" if integration_id else ""
            parameters = (self.company_id, integration_id) if integration_id else (self.company_id,)
            values = self.state.rows(
                """SELECT * FROM sales_sync_conflicts WHERE company_id=?{} AND status='open'
                ORDER BY detected_at""".format(clause), parameters,
            )
            for value in values:
                value["local"] = json.loads(value.pop("local_json"))
                value["remote"] = json.loads(value.pop("remote_json"))
                value["resolution_data"] = json.loads(value.pop("resolution_json"))
            return json_content({"company_id": self.company_id, "conflicts": values})
        if name == "sales_followups_get":
            return json_content(self.followups(bool(arguments.get("rotting_only"))))
        if name == "sales_client_file_get":
            return json_content(self.client_file(self._required(arguments, "client")))
        if name == "sales_inquiries_list":
            return json_content(self.inquiries(int(arguments.get("limit") or 200)))
        if name == "sales_write_propose":
            return json_content(self.propose_write(arguments))
        if name == "sales_approval_decide":
            return json_content(self.decide(arguments))
        if name == "sales_approved_execute":
            return json_content(self.execute(self._required(arguments, "approval_id")))
        if name == "call_capabilities_get":
            return json_content(self.callops.capabilities())
        if name == "call_configuration_get":
            return json_content(self.callops.configuration())
        if name == "call_sessions_list":
            return json_content(self.callops.sessions(int(arguments.get("limit") or 50)))
        if name == "call_context_get":
            return json_content(self.callops.context(self._required(arguments, "call_id")))
        if name == "call_identity_resolve":
            return json_content(self.callops.resolve_identities(self._required(arguments, "call_id")))
        if name == "call_session_propose":
            return json_content(self.callops.propose_session(arguments))
        if name == "call_session_approved_execute":
            return json_content(self.callops.execute_session(self._required(arguments, "approval_id")))
        if name == "call_transcript_append":
            segments = arguments.get("segments")
            if not isinstance(segments, list):
                raise MCPProtocolError(-32602, "segments must be an array")
            return json_content(self.callops.append_transcript(
                self._required(arguments, "call_id"), self._required(arguments, "ingestion_id"), segments,
            ))
        if name == "call_consent_record":
            return json_content(self.callops.record_consent(
                self._required(arguments, "call_id"), self._required(arguments, "status"),
                self._required(arguments, "method"), str(arguments.get("evidence_segment_id") or ""),
                self._required(arguments, "actor"),
            ))
        if name == "call_recording_ingest":
            try:
                content = base64.b64decode(self._required(arguments, "audio_base64"), validate=True)
            except (ValueError, TypeError) as exc:
                raise MCPProtocolError(-32602, "audio_base64 is invalid") from exc
            return json_content(self.callops.ingest_recording(
                self._required(arguments, "call_id"), content,
                self._required(arguments, "content_type"), int(arguments.get("duration_ms") or 0),
            ))
        if name == "call_session_cancel":
            return json_content(self.callops.cancel_session(
                self._required(arguments, "call_id"), str(arguments.get("reason") or ""),
                bool(arguments.get("failure", False)),
            ))
        if name == "call_session_complete":
            return json_content(self.callops.complete_session(
                self._required(arguments, "call_id"), int(arguments.get("call_revision") or 0),
            ))
        if name == "call_outcome_propose":
            return json_content(self.callops.propose_outcome(arguments))
        if name == "call_outcome_approved_execute":
            return json_content(self.callops.execute_outcome(self._required(arguments, "approval_id")))
        if name == "funding_ask":
            return json_content(self.funding.ask(
                question=str(arguments.get("question") or ""), category=str(arguments.get("category") or ""),
                jurisdiction=str(arguments.get("jurisdiction") or ""), limit=int(arguments.get("limit") or 25),
                min_score=float(arguments.get("min_score") or 0.0), include_reviewed=bool(arguments.get("include_reviewed", False)),
            ))
        if name == "funding_sources_get":
            profile = self.funding.profile()
            return json_content({"company_id": self.company_id, "sources": self.funding.sources(),
                                 "profile": profile, "profile_gaps": self.funding.profile_gaps(profile)})
        if name == "funding_scan_run":
            source_ids = arguments.get("source_ids")
            if source_ids is not None and (not isinstance(source_ids, list) or not all(isinstance(item, str) for item in source_ids)):
                raise MCPProtocolError(-32602, "source_ids must be a string array")
            return json_content(self.funding.scan(source_ids or None))
        if name == "funding_review_set":
            return json_content(self.funding.review(
                self._required(arguments, "opportunity_id"), self._required(arguments, "status"),
                str(arguments.get("note") or ""), self._required(arguments, "by"),
            ))
        if name == "obligations_brief":
            return json_content(self.obligations.brief(
                soon_days=int(arguments.get("soon_days") or 7), watch_days=int(arguments.get("watch_days") or 30),
            ))
        if name == "obligations_list":
            return json_content({"company_id": self.company_id, "obligations": self.obligations.list(
                status=str(arguments.get("status") or ""), kind=str(arguments.get("kind") or ""),
                property_key=str(arguments.get("property_key") or ""), include_closed=bool(arguments.get("include_closed", False)),
                limit=int(arguments.get("limit") or 500),
            )})
        if name == "obligations_upsert":
            fields = arguments.get("fields")
            if not isinstance(fields, dict):
                raise MCPProtocolError(-32602, "fields must be an object")
            by = self._required(arguments, "by")
            identifier = str(arguments.get("obligation_id") or "").strip()
            try:
                if identifier:
                    return json_content(self.obligations.update(identifier, fields, by))
                return json_content(self.obligations.add(fields, by))
            except ValueError as exc:
                raise MCPProtocolError(-32602, str(exc)) from exc
        if name == "obligations_sync":
            return json_content(self.obligations.sync())
        if name == "verification_pack_preview":
            return json_content(self.verification.monthly(
                self._required(arguments, "period"), self._required(arguments, "property_key"),
            ))
        if name == "verification_input_upsert":
            fields = arguments.get("fields")
            if not isinstance(fields, dict):
                raise MCPProtocolError(-32602, "fields must be an object")
            try:
                return json_content(self.verification.upsert_input(fields, self._required(arguments, "by")))
            except ValueError as exc:
                raise MCPProtocolError(-32602, str(exc)) from exc
        if name == "verification_pack_generate":
            return json_content(self.verification.generate_monthly(
                self._required(arguments, "period"), self._required(arguments, "property_key"),
                os.environ.get("MAILOPS_VERIFICATION_ROOT", "var/verification-packs"), self._required(arguments, "by"),
            ))
        if name == "verification_aga_generate":
            return json_content(self.verification.generate_annual(
                int(arguments.get("year") or 0), self._required(arguments, "property_key"),
                os.environ.get("MAILOPS_VERIFICATION_ROOT", "var/verification-packs"), self._required(arguments, "by"),
            ))
        if name == "funding_profile_update":
            changes = arguments.get("changes")
            if not isinstance(changes, dict):
                raise MCPProtocolError(-32602, "changes must be an object")
            return json_content(self.funding.update_profile(changes, self._required(arguments, "by")))
        raise MCPProtocolError(-32601, "Unknown MailOps sales tool")

    def resources(self) -> List[Dict[str, Any]]:
        resources = [
            {"uri": "mailops://sales/schema", "name": "Canonical sales schema", "mimeType": "application/json"},
            {"uri": "mailops://sales/deals", "name": "Current sales deals", "mimeType": "application/json"},
            {"uri": "mailops://approvals/pending", "name": "Pending protected actions", "mimeType": "application/json"},
            {"uri": "mailops://crm/integrations", "name": "Configured CRM adapters", "mimeType": "application/json"},
            {"uri": "mailops://sales/sync", "name": "CRM synchronization reconciliation", "mimeType": "application/json"},
            {"uri": "mailops://sales/conflicts", "name": "Open CRM synchronization conflicts", "mimeType": "application/json"},
            {"uri": "mailops://calls/configuration", "name": "CallOps voices, playbooks and policy", "mimeType": "application/json"},
            {"uri": "mailops://calls/recent", "name": "Recent CallOps sessions", "mimeType": "application/json"},
            {"uri": "mailops://funding/latest", "name": "Latest funding, tender, program, and event matches", "mimeType": "application/json"},
            {"uri": "mailops://obligations/brief", "name": "Obligations at-risk brief", "mimeType": "application/json"},
            {"uri": "mailops://verification/packs", "name": "Generated monthly and AGA verification pack receipts", "mimeType": "application/json"},
        ]
        if self.mail_sync is not None:
            resources.append({
                "uri": "mailops://mail/sync", "name": "Email synchronization state", "mimeType": "application/json",
            })
        return resources

    def resource_templates(self) -> List[Dict[str, Any]]:
        return [
            {
                "uriTemplate": "mailops://sales/{entity_type}/{entity_id}",
                "name": "Canonical sales record with evidence", "mimeType": "application/json",
            },
            {
                "uriTemplate": "mailops://calls/{call_id}",
                "name": "Call session with transcript and business outcomes", "mimeType": "application/json",
            },
            {
                "uriTemplate": "mailops://verification/{property_key}/{period}",
                "name": "Monthly verification pack preview", "mimeType": "application/json",
            },
        ]

    def read_resource(self, uri: str) -> Dict[str, Any]:
        if uri == "mailops://mail/sync":
            if self.mail_sync is None:
                raise MCPProtocolError(-32004, "Resource not found")
            value = self.mail_sync.status()
        elif uri == "mailops://sales/schema":
            value = {
                "company_id": self.company_id,
                "schema_versions": self.state.schema_versions(),
                "entities": sorted(ENTITY_TABLES),
                "protected_write_action": "sales.record.write",
            }
        elif uri == "mailops://sales/deals":
            value = self.deals_page(limit=50)
        elif uri == "mailops://approvals/pending":
            value = {
                "company_id": self.company_id,
                "approvals": self.state.rows(
                    """SELECT approval_id,role_id,action,risk_level,revision,arguments_json,
                    evidence_json,reason,requested_at FROM approval_requests
                    WHERE company_id=? AND status='pending' ORDER BY requested_at""",
                    (self.company_id,),
                ),
            }
        elif uri == "mailops://crm/integrations":
            value = {
                "company_id": self.company_id,
                "integrations": [self._safe_integration(item) for item in self.registry.list()],
            }
        elif uri == "mailops://sales/sync":
            value = self.sync.report()
        elif uri == "mailops://sales/conflicts":
            result = self.call_tool("sales_sync_conflicts_list", {})
            value = result["structuredContent"]
        elif uri == "mailops://calls/configuration":
            value = self.callops.configuration()
        elif uri == "mailops://calls/recent":
            value = self.callops.sessions()
        elif uri == "mailops://funding/latest":
            value = self.funding.ask(limit=30)
        elif uri == "mailops://obligations/brief":
            value = self.obligations.brief()
        elif uri == "mailops://verification/packs":
            value = {"company_id": self.company_id, "packs": self.verification.list_packs()}
        elif uri.startswith("mailops://verification/"):
            parts = uri[len("mailops://verification/"):].rsplit("/", 1)
            if len(parts) != 2 or not parts[0] or not parts[1]:
                raise MCPProtocolError(-32602, "Invalid verification resource URI")
            value = self.verification.monthly(parts[1], parts[0])
        elif uri.startswith("mailops://calls/"):
            call_id = uri[len("mailops://calls/"):]
            if not call_id:
                raise MCPProtocolError(-32602, "Invalid call resource URI")
            value = self.callops.context(call_id)
        elif uri.startswith("mailops://sales/"):
            parts = uri[len("mailops://sales/"):].split("/", 1)
            if len(parts) != 2:
                raise MCPProtocolError(-32602, "Invalid sales resource URI")
            value = self.context(parts[0], parts[1])
        else:
            raise MCPProtocolError(-32004, "Resource not found")
        return {
            "contents": [{
                "uri": uri, "mimeType": "application/json",
                "text": json.dumps(value, indent=2, sort_keys=True, default=str),
            }]
        }

    def context(self, entity_type: str, entity_id: str) -> Dict[str, Any]:
        record = self.sales.get(entity_type, entity_id)
        external = self.state.rows(
            """SELECT provider_id,external_id,remote_version,remote_updated_at,payload_hash,
            metadata_json,updated_at FROM sales_external_refs
            WHERE company_id=? AND entity_type=? AND local_id=? ORDER BY provider_id""",
            (self.company_id, entity_type, entity_id),
        )
        provenance = self.state.rows(
            """SELECT provenance_id,event_type,source_type,source_id,evidence_json,observed_at,
            recorded_at FROM sales_provenance WHERE company_id=? AND entity_type=? AND entity_id=?
            ORDER BY observed_at DESC LIMIT 100""",
            (self.company_id, entity_type, entity_id),
        )
        return {
            "company_id": self.company_id, "entity_type": entity_type,
            "entity_id": entity_id, "record": record, "external_refs": external,
            "evidence": provenance,
        }

    def deals_page(
        self, status: str = "", owner_id: str = "", limit: int = 50, cursor: str = "",
    ) -> Dict[str, Any]:
        if limit < 1 or limit > 100:
            raise MCPProtocolError(-32602, "limit must be between 1 and 100")
        clauses = ["company_id=?", "deleted_at IS NULL"]
        parameters: List[Any] = [self.company_id]
        if status:
            clauses.append("status=?")
            parameters.append(status)
        if owner_id:
            clauses.append("owner_id=?")
            parameters.append(owner_id)
        cursor_time, cursor_id = decode_cursor(cursor)
        if cursor_time:
            clauses.append("(updated_at,deal_id)<(?,?)")
            parameters.extend([cursor_time, cursor_id])
        parameters.append(limit + 1)
        values = self.state.rows(
            """SELECT * FROM sales_deals WHERE {} ORDER BY updated_at DESC,deal_id DESC
            LIMIT ?""".format(" AND ".join(clauses)), parameters,
        )
        has_more = len(values) > limit
        page = values[:limit]
        next_cursor = encode_cursor(page[-1]["updated_at"], page[-1]["deal_id"]) if has_more else ""
        return {
            "company_id": self.company_id, "items": page, "next_cursor": next_cursor,
            "has_more": has_more, "limit": limit,
        }

    def followups(self, rotting_only: bool = False) -> Dict[str, Any]:
        from .realestate import deal_health
        deals = deal_health(self.state, self.company_id)
        if rotting_only:
            deals = [deal for deal in deals if deal["state"] != "on_track"]
        return {
            "company_id": self.company_id,
            "deals": deals,
            "counts": {
                key: sum(1 for deal in deals if deal["state"] == key)
                for key in ("on_track", "stale", "overdue", "rotting")
            },
        }

    def client_file(self, ref: str) -> Dict[str, Any]:
        from .realestate import client_file
        try:
            return client_file(self.state, self.company_id, ref)
        except ValueError as exc:
            raise MCPProtocolError(-32004, str(exc))

    def inquiries(self, limit: int) -> Dict[str, Any]:
        from .realestate import list_inquiries
        mailbox = str(self.state.rows(
            "SELECT primary_mailbox FROM companies WHERE company_id=?", (self.company_id,)
        )[0]["primary_mailbox"])
        return list_inquiries(self.state, self.company_id, mailbox, limit=max(1, min(limit, 500)))

    def propose_write(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        operation_id = stable_id("operation", self._required(arguments, "operation_id"))
        operation = self._required(arguments, "operation")
        if operation not in WRITE_OPERATIONS:
            raise MCPProtocolError(-32602, "Unsupported canonical write operation")
        value = arguments.get("input")
        evidence = arguments.get("evidence")
        reason = self._required(arguments, "reason")
        if not isinstance(value, dict) or not isinstance(evidence, list) or not all(
            isinstance(item, dict) for item in evidence
        ):
            raise MCPProtocolError(-32602, "input must be an object and evidence must be an object list")
        exact = {
            "operation_id": operation_id, "operation": operation,
            "input": self._materialize_input(operation_id, operation, value),
        }
        executed = self._execution(operation_id)
        if executed:
            # Check the binding before reporting success: reusing an executed operation
            # id with different input must be rejected, not answered with the old result.
            if executed["arguments_hash"] != argument_hash(exact):
                raise MCPProtocolError(-32009, "Operation id is already bound to different arguments")
            return {
                "status": "already_executed", "operation_id": operation_id,
                "approval_id": executed["approval_id"],
                "result": json.loads(executed["result_json"]),
            }
        prior_operation_requests = self.state.rows(
            """SELECT approval_id,status,arguments_json FROM approval_requests
            WHERE company_id=? AND action='sales.record.write' ORDER BY requested_at DESC""",
            (self.company_id,),
        )
        for item in prior_operation_requests:
            prior_arguments = json.loads(item["arguments_json"])
            if prior_arguments.get("operation_id") != operation_id:
                continue
            if canonical_json(prior_arguments) != canonical_json(exact):
                raise MCPProtocolError(-32009, "Operation id is already bound to different arguments")
        existing = self.state.rows(
            """SELECT approval_id,status,arguments_json,revision,requested_at FROM approval_requests
            WHERE company_id=? AND action='sales.record.write' AND arguments_json=?
            ORDER BY requested_at DESC LIMIT 1""",
            (self.company_id, canonical_json(exact)),
        )
        if existing and existing[0]["status"] in ("pending", "approved"):
            return {
                "status": existing[0]["status"], "operation_id": operation_id,
                "approval_id": existing[0]["approval_id"], "arguments": exact,
                "revision": existing[0]["revision"], "reused": True,
            }
        approval_id = self.supervisor.request_approval(
            "operations-manager", "sales.record.write", exact, evidence, reason, "high",
        )
        return {
            "status": "pending", "operation_id": operation_id,
            "approval_id": approval_id, "arguments": exact, "revision": 1,
            "approval_required": True, "executed": False,
        }

    def decide(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        approval_id = self._required(arguments, "approval_id")
        decided_by = self._required(arguments, "decided_by")
        exact = arguments.get("arguments")
        if not isinstance(exact, dict):
            raise MCPProtocolError(-32602, "Exact proposal arguments are required")
        decision = self.supervisor.decide(
            approval_id, bool(arguments.get("approve", False)), decided_by, exact,
        )
        return {
            "approval_id": decision.approval_id, "status": decision.status,
            "action": decision.action, "arguments": decision.arguments,
            "executed": False,
        }

    def execute(self, approval_id: str) -> Dict[str, Any]:
        rows = self.state.rows(
            """SELECT * FROM approval_requests WHERE company_id=? AND approval_id=?""",
            (self.company_id, approval_id),
        )
        if not rows:
            raise MCPProtocolError(-32004, "Approval not found")
        request = rows[0]
        if request["action"] != "sales.record.write" or request["status"] != "approved":
            raise MCPProtocolError(-32010, "An approved sales.record.write proposal is required")
        exact = json.loads(request["arguments_json"])
        operation_id = str(exact["operation_id"])
        previous = self._execution(operation_id)
        if previous:
            if previous["approval_id"] != approval_id or previous["arguments_hash"] != request["arguments_hash"]:
                raise MCPProtocolError(-32009, "Operation idempotency conflict")
            return {
                "status": "executed", "replayed": True, "operation_id": operation_id,
                "approval_id": approval_id, "result": json.loads(previous["result_json"]),
            }
        result = self._execute_operation(exact["operation"], exact["input"])
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO mcp_operation_executions(
                company_id,operation_id,approval_id,action,arguments_hash,result_json,executed_at)
                VALUES(?,?,?,?,?,?,?)""",
                (
                    self.company_id, operation_id, approval_id, exact["operation"],
                    request["arguments_hash"], canonical_json(result), now_iso(),
                ),
            )
        self.state.record_audit(
            "mcp.sales.execute", exact["operation"].split(".", 1)[0],
            result.get("person_id") or result.get("deal_id") or result.get("activity_id") or operation_id,
            {}, {"operation_id": operation_id, "approval_id": approval_id},
            actor="sales-mcp", company_id=self.company_id,
        )
        return {
            "status": "executed", "replayed": False, "operation_id": operation_id,
            "approval_id": approval_id, "result": result,
        }

    def _execute_operation(self, operation: str, value: Dict[str, Any]) -> Dict[str, Any]:
        if operation in ROAD_OPERATIONS:
            from .realestate import (
                move_deal_stage, record_visit_outcome, schedule_visit, set_next_action,
                update_client,
            )
            actor = str(value.get("by") or "sales-mcp")
            if operation == "client.update":
                return update_client(
                    self.state, self.company_id, str(value["person_ref"]), actor,
                    display_name=value.get("display_name"),
                    email=value.get("email"), phone=value.get("phone"),
                    preferred_areas=value.get("preferred_areas"),
                    language=value.get("language"),
                )
            if operation == "deal.move":
                return move_deal_stage(
                    self.state, self.company_id, str(value["deal_id"]),
                    str(value["stage_id"]), actor,
                    loss_reason=str(value.get("loss_reason") or ""),
                )
            if operation == "deal.next_action":
                return set_next_action(
                    self.state, self.company_id, str(value["deal_id"]),
                    str(value["action"]), str(value.get("due_at") or ""), actor,
                )
            if operation == "visit.schedule":
                return schedule_visit(
                    self.state, self.company_id, str(value["deal_id"]),
                    str(value["starts_at"]), actor,
                    address=str(value.get("address") or ""),
                    listing_ref=str(value.get("listing_ref") or ""),
                    source_message_id=str(value.get("source_message_id") or ""),
                    external_ref=str(value.get("external_ref") or ""),
                )
            return record_visit_outcome(
                self.state, self.company_id, str(value["activity_id"]),
                str(value["outcome"]), actor,
                notes=str(value.get("notes") or ""),
                availability_text=str(value.get("availability_text") or ""),
            )
        entity_type = operation.split(".", 1)[0]
        expected_id = value.get("{}_id".format(entity_type))
        if expected_id:
            try:
                existing = self.sales.get(entity_type, expected_id)
            except ValueError:
                existing = None
            if existing is not None:
                conflicting = []
                for name, expected in value.items():
                    if name not in existing or expected is None or isinstance(expected, (dict, list, tuple)):
                        continue
                    current = existing[name]
                    if isinstance(expected, str) or isinstance(current, str):
                        if str(current or "").strip().lower() != str(expected or "").strip().lower():
                            conflicting.append(name)
                    elif current != expected:
                        conflicting.append(name)
                if conflicting:
                    raise MCPProtocolError(
                        -32009,
                        "Existing {} record does not match the approved input".format(entity_type),
                        {"fields": sorted(conflicting)},
                    )
                return existing
        if operation == "person.create":
            return self.sales.create_person(SalesPersonInput(**value))
        if operation == "deal.create":
            return self.sales.create_deal(SalesDealInput(**value))
        if operation == "activity.create":
            return self.sales.create_activity(SalesActivityInput(**value))
        raise MCPProtocolError(-32602, "Unsupported canonical write operation")

    def _materialize_input(
        self, operation_id: str, operation: str, value: Dict[str, Any],
    ) -> Dict[str, Any]:
        result = dict(value)
        if operation in ROAD_OPERATIONS:
            # Updates must name the real record; a defaulted id would let an
            # approval bind to a deal or visit that does not exist.
            from .realestate import VISIT_OUTCOME_ACTIONS, _parse
            if operation == "client.update":
                if not str(result.get("person_ref") or "").strip():
                    raise MCPProtocolError(-32602, "client.update requires person_ref (person id or email)")
                if not any(str(result.get(name) or "").strip() for name in
                           ("display_name", "email", "phone", "preferred_areas", "language")):
                    raise MCPProtocolError(-32602, "client.update requires at least one field to change")
            elif operation == "deal.move":
                for name in ("deal_id", "stage_id"):
                    if not str(result.get(name) or "").strip():
                        raise MCPProtocolError(-32602, "deal.move requires {}".format(name))
            elif operation == "deal.next_action":
                for name in ("deal_id", "action"):
                    if not str(result.get(name) or "").strip():
                        raise MCPProtocolError(-32602, "deal.next_action requires {}".format(name))
                if result.get("due_at") and _parse(str(result["due_at"])) is None:
                    raise MCPProtocolError(-32602, "due_at must be an ISO datetime")
            elif operation == "visit.schedule":
                for name in ("deal_id", "starts_at"):
                    if not str(result.get(name) or "").strip():
                        raise MCPProtocolError(-32602, "visit.schedule requires {}".format(name))
                if _parse(str(result["starts_at"])) is None:
                    raise MCPProtocolError(-32602, "starts_at must be an ISO datetime")
            elif operation == "visit.outcome":
                if not str(result.get("activity_id") or "").strip():
                    raise MCPProtocolError(-32602, "visit.outcome requires activity_id")
                if result.get("outcome") not in VISIT_OUTCOME_ACTIONS:
                    raise MCPProtocolError(
                        -32602,
                        "outcome must be one of: {}".format(", ".join(sorted(VISIT_OUTCOME_ACTIONS))),
                    )
            return result
        entity = operation.split(".", 1)[0]
        result.setdefault(
            "{}_id".format(entity),
            "mcp-{}".format(hashlib.sha256(operation_id.encode("utf-8")).hexdigest()[:32]),
        )
        # Constructing the typed input catches unknown and malformed fields before approval.
        if operation == "person.create":
            SalesPersonInput(**result)
        elif operation == "deal.create":
            SalesDealInput(**result)
        elif operation == "activity.create":
            SalesActivityInput(**result)
        return result

    def _execution(self, operation_id: str) -> Optional[Dict[str, Any]]:
        rows = self.state.rows(
            """SELECT * FROM mcp_operation_executions
            WHERE company_id=? AND operation_id=?""",
            (self.company_id, operation_id),
        )
        return rows[0] if rows else None

    @staticmethod
    def _required(arguments: Dict[str, Any], name: str) -> str:
        value = str(arguments.get(name) or "").strip()
        if not value:
            raise MCPProtocolError(-32602, "{} is required".format(name))
        return value

    @staticmethod
    def _safe_integration(item: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": item["id"], "display_name": item.get("display_name") or item["id"],
            "enabled": bool(item.get("enabled")),
            "configured_secret_names": list(item.get("configured_secret_names") or []),
            "provider": (item.get("capabilities") or {}).get("provider", "generic-mcp"),
        }

    @staticmethod
    def _string() -> Dict[str, Any]:
        return {"type": "string"}

    @staticmethod
    def _string_enum(values: Iterable[str]) -> Dict[str, Any]:
        return {"type": "string", "enum": list(values)}

    @staticmethod
    def _tool(
        name: str,
        description: str,
        properties: Dict[str, Any],
        required: List[str],
        read: bool,
        idempotent: bool = True,
        open_world: bool = False,
    ) -> Dict[str, Any]:
        return {
            "name": name,
            "description": description,
            "inputSchema": {
                "type": "object", "properties": properties,
                "required": required, "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": read, "destructiveHint": False,
                "idempotentHint": idempotent, "openWorldHint": open_world,
            },
        }


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Serve Company MailOps sales operations over MCP stdio")
    result.add_argument("--db", default=os.environ.get("MAILOPS_DB", "var/mailops.db"))
    result.add_argument("--company", default=os.environ.get("MAILOPS_COMPANY_ID", "gestion-velora"))
    result.add_argument("--crm-manifest", default=os.environ.get("MAILOPS_CRM_MANIFEST", DEFAULT_MANIFEST))
    result.add_argument("--beads-workspace", default=os.environ.get("MAILOPS_BEADS_WORKSPACE", ""))
    result.add_argument("--beads-parent", default=os.environ.get("MAILOPS_BEADS_PARENT", ""))
    result.add_argument("--recording-root", default=os.environ.get("MAILOPS_CALL_RECORDING_ROOT", ""))
    return result


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    task_store = BeadsTaskStore(args.beads_workspace, args.beads_parent) if args.beads_workspace else None
    server = SalesMCPServer(
        StateStore(args.db), args.company, args.crm_manifest, task_store, args.recording_root,
    )
    for line in sys.stdin:
        try:
            request = json.loads(line)
            response = server.handle(request)
        except json.JSONDecodeError:
            response = {
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
        except MCPProtocolError as exc:
            response = {
                "jsonrpc": "2.0", "id": None,
                "error": {"code": exc.code, "message": exc.message},
            }
        if response is not None:
            sys.stdout.write(json.dumps(response, separators=(",", ":"), default=str) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
