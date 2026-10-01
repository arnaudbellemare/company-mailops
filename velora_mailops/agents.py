from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from .database import StateStore, now_iso


ROLE_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "id": "operations-manager",
        "name": "Operations Manager",
        "skill": "company-email-operations-manager",
        "description": "Owns intake, triage, case health, follow-ups, routing, and executive summaries.",
        "allowed": ["case.classify", "case.merge_suggest", "case.snooze_suggest", "task.create", "summary.prepare", "reply.draft"],
        "approval": ["case.assign_sensitive", "reply.send", "mail.move", "mail.delete", "commitment.make", "crm.tool.call", "sales.record.write", "call.session.start", "call.recording.enable", "call.outcome.commit"],
        "threshold": 0.85,
    },
    {
        "id": "finance-controller",
        "name": "Finance Controller",
        "skill": "company-email-finance-controller",
        "description": "Reconciles invoice evidence, payment state, exceptions, and finance follow-ups.",
        "allowed": ["invoice.classify", "invoice.reconcile", "task.create", "summary.prepare", "reply.draft"],
        "approval": ["invoice.mark_paid", "payment.execute", "reply.send", "financial_commitment.make", "mail.move", "mail.delete"],
        "threshold": 0.90,
    },
    {
        "id": "maintenance-dispatcher",
        "name": "Maintenance Dispatcher",
        "skill": "company-email-maintenance-dispatcher",
        "description": "Coordinates maintenance intake, contractors, access, deadlines, and safety escalation.",
        "allowed": ["maintenance.classify", "contractor.route_suggest", "task.create", "reply.draft", "safety.escalate"],
        "approval": ["contractor.assign_sensitive", "price.accept", "schedule.commit", "reply.send", "mail.move", "mail.delete"],
        "threshold": 0.88,
    },
]

ROUTINE_OWNERS = {
    "waiting-48h": "operations-manager",
    "monday-board-summary": "operations-manager",
    "overdue-invoices": "finance-controller",
    "contractor-reminders": "maintenance-dispatcher",
    "safety-escalation": "maintenance-dispatcher",
    "insurance-expiry": "operations-manager",
    "client-followup-reminders": "operations-manager",
    "deal-rotting": "operations-manager",
    "funding-radar": "operations-manager",
    "obligations-at-risk": "finance-controller",
}

ALWAYS_APPROVAL_ACTIONS = {
    "reply.send", "mail.move", "mail.delete", "payment.execute",
    "financial_commitment.make", "commitment.make", "price.accept", "schedule.commit",
    "crm.tool.call",
    "sales.record.write",
    "call.session.start", "call.recording.enable", "call.outcome.commit",
    "connector.action",
}


#: How long an approval request stays decidable and, once approved, executable.
#: Past this point the proposal must be made again against current evidence.
APPROVAL_TTL_SECONDS = 24 * 3600


def approval_expired(request: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """True when the approval has no deadline or its deadline has passed.

    A missing deadline counts as expired so a row written without one fails closed.
    """
    value = str(request.get("expires_at") or "")
    if not value:
        return True
    deadline = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not deadline.tzinfo:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) >= deadline


def require_live_approval(request: Dict[str, Any]) -> None:
    if approval_expired(request):
        raise ValueError(
            "Approval {} expired at {}; propose the action again".format(
                request.get("approval_id", ""), request.get("expires_at") or "(no deadline)",
            )
        )


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def argument_hash(arguments: Dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(arguments).encode("utf-8")).hexdigest()


def next_daily_reset(now: Optional[datetime] = None) -> str:
    current = now or datetime.now(timezone.utc)
    tomorrow = (current + timedelta(days=1)).date()
    return datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=timezone.utc).isoformat()


