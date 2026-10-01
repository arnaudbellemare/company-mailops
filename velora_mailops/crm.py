from __future__ import annotations

import json
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from .agents import AgentSupervisor, canonical_json
from .beads import TaskStore
from .crm_mcp import CRMIntegrationRegistry, MCPStdioClient, tool_is_read_only
from .crm_adapter import CRMAdapterSDK
from .database import StateStore, now_iso
from .models import TaskCandidate
from .privacy import redact


PIPELINES: Dict[str, List[str]] = {
    "sales": [
        "new_lead", "qualified", "contacted", "visit_scheduled", "visit_completed",
        "proposal_sent", "waiting_client", "won", "lost",
    ],
    "service": [
        "new_request", "contacted", "appointment_scheduled", "work_in_progress",
        "waiting_client", "completed", "cancelled",
    ],
}

FOLLOWUP_TYPES = {"call", "appointment", "visit", "email", "document", "task"}
TERMINAL_STAGES = {"won", "lost", "completed", "cancelled"}


def parse_datetime(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return result if result.tzinfo else result.replace(tzinfo=timezone.utc)


@dataclass
class CRMCallResult:
    integration_id: str
    tool_name: str
    read_only: bool
    executed: bool
    result: Dict[str, Any]
    approval_id: str = ""
    replayed: bool = False


class CRMConnector:
    """Approval-aware bridge from MailOps to an explicitly registered CRM MCP."""

    def __init__(
        self,
        state: StateStore,
        company_id: str = "gestion-velora",
        manifest: str = "config/crm-integrations.json",
    ) -> None:
        self.state = state
        self.company_id = company_id
        self.registry = CRMIntegrationRegistry(manifest)
        self.adapters = CRMAdapterSDK(self.registry)
        self.supervisor = AgentSupervisor(state, company_id)

    def list_integrations(self) -> List[Dict[str, Any]]:
        return self.registry.list()

    def tools(self, integration_id: str, timeout: float = 20.0) -> List[Dict[str, Any]]:
        with MCPStdioClient(self.registry.get(integration_id), timeout) as client:
            values = client.tools()
        self.state.record_audit(
            "crm.tools.list", "crm_integration", integration_id, {}, {"tool_count": len(values)},
            company_id=self.company_id,
        )
        return values

    def capabilities(
        self, integration_id: str, live: bool = False, timeout: float = 20.0,
    ) -> Dict[str, Any]:
        value = self.adapters.describe(integration_id, live=live, timeout=timeout)
        self.state.record_audit(
            "crm.capabilities.describe", "crm_integration", integration_id, {},
            {
                "provider": value["capabilities"]["provider"],
                "live_discovery": live,
                "operations": len(value["capabilities"]["operations"]),
                "missing_declared_tools": value["capabilities"]["missing_declared_tools"],
            },
            company_id=self.company_id,
        )
        return value

    def plan_operation(self, integration_id: str, entity: str, action: str) -> Dict[str, Any]:
        return self.adapters.plan_operation(integration_id, entity, action)

    def call(
        self,
        integration_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        approval_id: str = "",
        timeout: float = 20.0,
    ) -> CRMCallResult:
        self.registry.get(integration_id)
        policy = self.adapters.plan_tool(integration_id, tool_name)
        read_only = bool(policy["read_only"])
        exact = {"integration_id": integration_id, "tool_name": tool_name, "arguments": arguments}
        if not read_only and not approval_id:
            requested = self.supervisor.request_approval(
                "operations-manager", "crm.tool.call", exact,
                [{"type": "crm_integration", "id": integration_id}],
                "CRM {} may change customer, opportunity, appointment, or activity records.".format(
                    policy["operation"]
                ),
                risk_level=str(policy["risk"]),
            )
            return CRMCallResult(
                integration_id, tool_name, False, False,
                {"approval_arguments": exact, "note": "No CRM write was executed."}, requested,
            )
        if not read_only:
            rows = self.state.rows(
                "SELECT * FROM approval_requests WHERE company_id=? AND approval_id=?",
                (self.company_id, approval_id),
            )
            if not rows or rows[0]["status"] not in AgentSupervisor.EXECUTABLE_STATUSES:
                raise ValueError("CRM write requires a live, revision-bound approval")
            if rows[0]["action"] != "crm.tool.call" or rows[0]["arguments_json"] != canonical_json(exact):
                raise ValueError("CRM approval does not match the exact integration, tool, and arguments")
            executions = self.state.rows(
                """SELECT * FROM crm_tool_executions
                WHERE company_id=? AND approval_id=?""",
                (self.company_id, approval_id),
            )
            if executions:
                receipt = executions[0]
                if (
                    receipt["integration_id"] != integration_id
                    or receipt["tool_name"] != tool_name
                    or receipt["arguments_hash"] != rows[0]["arguments_hash"]
                ):
                    raise ValueError("CRM execution receipt conflicts with the approved operation")
                if receipt["status"] == "succeeded":
                    return CRMCallResult(
                        integration_id, tool_name, False, True,
                        json.loads(receipt["result_json"]), approval_id, True,
                    )
                if receipt["status"] == "claimed" and self._claim_is_stale(receipt, timeout):
                    self._settle_claim(
                        approval_id, "reconcile_required",
                        "claim outlived its call timeout; check the CRM for this write",
                    )
                    receipt = dict(receipt, status="reconcile_required")
                raise RuntimeError(self._unsettled_message(approval_id, receipt["status"]))
            # Company OS decides: this raises unless a person's grant for this exact write
            # was consumed just now. The claim below is the only thing between that grant
            # and the provider call, so a second call finds the claim, never a second grant.
            self.supervisor.consume_company_os_grant(rows[0])
            try:
                with self.state.connect() as connection:
                    connection.execute(
                        """INSERT INTO crm_tool_executions(
                        approval_id,company_id,integration_id,tool_name,arguments_hash,
                        result_json,executed_at,status) VALUES(?,?,?,?,?,'',?,'claimed')""",
                        (
                            approval_id, self.company_id, integration_id, tool_name,
                            rows[0]["arguments_hash"], now_iso(),
                        ),
                    )
            except sqlite3.IntegrityError:
                raise RuntimeError("CRM execution for this approval is already in progress")
        try:
            with MCPStdioClient(self.registry.get(integration_id), timeout) as client:
                result = client.call(tool_name, arguments)
        except Exception as exc:
            # The request may have reached the provider and committed there; the claim
            # stays so this approval can never be replayed into a second write.
            if not read_only:
                self._settle_claim(
                    approval_id, "reconcile_required",
                    "{}: {}".format(type(exc).__name__, redact(str(exc))[:500]),
                )
            raise
        if result.get("isError"):
            failure = "CRM tool call failed: {}".format(canonical_json(result.get("content") or result))
            if not read_only:
                self._settle_claim(approval_id, "failed", redact(failure)[:500])
            raise RuntimeError(failure)
        if not read_only:
            with self.state.connect() as connection:
                connection.execute(
                    """UPDATE crm_tool_executions SET result_json=?,executed_at=?,status='succeeded'
                    WHERE approval_id=?""",
                    (canonical_json(result), now_iso(), approval_id),
                )
        self.state.record_audit(
            "crm.tool.read" if read_only else "crm.tool.write",
            "crm_integration", integration_id, {},
                {
                    "tool_name": tool_name, "operation": policy["operation"],
                    "declared": policy["declared"], "risk": policy["risk"],
                    "argument_keys": sorted(arguments), "approval_id": approval_id,
                },
            actor="operations-manager", company_id=self.company_id,
        )
        return CRMCallResult(integration_id, tool_name, read_only, True, result, approval_id, False)

    def reconcile(self, approval_id: str, applied: bool, decided_by: str, note: str) -> Dict[str, Any]:
        """Record what a person found in the CRM for a write whose outcome was unknown.

        Settling never re-runs the write. ``applied`` records it as done; otherwise it
        is closed as not applied, and a new proposal is needed to try again.

        Settling changes the ledger of what happened, so it is a protected action
        (``crm.reconcile``): it needs a human grant from Company OS. ``decided_by`` is
        only the requester's label; the audit actor is the human Company OS names.
        """
        decided_by = str(decided_by or "").strip()
        note = str(note or "").strip()
        if not note:
            raise ValueError("Reconciliation needs what the person checked in the CRM")
        rows = self.state.rows(
            "SELECT * FROM crm_tool_executions WHERE company_id=? AND approval_id=?",
            (self.company_id, approval_id),
        )
        if not rows:
            raise ValueError("No CRM execution claim exists for this approval")
        receipt = rows[0]
        if receipt["status"] == "claimed" and self._claim_is_stale(receipt, 0):
            receipt = dict(receipt, status="reconcile_required")
        if receipt["status"] != "reconcile_required":
            raise ValueError("CRM execution is {}, not awaiting reconciliation".format(receipt["status"]))
        from .company_os_approvals import require_company_os_grant

        grant = require_company_os_grant(
            "crm.reconcile",
            {"approval_id": approval_id, "applied": bool(applied), "note": note},
            approval_id,
            "Settle CRM write {} as {}. Checked: {}".format(
                approval_id, "applied" if applied else "NOT applied", note,
            ),
            mailops_company=self.company_id,
        )
        status = "succeeded" if applied else "not_applied"
        result = {
            "reconciled": True, "applied": bool(applied), "note": redact(note),
            "company_os_approval_request_id": grant["approval_request_id"],
            "decided_by": grant["decided_by"],
        }
        with self.state.connect() as connection:
            connection.execute(
                """UPDATE crm_tool_executions SET status=?,result_json=?,executed_at=?
                WHERE company_id=? AND approval_id=? AND status IN ('claimed','reconcile_required')""",
                (status, canonical_json(result), now_iso(), self.company_id, approval_id),
            )
        self.state.record_audit(
            "crm.tool.reconcile", "crm_integration", receipt["integration_id"],
            {"status": receipt["status"]}, {
                "status": status, "approval_id": approval_id, "requested_by": decided_by,
                "company_os_approval_request_id": grant["approval_request_id"],
            },
            actor=grant["decided_by"], company_id=self.company_id,
        )
        return {"approval_id": approval_id, "status": status, "result": result}

    #: Grace past the call timeout before an open claim counts as abandoned.
    CLAIM_GRACE_SECONDS = 120

    def _claim_is_stale(self, receipt: Dict[str, Any], timeout: float) -> bool:
        claimed_at = parse_datetime(str(receipt["executed_at"]))
        age = (datetime.now(timezone.utc) - claimed_at).total_seconds()
        return age > timeout + self.CLAIM_GRACE_SECONDS

    def _settle_claim(self, approval_id: str, status: str, error: str) -> None:
        with self.state.connect() as connection:
            connection.execute(
                """UPDATE crm_tool_executions SET status=?,error=?
                WHERE company_id=? AND approval_id=? AND status='claimed'""",
                (status, error, self.company_id, approval_id),
            )

    @staticmethod
    def _unsettled_message(approval_id: str, status: str) -> str:
        if status == "claimed":
            return "CRM execution for this approval is already in progress"
        if status == "reconcile_required":
            return (
                "CRM write for {} may or may not have applied; check the CRM, then run "
                "crm-reconcile. It will not be retried under this approval.".format(approval_id)
            )
        return "CRM write for {} ended as {}; propose it again to retry".format(approval_id, status)


class ClientJourneyService:
    """Step-by-step customer follow-up state with Beads-backed next actions."""

    def __init__(
        self,
        state: StateStore,
        tasks: TaskStore,
        company_id: str = "gestion-velora",
    ) -> None:
        self.state = state
        self.tasks = tasks
        self.company_id = company_id

    def start(
        self,
        integration_id: str,
        external_client_ref: str,
        display_name: str,
        pipeline_id: str = "sales",
        owner: str = "",
        source_case_key: str = "",
    ) -> Dict[str, Any]:
        if pipeline_id not in PIPELINES:
            raise ValueError("Unsupported client pipeline")
        if not external_client_ref.strip():
            raise ValueError("External CRM client reference is required")
        existing = self.state.rows(
            """SELECT * FROM client_journeys WHERE company_id=? AND integration_id=?
            AND external_client_ref=? AND pipeline_id=?""",
            (self.company_id, integration_id, external_client_ref, pipeline_id),
        )
        if existing:
            return self.detail(existing[0]["journey_id"])
        journey_id = "journey-{}".format(uuid.uuid4().hex)
        timestamp = now_iso()
        stage = PIPELINES[pipeline_id][0]
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO client_journeys(
                journey_id,company_id,integration_id,external_client_ref,display_name,pipeline_id,
                stage_id,status,owner,source_case_key,next_action,next_action_due_at,last_contact_at,
                created_at,updated_at) VALUES(?,?,?,?,?,?,?,'active',?,?, '',NULL,NULL,?,?)""",
                (
                    journey_id, self.company_id, integration_id, external_client_ref,
                    redact(display_name.strip()) or "CRM client", pipeline_id, stage,
                    redact(owner.strip()), source_case_key, timestamp, timestamp,
                ),
            )
            connection.execute(
                """INSERT INTO client_journey_activity(
                journey_id,occurred_at,event_type,title,detail,actor,metadata_json)
                VALUES(?,?,'journey.started','Client journey started',?,'operator',?)""",
                (journey_id, timestamp, stage.replace("_", " ").title(), canonical_json({"pipeline_id": pipeline_id})),
            )
        self.state.record_audit(
            "crm.journey.start", "client_journey", journey_id, {},
            {"integration_id": integration_id, "pipeline_id": pipeline_id, "stage_id": stage},
            actor="operator", company_id=self.company_id,
        )
        return self.detail(journey_id)

    def advance(
        self,
        journey_id: str,
        stage_id: str,
        note: str,
        force: bool = False,
    ) -> Dict[str, Any]:
        journey = self._journey(journey_id)
        stages = PIPELINES[journey["pipeline_id"]]
        if stage_id not in stages:
            raise ValueError("Unsupported stage for this pipeline")
        current_index, next_index = stages.index(journey["stage_id"]), stages.index(stage_id)
        if not force and next_index not in (current_index, current_index + 1):
            raise ValueError("Client stages normally advance one step at a time; use force only after review")
        status = "done" if stage_id in TERMINAL_STAGES else "active"
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE client_journeys SET stage_id=?,status=?,updated_at=? WHERE journey_id=?",
                (stage_id, status, timestamp, journey_id),
            )
            connection.execute(
                """INSERT INTO client_journey_activity(
                journey_id,occurred_at,event_type,title,detail,actor,metadata_json)
                VALUES(?,?,'stage.changed','Client stage changed',?,'operator',?)""",
                (journey_id, timestamp, redact(note), canonical_json({"from": journey["stage_id"], "to": stage_id})),
            )
        self.state.record_audit(
            "crm.journey.stage", "client_journey", journey_id,
            {"stage_id": journey["stage_id"]}, {"stage_id": stage_id, "status": status, "note": note},
            actor="operator", company_id=self.company_id,
        )
        return self.detail(journey_id)

    def schedule_followup(
        self,
        journey_id: str,
        action_type: str,
        title: str,
        due_at: str,
        notes: str = "",
        create_task: bool = True,
    ) -> Dict[str, Any]:
        journey = self._journey(journey_id)
        if action_type not in FOLLOWUP_TYPES:
            raise ValueError("Unsupported client follow-up type")
        due = parse_datetime(due_at).astimezone(timezone.utc)
        clean_title = redact(title.strip())
        if not clean_title:
            raise ValueError("Client follow-up title is required")
        existing = self.state.rows(
            """SELECT * FROM client_followups WHERE company_id=? AND journey_id=?
            AND action_type=? AND title=? AND due_at=?""",
            (self.company_id, journey_id, action_type, clean_title, due.isoformat()),
        )
        if existing:
            return existing[0]
        followup_id = "followup-{}".format(uuid.uuid4().hex)
        timestamp = now_iso()
        bead_id = ""
        candidate = TaskCandidate(
            dedupe_key="crm-followup:{}:{}".format(self.company_id, followup_id),
            title=clean_title,
            description=(
                "CRM client journey: {journey}\nIntegration: {integration}\nStage: {stage}\n"
                "Action: {action}\nDue: {due}\n\nNotes: {notes}\n\n"
                "## Acceptance Criteria\n\n- The contact outcome or appointment evidence is recorded.\n"
                "- The client journey stage and CRM state agree before closure."
            ).format(
                journey=journey_id, integration=journey["integration_id"], stage=journey["stage_id"],
                action=action_type, due=due.isoformat(), notes=redact(notes),
            ),
            priority=1 if action_type in ("call", "appointment", "visit") else 2,
            due_at=due,
            labels=["crm", "client-followup", action_type, journey["pipeline_id"]],
            external_ref="crm:{}:{}:{}".format(journey["integration_id"], journey["external_client_ref"], followup_id),
            message_id="crm:{}".format(journey_id),
        )
        if create_task:
            bead_id = self.tasks.upsert(candidate)
            self.state.upsert_task_link(candidate, bead_id)
            self.state.set_task_board_column(
                bead_id, "today" if due.date() <= datetime.now(timezone.utc).date() else "triage"
            )
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO client_followups(
                followup_id,company_id,journey_id,action_type,title,notes,due_at,status,bead_id,
                external_activity_ref,reminder_count,last_reminded_at,outcome,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,'open',?,'',0,NULL,'',?,?)""",
                (
                    followup_id, self.company_id, journey_id, action_type, clean_title,
                    redact(notes), due.isoformat(), bead_id, timestamp, timestamp,
                ),
            )
            connection.execute(
                "UPDATE client_journeys SET next_action=?,next_action_due_at=?,updated_at=? WHERE journey_id=?",
                (clean_title, due.isoformat(), timestamp, journey_id),
            )
            connection.execute(
                """INSERT INTO client_journey_activity(
                journey_id,occurred_at,event_type,title,detail,actor,metadata_json)
                VALUES(?,?,'followup.scheduled','Follow-up scheduled',?,'operator',?)""",
                (journey_id, timestamp, clean_title, canonical_json({"followup_id": followup_id, "bead_id": bead_id, "due_at": due.isoformat()})),
            )
        self.state.record_audit(
            "crm.followup.schedule", "client_followup", followup_id, {},
            {"journey_id": journey_id, "action_type": action_type, "due_at": due.isoformat(), "bead_id": bead_id},
            actor="operator", company_id=self.company_id,
        )
        return self.state.rows("SELECT * FROM client_followups WHERE followup_id=?", (followup_id,))[0]

    def complete_followup(self, followup_id: str, outcome: str) -> Dict[str, Any]:
        if not outcome.strip():
            raise ValueError("Client follow-up outcome evidence is required")
        rows = self.state.rows(
            "SELECT f.*,j.journey_id FROM client_followups f JOIN client_journeys j ON j.journey_id=f.journey_id WHERE f.followup_id=? AND f.company_id=?",
            (followup_id, self.company_id),
        )
        if not rows:
            raise ValueError("Unknown client follow-up")
        item = rows[0]
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE client_followups SET status='done',outcome=?,updated_at=? WHERE followup_id=?",
                (redact(outcome), timestamp, followup_id),
            )
            connection.execute(
                "UPDATE client_journeys SET last_contact_at=?,next_action='',next_action_due_at=NULL,updated_at=? WHERE journey_id=?",
                (timestamp, timestamp, item["journey_id"]),
            )
            connection.execute(
                """INSERT INTO client_journey_activity(
                journey_id,occurred_at,event_type,title,detail,actor,metadata_json)
                VALUES(?,?,'followup.completed','Follow-up completed',?,'operator',?)""",
                (item["journey_id"], timestamp, redact(outcome), canonical_json({"followup_id": followup_id, "bead_id": item["bead_id"]})),
            )
        if item["bead_id"]:
            self.tasks.update_status(item["bead_id"], "closed", outcome)
            self.state.update_task_status(item["bead_id"], "closed")
            self.state.set_task_board_column(item["bead_id"], "done")
        self.state.record_audit(
            "crm.followup.complete", "client_followup", followup_id,
            {"status": item["status"]}, {"status": "done", "outcome": outcome},
            actor="operator", company_id=self.company_id,
        )
        return self.state.rows("SELECT * FROM client_followups WHERE followup_id=?", (followup_id,))[0]

    def claim_due(self, now: Optional[datetime] = None, cooldown_hours: int = 24) -> List[Dict[str, Any]]:
        current = now or datetime.now(timezone.utc)
        cutoff = (current - timedelta(hours=cooldown_hours)).isoformat()
        values = self.state.rows(
            """SELECT f.*,j.display_name,j.integration_id,j.external_client_ref,j.stage_id
            FROM client_followups f JOIN client_journeys j ON j.journey_id=f.journey_id
            WHERE f.company_id=? AND f.status='open' AND f.due_at<=?
            AND (f.last_reminded_at IS NULL OR f.last_reminded_at<=?) ORDER BY f.due_at""",
            (self.company_id, current.isoformat(), cutoff),
        )
        if values:
            with self.state.connect() as connection:
                connection.executemany(
                    """UPDATE client_followups SET last_reminded_at=?,reminder_count=reminder_count+1,
                    updated_at=? WHERE followup_id=?""",
                    [(current.isoformat(), current.isoformat(), item["followup_id"]) for item in values],
                )
            for item in values:
                self.state.record_audit(
                    "crm.followup.remind", "client_followup", item["followup_id"], {},
                    {"due_at": item["due_at"], "bead_id": item["bead_id"]},
                    actor="operations-manager", company_id=self.company_id,
                )
        return values

    def list(self, status: str = "", limit: int = 100) -> List[Dict[str, Any]]:
        where = "AND j.status=?" if status else ""
        params: tuple = (self.company_id, status, limit) if status else (self.company_id, limit)
        return self.state.rows(
            """SELECT j.*,
            SUM(CASE WHEN f.status='open' THEN 1 ELSE 0 END) AS open_followups,
            MIN(CASE WHEN f.status='open' THEN f.due_at END) AS next_followup_due
            FROM client_journeys j LEFT JOIN client_followups f ON f.journey_id=j.journey_id
            WHERE j.company_id=? {} GROUP BY j.journey_id
            ORDER BY COALESCE(next_followup_due,j.updated_at) LIMIT ?""".format(where), params,
        )

    def detail(self, journey_id: str) -> Dict[str, Any]:
        journey = self._journey(journey_id)
        journey["followups"] = self.state.rows(
            "SELECT * FROM client_followups WHERE journey_id=? ORDER BY due_at", (journey_id,)
        )
        journey["activity"] = self.state.rows(
            "SELECT * FROM client_journey_activity WHERE journey_id=? ORDER BY occurred_at", (journey_id,)
        )
        journey["available_stages"] = PIPELINES[journey["pipeline_id"]]
        return journey

    def brief(self, journey_id: str, language: str = "fr") -> Dict[str, Any]:
        journey = self.detail(journey_id)
        open_items = [value for value in journey["followups"] if value["status"] == "open"]
        next_item = open_items[0] if open_items else None
        if language == "fr":
            text = "Client {}. Étape actuelle : {}. ".format(journey["display_name"], journey["stage_id"].replace("_", " "))
            text += "Prochaine action : {}, prévue le {}.".format(next_item["title"], next_item["due_at"]) if next_item else "Aucun suivi ouvert."
        else:
            text = "Client {}. Current stage: {}. ".format(journey["display_name"], journey["stage_id"].replace("_", " "))
            text += "Next action: {}, due {}.".format(next_item["title"], next_item["due_at"]) if next_item else "No open follow-up."
        return {"journey": journey, "spoken_text": text}

    def _journey(self, journey_id: str) -> Dict[str, Any]:
        rows = self.state.rows(
            "SELECT * FROM client_journeys WHERE journey_id=? AND company_id=?",
            (journey_id, self.company_id),
        )
        if not rows:
            raise ValueError("Unknown client journey")
        return rows[0]
