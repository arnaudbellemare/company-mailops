from __future__ import annotations

import json
import uuid
from typing import Any, Dict, Iterable, List

from .agents import ALWAYS_APPROVAL_ACTIONS, AgentSupervisor, canonical_json
from .database import StateStore, now_iso


PLAYBOOKS: List[Dict[str, Any]] = [
    {"id": "operations-intake", "role": "operations-manager", "name": "Inbox intake and triage", "description": "Accept, merge, duplicate, snooze, decline, or review new company email cases.", "skill": "company-email-operations-manager", "triggers": ["new_message"], "facts": ["request", "people", "deadline", "language"], "allowed": ["case.classify", "task.create"], "sla": 4, "confidence": .85},
    {"id": "waiting-follow-up", "role": "operations-manager", "name": "Waiting follow-up", "description": "Prepare a follow-up when no relevant reply or resolution exists after the configured interval.", "skill": "company-email-operations-manager", "triggers": ["waiting_48h"], "facts": ["waiting_for", "last_activity", "resolution_state"], "allowed": ["reply.draft", "task.create"], "sla": 48, "confidence": .88},
    {"id": "executive-brief", "role": "operations-manager", "name": "Executive inbox brief", "description": "Summarize action, overdue, waiting, invoice, draft, stalled, and low-confidence work.", "skill": "company-email-operations-manager", "triggers": ["daily", "weekly"], "facts": ["case_counts", "deadlines", "risk"], "allowed": ["summary.prepare"], "sla": 24, "confidence": .85},
    {"id": "document-request", "role": "operations-manager", "name": "Document request", "description": "Retrieve approved company documents or identify missing authorization before drafting a response.", "skill": "company-email-operations-manager", "triggers": ["document_request"], "facts": ["requester", "document", "authorization"], "allowed": ["reply.draft", "task.create"], "sla": 24, "confidence": .90},
    {"id": "invoice-reconciliation", "role": "finance-controller", "name": "Invoice reconciliation", "description": "Reconcile invoice identity, counterparty, amount, currency, and payment evidence.", "skill": "company-email-finance-controller", "triggers": ["invoice", "payment"], "facts": ["invoice_number", "counterparty", "amount", "currency", "evidence"], "allowed": ["invoice.classify", "invoice.reconcile", "task.create"], "sla": 24, "confidence": .90},
    {"id": "overdue-invoice", "role": "finance-controller", "name": "Overdue invoice review", "description": "Prepare a review queue and follow-up draft for unpaid or overdue invoices.", "skill": "company-email-finance-controller", "triggers": ["overdue", "daily"], "facts": ["invoice_number", "due_date", "amount", "payment_state"], "allowed": ["summary.prepare", "reply.draft", "task.create"], "sla": 24, "confidence": .92},
    {"id": "payment-received", "role": "finance-controller", "name": "Payment received", "description": "Verify payment evidence and propose synchronized invoice and task outcomes.", "skill": "company-email-finance-controller", "triggers": ["payment_received"], "facts": ["invoice_number", "amount", "currency", "payment_evidence"], "allowed": ["invoice.reconcile"], "sla": 8, "confidence": .95},
    {"id": "maintenance-intake", "role": "maintenance-dispatcher", "name": "Maintenance intake", "description": "Extract issue, location, urgency, access, safety, ownership, and next action.", "skill": "company-email-maintenance-dispatcher", "triggers": ["maintenance_request"], "facts": ["issue", "location", "urgency", "access", "safety"], "allowed": ["maintenance.classify", "task.create"], "sla": 4, "confidence": .88},
    {"id": "contractor-coordination", "role": "maintenance-dispatcher", "name": "Contractor coordination", "description": "Prepare routing, scheduling, access, and reminder proposals for contractor work.", "skill": "company-email-maintenance-dispatcher", "triggers": ["contractor", "scheduled_work"], "facts": ["contractor", "scope", "access", "schedule"], "allowed": ["contractor.route_suggest", "reply.draft", "task.create"], "sla": 24, "confidence": .90},
    {"id": "safety-escalation", "role": "maintenance-dispatcher", "name": "Safety escalation", "description": "Create an immediate critical review item without down-ranking safety from learned behavior.", "skill": "company-email-maintenance-dispatcher", "triggers": ["safety", "danger", "injury"], "facts": ["hazard", "location", "people_at_risk", "current_owner"], "allowed": ["safety.escalate", "task.create"], "sla": 0, "confidence": .70},
]