class AgentSupervisor:
    """Tenant-scoped supervision for reusable agents; it never executes Outlook actions."""

    def __init__(self, state: StateStore, company_id: str = "gestion-velora") -> None:
        self.state = state
        self.company_id = company_id
        self.seed()

    def seed(self) -> None:
        timestamp = now_iso()
        # Runs on every process startup and mixes a SELECT with INSERTs, so it takes
        # the write lock up front to avoid the WAL snapshot-upgrade busy failure that
        # otherwise crashes a booting process under contention.
        with self.state.connect(immediate=True) as connection:
            company = connection.execute(
                "SELECT company_id FROM companies WHERE company_id=?", (self.company_id,)
            ).fetchone()
            if not company:
                raise ValueError("Unknown company: {}".format(self.company_id))
            for role in ROLE_DEFINITIONS:
                connection.execute(
                    """INSERT INTO agent_roles(
                    company_id,role_id,display_name,skill_name,description,allowed_actions_json,
                    approval_actions_json,confidence_threshold,enabled,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,1,?,?)
                    ON CONFLICT(company_id,role_id) DO UPDATE SET
                    display_name=excluded.display_name,skill_name=excluded.skill_name,
                    description=excluded.description,allowed_actions_json=excluded.allowed_actions_json,
                    approval_actions_json=excluded.approval_actions_json,
                    confidence_threshold=excluded.confidence_threshold,updated_at=excluded.updated_at""",
                    (
                        self.company_id, role["id"], role["name"], role["skill"], role["description"],
                        canonical_json(role["allowed"]), canonical_json(role["approval"]), role["threshold"],
                        timestamp, timestamp,
                    ),
                )
                connection.execute(
                    """INSERT OR IGNORE INTO agent_budgets(
                    company_id,role_id,period,max_runs,max_external_calls,max_cost_cents,resets_at,updated_at)
                    VALUES(?,?,'daily',250,50,2500,?,?)""",
                    (self.company_id, role["id"], next_daily_reset(), timestamp),
                )
            for routine_id, role_id in ROUTINE_OWNERS.items():
                cadence = "weekly" if routine_id == "monday-board-summary" else "daily" if routine_id in ("overdue-invoices", "insurance-expiry", "funding-radar", "obligations-at-risk") else "hourly"
                connection.execute(
                    """INSERT INTO routine_assignments(
                    company_id,routine_id,role_id,cadence,review_mode,enabled,config_json,updated_at)
                    VALUES(?,?,?,?, 'review_only',1,'{}',?)
                    ON CONFLICT(company_id,routine_id) DO NOTHING""",
                    (self.company_id, routine_id, role_id, cadence, timestamp),
                )

    def overview(self) -> Dict[str, Any]:
        company = self.state.rows("SELECT * FROM companies WHERE company_id=?", (self.company_id,))[0]
        roles = self.state.rows(
            "SELECT * FROM agent_roles WHERE company_id=? ORDER BY display_name", (self.company_id,)
        )
        routines = self.state.rows(
            """SELECT ra.*,ar.display_name AS role_name,a.last_run_at,a.next_run_at
            FROM routine_assignments ra JOIN agent_roles ar
              ON ar.company_id=ra.company_id AND ar.role_id=ra.role_id
            LEFT JOIN autopilots a ON a.autopilot_id=ra.routine_id
            WHERE ra.company_id=? ORDER BY ra.routine_id""", (self.company_id,),
        )
        approvals = self.state.rows(
            "SELECT * FROM approval_requests WHERE company_id=? AND status='pending' ORDER BY requested_at",
            (self.company_id,),
        )
        budgets = self.state.rows(
            "SELECT * FROM agent_budgets WHERE company_id=? ORDER BY role_id", (self.company_id,)
        )
        for role in roles:
            role["allowed_actions"] = json.loads(role.pop("allowed_actions_json"))
            role["approval_actions"] = json.loads(role.pop("approval_actions_json"))
        metrics = self.state.rows(
            """SELECT role_id,COUNT(*) AS runs,
            SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) AS completed,
            AVG(confidence) AS average_confidence
            FROM agent_runs WHERE company_id=? GROUP BY role_id""", (self.company_id,),
        )
        approval_metrics = self.state.rows(
            """SELECT role_id,COUNT(*) AS requests,
            SUM(CASE WHEN status='approved' THEN 1 ELSE 0 END) AS approved,
            SUM(CASE WHEN status='rejected' THEN 1 ELSE 0 END) AS rejected,
            SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending
            FROM approval_requests WHERE company_id=? GROUP BY role_id""", (self.company_id,),
        )
        audit = self.state.rows(
            """SELECT created_at,action,entity_type,entity_id,actor,after_json,evidence_hash
            FROM audit_events WHERE company_id=? AND (action LIKE 'agent.%' OR action LIKE 'playbook.%'
            OR action LIKE 'voice.%' OR action LIKE 'evidence.%')
            ORDER BY created_at DESC LIMIT 100""", (self.company_id,)
        )
        return {
            "company": company, "roles": roles, "routines": routines, "budgets": budgets,
            "pending_approvals": approvals, "performance": metrics,
            "approval_performance": approval_metrics, "audit_history": audit,
            "safety": {"automatic_sending": False, "automatic_moving": False, "automatic_deletion": False},
        }

    def record_run(
        self, role_id: str, status: str, confidence: float, evidence: Iterable[Dict[str, Any]],
        output: Dict[str, Any], routine_id: Optional[str] = None, external_calls: int = 0,
        cost_cents: int = 0,
    ) -> str:
        if status not in ("completed", "review", "failed", "blocked"):
            raise ValueError("Unsupported agent run status")
        if not 0 <= confidence <= 1:
            raise ValueError("Confidence must be between zero and one")
        budget = self.state.rows(
            "SELECT * FROM agent_budgets WHERE company_id=? AND role_id=? AND period='daily'",
            (self.company_id, role_id),
        )
        if not budget:
            raise ValueError("Unknown agent role budget")
        current = budget[0]
        reset_at = current.get("resets_at")
        if not reset_at or datetime.fromisoformat(str(reset_at).replace("Z", "+00:00")) <= datetime.now(timezone.utc):
            with self.state.connect() as connection:
                connection.execute(
                    """UPDATE agent_budgets SET used_runs=0,used_external_calls=0,
                    used_cost_cents=0,resets_at=?,updated_at=?
                    WHERE company_id=? AND role_id=? AND period='daily'""",
                    (next_daily_reset(), now_iso(), self.company_id, role_id),
                )
            current.update({"used_runs": 0, "used_external_calls": 0, "used_cost_cents": 0})
        # A limit of zero means zero allowed, not "unlimited": an operator who zeroes a
        # budget is halting the role, so the cap must still be compared.
        if current["used_runs"] + 1 > current["max_runs"]:
            raise ValueError("Daily run budget exceeded")
        if current["used_external_calls"] + external_calls > current["max_external_calls"]:
            raise ValueError("Daily external-call budget exceeded")
        if current["used_cost_cents"] + cost_cents > current["max_cost_cents"]:
            raise ValueError("Daily cost budget exceeded")
        run_id = "run-{}".format(uuid.uuid4().hex)
        timestamp = now_iso()
        usage = {"runs": 1, "external_calls": external_calls, "cost_cents": cost_cents}
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO agent_runs(
                run_id,company_id,role_id,routine_id,status,confidence,input_evidence_json,
                output_json,budget_json,started_at,completed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    run_id, self.company_id, role_id, routine_id, status, confidence,
                    canonical_json(list(evidence)), canonical_json(output), canonical_json(usage),
                    timestamp, timestamp,
                ),
            )
            connection.execute(
                """UPDATE agent_budgets SET used_runs=used_runs+1,
                used_external_calls=used_external_calls+?,used_cost_cents=used_cost_cents+?,updated_at=?
                WHERE company_id=? AND role_id=? AND period='daily'""",
                (external_calls, cost_cents, timestamp, self.company_id, role_id),
            )
        self.state.record_audit("agent.run", "agent_run", run_id, {}, {
            "company_id": self.company_id, "role_id": role_id, "routine_id": routine_id,
            "status": status, "confidence": confidence, "usage": usage,
        }, actor=role_id, company_id=self.company_id)
        return run_id

    def set_budget(
        self, role_id: str, max_runs: int, max_external_calls: int, max_cost_cents: int,
        actor: str = "operator",
    ) -> Dict[str, Any]:
        if min(max_runs, max_external_calls, max_cost_cents) < 0:
            raise ValueError("Budget limits cannot be negative")
        previous = self.state.rows(
            "SELECT * FROM agent_budgets WHERE company_id=? AND role_id=? AND period='daily'",
            (self.company_id, role_id),
        )
        if not previous:
            raise ValueError("Unknown agent role")
        with self.state.connect() as connection:
            connection.execute(
                """UPDATE agent_budgets SET max_runs=?,max_external_calls=?,max_cost_cents=?,
                updated_at=? WHERE company_id=? AND role_id=? AND period='daily'""",
                (max_runs, max_external_calls, max_cost_cents, now_iso(), self.company_id, role_id),
            )
        after = {"max_runs": max_runs, "max_external_calls": max_external_calls, "max_cost_cents": max_cost_cents}
        self.state.record_audit("agent.budget.update", "agent_role", role_id, previous[0], after, actor=actor, company_id=self.company_id)
        return after

    def update_routine(
        self, routine_id: str, role_id: str, cadence: str, enabled: bool,
        actor: str = "operator",
    ) -> Dict[str, Any]:
        if cadence not in ("hourly", "daily", "weekly"):
            raise ValueError("Unsupported routine cadence")
        if not self.state.rows(
            "SELECT role_id FROM agent_roles WHERE company_id=? AND role_id=? AND enabled=1",
            (self.company_id, role_id),
        ):
            raise ValueError("Unknown or disabled agent role")
        previous = self.state.rows(
            "SELECT * FROM routine_assignments WHERE company_id=? AND routine_id=?",
            (self.company_id, routine_id),
        )
        if not previous:
            raise ValueError("Unknown routine")
        with self.state.connect() as connection:
            connection.execute(
                """UPDATE routine_assignments SET role_id=?,cadence=?,enabled=?,updated_at=?
                WHERE company_id=? AND routine_id=?""",
                (role_id, cadence, int(enabled), now_iso(), self.company_id, routine_id),
            )
        after = {"role_id": role_id, "cadence": cadence, "enabled": enabled}
        self.state.record_audit("agent.routine.update", "routine", routine_id, previous[0], after, actor=actor, company_id=self.company_id)
        return after

    def request_approval(
        self, role_id: str, action: str, arguments: Dict[str, Any], evidence: Iterable[Dict[str, Any]],
        reason: str, risk_level: str = "high", run_id: Optional[str] = None,
        ttl_seconds: int = APPROVAL_TTL_SECONDS,
    ) -> str:
        if ttl_seconds <= 0:
            raise ValueError("Approval lifetime must be positive")
        role = self.state.rows(
            "SELECT * FROM agent_roles WHERE company_id=? AND role_id=? AND enabled=1",
            (self.company_id, role_id),
        )
        if not role:
            raise ValueError("Unknown or disabled agent role")
        allowed = set(json.loads(role[0]["allowed_actions_json"]))
        approval_actions = set(json.loads(role[0]["approval_actions_json"])) | ALWAYS_APPROVAL_ACTIONS
        if action not in allowed and action not in approval_actions:
            raise ValueError("Action is outside this role's contract")
        approval_id = "approval-{}".format(uuid.uuid4().hex)
        arguments_text = canonical_json(arguments)
        requested_at = datetime.now(timezone.utc)
        expires_at = (requested_at + timedelta(seconds=ttl_seconds)).isoformat()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO approval_requests(
                approval_id,company_id,role_id,run_id,action,risk_level,revision,arguments_json,
                arguments_hash,evidence_json,reason,status,requested_at,expires_at)
                VALUES(?,?,?,?,?,?,1,?,?,?,?, 'pending',?,?)""",
                (
                    approval_id, self.company_id, role_id, run_id, action, risk_level,
                    arguments_text, argument_hash(arguments), canonical_json(list(evidence)), reason,
                    requested_at.isoformat(), expires_at,
                ),
            )
        self.state.record_audit("agent.approval.request", "approval", approval_id, {}, {
            "company_id": self.company_id, "role_id": role_id, "action": action,
            "risk_level": risk_level, "arguments_hash": argument_hash(arguments),
        }, actor=role_id, company_id=self.company_id)
        return approval_id

    #: Local approval states from which a protected executor may still ask Company OS for
    #: its grant. Neither is authority: ``approved`` only mirrors an earlier Company OS grant.
    EXECUTABLE_STATUSES = ("pending", "approved")

    def consume_company_os_grant(self, request: Dict[str, Any], summary: str = "") -> Dict[str, Any]:
        """Obtain the Company OS human grant for one local approval, immediately before its effect.

        The local row only has to exist, match its stored argument hash, and be unexpired;
        who decided is answered by Company OS alone. On a consumed grant the row is
        mirrored (status approved, Company OS request id and human decider). A pending or
        refused answer raises and nothing may run.
        """
        from . import company_os_approvals as gate

        approval_id = str(request.get("approval_id") or "")
        if request.get("status") not in self.EXECUTABLE_STATUSES:
            raise ValueError("Approval {} is {} and cannot be executed".format(approval_id, request.get("status")))
        require_live_approval(request)
        arguments = json.loads(request["arguments_json"])
        if argument_hash(arguments) != request["arguments_hash"]:
            raise ValueError("Approval {} arguments no longer match their recorded hash".format(approval_id))
        action = str(request["action"])
        description = summary or "{} (risk {}) proposed by {}: {} [arguments sha256 {}] {}".format(
            action, request.get("risk_level", ""), request.get("role_id", ""), request.get("reason", ""),
            request["arguments_hash"], canonical_json(arguments),
        )
        try:
            grant = gate.require_company_os_grant(
                action, arguments, approval_id, description, mailops_company=self.company_id,
            )
        except gate.CompanyOSApprovalPending as exc:
            self._mirror_company_os(approval_id, None, exc.approval_request_id, "", pending=True)
            raise
        except gate.CompanyOSApprovalRejected as exc:
            self._mirror_company_os(approval_id, "rejected", exc.approval_request_id, exc.decided_by)
            raise
        self._mirror_company_os(approval_id, "approved", grant["approval_request_id"], grant["decided_by"], consumed=True)
        return grant

    def _mirror_company_os(
        self, approval_id: str, status: Optional[str], company_os_request_id: str, decided_by: str,
        pending: bool = False, consumed: bool = False,
    ) -> None:
        """Record a Company OS answer on the local row. This never authorises anything."""
        timestamp = now_iso()
        with self.state.connect() as connection:
            if status:
                connection.execute(
                    """UPDATE approval_requests SET status=?,decided_at=?,decided_by=?,
                    company_os_approval_request_id=?,company_os_decided_by=?,company_os_consumed_at=?
                    WHERE approval_id=? AND company_id=? AND status IN ('pending','approved')""",
                    (
                        status, timestamp, decided_by, company_os_request_id, decided_by,
                        timestamp if consumed else None, approval_id, self.company_id,
                    ),
                )
            elif pending and company_os_request_id:
                connection.execute(
                    "UPDATE approval_requests SET company_os_approval_request_id=? WHERE approval_id=? AND company_id=?",
                    (company_os_request_id, approval_id, self.company_id),
                )
        self.state.record_audit(
            "agent.approval.company_os",
            "approval", approval_id, {}, {
                "outcome": "consumed" if consumed else (status or "pending"),
                "company_os_approval_request_id": company_os_request_id, "decided_by": decided_by,
            },
            actor=decided_by or "company-os", company_id=self.company_id,
        )

    def record_learning(
        self, role_id: str, case_key: str, signal_type: str, proposed: Dict[str, Any],
        corrected: Dict[str, Any], approved: bool, source_message_ids: Iterable[str],
    ) -> str:
        example_id = "learning-{}".format(uuid.uuid4().hex)
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO learning_examples(
                example_id,company_id,role_id,case_key,signal_type,proposed_json,corrected_json,
                approved,source_message_ids_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    example_id, self.company_id, role_id, case_key, signal_type,
                    canonical_json(proposed), canonical_json(corrected), int(approved),
                    canonical_json(list(source_message_ids)), now_iso(),
                ),
            )
        return example_id