class PlaybookSupervisor:
    def __init__(self, state: StateStore, company_id: str = "gestion-velora") -> None:
        self.state = state
        self.company_id = company_id
        AgentSupervisor(state, company_id)
        self.seed()

    def seed(self) -> None:
        timestamp = now_iso()
        with self.state.connect() as connection:
            for item in PLAYBOOKS:
                role = connection.execute(
                    "SELECT approval_actions_json FROM agent_roles WHERE company_id=? AND role_id=?",
                    (self.company_id, item["role"]),
                ).fetchone()
                if not role:
                    continue
                protected = sorted(set(json.loads(role["approval_actions_json"])) | ALWAYS_APPROVAL_ACTIONS)
                connection.execute(
                    """INSERT INTO agent_playbooks(
                    company_id,playbook_id,role_id,name,description,skill_name,trigger_json,
                    required_facts_json,allowed_actions_json,protected_actions_json,sla_hours,status,
                    version,minimum_confidence,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,'shadow',1,?,?,?)
                    ON CONFLICT(company_id,playbook_id) DO UPDATE SET
                    role_id=excluded.role_id,name=excluded.name,description=excluded.description,
                    skill_name=excluded.skill_name,trigger_json=excluded.trigger_json,
                    required_facts_json=excluded.required_facts_json,
                    allowed_actions_json=excluded.allowed_actions_json,
                    protected_actions_json=excluded.protected_actions_json,sla_hours=excluded.sla_hours,
                    minimum_confidence=excluded.minimum_confidence,updated_at=excluded.updated_at""",
                    (
                        self.company_id, item["id"], item["role"], item["name"], item["description"], item["skill"],
                        canonical_json(item["triggers"]), canonical_json(item["facts"]), canonical_json(item["allowed"]),
                        canonical_json(protected), item["sla"], item["confidence"], timestamp, timestamp,
                    ),
                )

    def list(self) -> List[Dict[str, Any]]:
        rows = self.state.rows(
            """SELECT ap.*,ar.display_name AS role_name FROM agent_playbooks ap JOIN agent_roles ar
            ON ar.company_id=ap.company_id AND ar.role_id=ap.role_id
            WHERE ap.company_id=? ORDER BY ar.display_name,ap.name""", (self.company_id,),
        )
        for row in rows:
            for key in ("trigger_json", "required_facts_json", "allowed_actions_json", "protected_actions_json"):
                row[key[:-5]] = json.loads(row.pop(key))
        return rows

    def evaluate(self, playbook_id: str, examples: Iterable[Dict[str, Any]], dataset_name: str) -> Dict[str, Any]:
        values = list(examples)
        if not self.state.rows(
            "SELECT playbook_id FROM agent_playbooks WHERE company_id=? AND playbook_id=?",
            (self.company_id, playbook_id),
        ):
            raise ValueError("Unknown playbook")
        total = len(values)
        if total == 0:
            raise ValueError("Evaluation requires examples")
        correct = sum(bool(item.get("correct")) for item in values)
        false_positives = sum(bool(item.get("false_positive")) for item in values)
        missed = sum(bool(item.get("missed_action")) for item in values)
        edit_ratio = sum(float(item.get("edit_ratio") or 0) for item in values) / total
        accuracy = correct / total
        score = max(0.0, accuracy - false_positives / total - missed / total - min(edit_ratio, 1.0) * .2)
        passed = total >= 10 and score >= .90 and false_positives == 0 and missed == 0 and edit_ratio <= .20
        evaluation_id = "evaluation-{}".format(uuid.uuid4().hex)
        metrics = {"accuracy": accuracy, "false_positive_rate": false_positives / total, "missed_action_rate": missed / total, "average_edit_ratio": edit_ratio}
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO playbook_evaluations(
                evaluation_id,company_id,playbook_id,dataset_name,examples,correct,false_positives,
                missed_actions,average_edit_ratio,score,passed,metrics_json,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (evaluation_id, self.company_id, playbook_id, dataset_name, total, correct, false_positives, missed, edit_ratio, score, int(passed), canonical_json(metrics), now_iso()),
            )
        self.state.record_audit("playbook.evaluate", "playbook", playbook_id, {}, {
            "evaluation_id": evaluation_id, "dataset": dataset_name, "score": score, "passed": passed,
        }, actor="playbook-supervisor", company_id=self.company_id)
        return {"evaluation_id": evaluation_id, "playbook_id": playbook_id, "examples": total, "score": score, "passed": passed, "metrics": metrics}

    def request_promotion(self, playbook_id: str, evaluation_id: str, to_status: str) -> str:
        if to_status not in ("suggest", "task_auto", "draft_auto"):
            raise ValueError("Unsupported playbook status")
        evaluation = self.state.rows(
            """SELECT pe.*,ap.status AS current_status FROM playbook_evaluations pe
            JOIN agent_playbooks ap ON ap.company_id=pe.company_id AND ap.playbook_id=pe.playbook_id
            WHERE pe.company_id=? AND pe.playbook_id=? AND pe.evaluation_id=?""",
            (self.company_id, playbook_id, evaluation_id),
        )
        if not evaluation or not evaluation[0]["passed"]:
            raise ValueError("A passing evaluation is required before promotion")
        promotion_id = "promotion-{}".format(uuid.uuid4().hex)
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO playbook_promotions(
                promotion_id,company_id,playbook_id,from_status,to_status,evaluation_id,status,
                reason,requested_at) VALUES(?,?,?,?,?,?,'pending',?,?)""",
                (promotion_id, self.company_id, playbook_id, evaluation[0]["current_status"], to_status, evaluation_id, "Passing evaluation; operator approval required", now_iso()),
            )
        return promotion_id

    def decide_promotion(self, promotion_id: str, approve: bool, decided_by: str = "") -> Dict[str, Any]:
        """Decide a pending promotion.

        Approving widens what a playbook may do on its own, so it is the protected
        action ``playbook.promote`` and needs a human grant from Company OS;
        ``decided_by`` is only the requester's label and the recorded decider is the
        human Company OS names. Rejecting only withholds that widening and stays local.
        """
        rows = self.state.rows(
            "SELECT * FROM playbook_promotions WHERE promotion_id=? AND company_id=?",
            (promotion_id, self.company_id),
        )
        if not rows or rows[0]["status"] != "pending":
            raise ValueError("Unknown or decided promotion")
        promotion = rows[0]
        status = "approved" if approve else "rejected"
        requested_by = str(decided_by or "").strip()
        company_os_request_id = ""
        if approve:
            from .company_os_approvals import require_company_os_grant

            grant = require_company_os_grant(
                "playbook.promote",
                {
                    "promotion_id": promotion_id, "playbook_id": promotion["playbook_id"],
                    "from_status": promotion["from_status"], "to_status": promotion["to_status"],
                    "evaluation_id": promotion["evaluation_id"],
                },
                promotion_id,
                "Promote playbook {} from {} to {} (evaluation {}).".format(
                    promotion["playbook_id"], promotion["from_status"], promotion["to_status"], promotion["evaluation_id"],
                ),
                mailops_company=self.company_id,
            )
            decided_by = grant["decided_by"]
            company_os_request_id = grant["approval_request_id"]
        elif not requested_by:
            raise ValueError("A named decider is required to reject a promotion")
        else:
            decided_by = requested_by
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE playbook_promotions SET status=?,decided_at=?,decided_by=? WHERE promotion_id=?",
                (status, now_iso(), decided_by, promotion_id),
            )
            if approve:
                connection.execute(
                    "UPDATE agent_playbooks SET status=?,version=version+1,updated_at=? WHERE company_id=? AND playbook_id=?",
                    (promotion["to_status"], now_iso(), self.company_id, promotion["playbook_id"]),
                )
        self.state.record_audit("playbook.promotion.decide", "playbook", promotion["playbook_id"], {
            "status": promotion["from_status"]}, {"status": promotion["to_status"] if approve else promotion["from_status"], "decision": status,
            "company_os_approval_request_id": company_os_request_id, "requested_by": requested_by}, actor=decided_by, company_id=self.company_id)
        return {"promotion_id": promotion_id, "status": status, "playbook_id": promotion["playbook_id"]}

    def report(self) -> Dict[str, Any]:
        return {
            "playbooks": self.list(),
            "evaluations": self.state.rows("SELECT * FROM playbook_evaluations WHERE company_id=? ORDER BY created_at DESC LIMIT 100", (self.company_id,)),
            "promotions": self.state.rows("SELECT * FROM playbook_promotions WHERE company_id=? ORDER BY requested_at DESC LIMIT 100", (self.company_id,)),
        }
