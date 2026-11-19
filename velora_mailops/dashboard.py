import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from .database import StateStore


class ExecutiveDashboard:
    def __init__(self, state: StateStore, company_id: str = "gestion-velora") -> None:
        self.state = state
        self.company_id = company_id

    def data(self, now: datetime = None) -> Dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        stale = (now - timedelta(days=3)).isoformat()
        active_cutoff = (now - timedelta(days=30)).isoformat()
        action_today = self.state.rows(
            """SELECT c.case_key,c.title,c.topic,c.deadline,c.reply_due_at,c.reply_state,
            c.reply_state_reason,c.confidence FROM cases c
            JOIN messages m ON m.id=c.last_message_id
            WHERE c.reply_state IN ('needs_reply','internal_action','needs_review') AND m.received_at>=?
            ORDER BY COALESCE(NULLIF(c.reply_due_at,''),c.deadline,c.updated_at),c.confidence LIMIT 50""",
            (active_cutoff,),
        )
        needs_reply = [row for row in action_today if row["reply_state"] == "needs_reply"]
        internal_action = [row for row in action_today if row["reply_state"] == "internal_action"]
        overdue = self.state.rows(
            """SELECT c.case_key,c.title,c.deadline,c.reply_due_at,c.follow_up_at,
            c.reply_state,c.owner FROM cases c
            JOIN messages m ON m.id=c.last_message_id
            WHERE c.reply_state NOT IN ('resolved','no_reply_needed') AND m.received_at>=?
            AND ((c.reply_state='waiting_external' AND c.follow_up_at!='' AND c.follow_up_at<?)
              OR (c.reply_state!='waiting_external'
                AND COALESCE(NULLIF(c.reply_due_at,''),c.deadline) IS NOT NULL
                AND COALESCE(NULLIF(c.reply_due_at,''),c.deadline)<?))
            ORDER BY COALESCE(NULLIF(c.follow_up_at,''),NULLIF(c.reply_due_at,''),c.deadline) LIMIT 50""",
            (active_cutoff, now.isoformat(), now.isoformat()),
        )
        waiting_followup_due = [row for row in overdue if row["reply_state"] == "waiting_external"]
        waiting = self.state.rows(
            """SELECT c.case_key,c.title,c.waiting_for,c.expected_response,c.follow_up_at,
            c.reply_state_reason,c.updated_at FROM cases c
            JOIN messages m ON m.id=c.last_message_id
            WHERE c.reply_state='waiting_external' AND m.received_at>=?
            ORDER BY COALESCE(NULLIF(c.follow_up_at,''),c.updated_at) LIMIT 50""",
            (active_cutoff,),
        )
        unread = self.state.rows(
            """SELECT id,subject,sender,received_at,web_link FROM messages
            WHERE source_folder='inbox' AND read_state_known=1 AND is_read=0 AND received_at>=?
            ORDER BY received_at DESC LIMIT 50""",
            (active_cutoff,),
        )
        invoices = self.state.rows(
            "SELECT invoice_number,customer,amount,state,updated_at FROM invoices WHERE state IN ('unpaid','overdue','needs_review') ORDER BY updated_at"
        )
        review = self.state.rows(
            """SELECT id,subject,sender,topic,confidence,received_at FROM messages
            WHERE source_folder='inbox' AND confidence<0.70 AND received_at>=?
            ORDER BY received_at DESC LIMIT 50""",
            (active_cutoff,),
        )
        stale_tasks = self.state.rows(
            """SELECT bead_id,dedupe_key,status,due_at,updated_at FROM task_links
            WHERE status!='closed' AND updated_at<? ORDER BY updated_at""",
            (stale,),
        )
        draft_queue = self.state.rows(
            """SELECT r.message_id,r.case_key,r.playbook_id,r.confidence,r.missing_facts_json,
            r.approval_reasons_json,r.created_at FROM recommendations r
            LEFT JOIN feedback f ON f.message_id=r.message_id AND f.feedback_type='draft'
            JOIN messages m ON m.id=r.message_id
            WHERE f.id IS NULL AND m.received_at>=? ORDER BY r.created_at DESC LIMIT 50""",
            (active_cutoff,),
        )
        historical_unresolved = self.state.rows(
            """SELECT COUNT(*) AS count FROM cases c JOIN messages m ON m.id=c.last_message_id
            WHERE c.reply_state NOT IN ('resolved','no_reply_needed') AND m.received_at<?""",
            (active_cutoff,),
        )[0]["count"]
        action_count = self.state.rows(
            """SELECT COUNT(*) AS count FROM cases c JOIN messages m ON m.id=c.last_message_id
            WHERE c.reply_state IN ('needs_reply','internal_action','needs_review')
            AND m.received_at>=?""", (active_cutoff,)
        )[0]["count"]
        needs_reply_count = self.state.rows(
            """SELECT COUNT(*) AS count FROM cases c JOIN messages m ON m.id=c.last_message_id
            WHERE c.reply_state='needs_reply' AND m.received_at>=?""", (active_cutoff,)
        )[0]["count"]
        internal_action_count = self.state.rows(
            """SELECT COUNT(*) AS count FROM cases c JOIN messages m ON m.id=c.last_message_id
            WHERE c.reply_state='internal_action' AND m.received_at>=?""", (active_cutoff,)
        )[0]["count"]
        overdue_count = self.state.rows(
            """SELECT COUNT(*) AS count FROM cases c JOIN messages m ON m.id=c.last_message_id
            WHERE c.reply_state NOT IN ('resolved','no_reply_needed') AND m.received_at>=?
            AND ((c.reply_state='waiting_external' AND c.follow_up_at!='' AND c.follow_up_at<?)
              OR (c.reply_state!='waiting_external'
                AND COALESCE(NULLIF(c.reply_due_at,''),c.deadline) IS NOT NULL
                AND COALESCE(NULLIF(c.reply_due_at,''),c.deadline)<?))""",
            (active_cutoff, now.isoformat(), now.isoformat())
        )[0]["count"]
        waiting_count = self.state.rows(
            """SELECT COUNT(*) AS count FROM cases c JOIN messages m ON m.id=c.last_message_id
            WHERE c.reply_state='waiting_external' AND m.received_at>=?""", (active_cutoff,)
        )[0]["count"]
        unread_count = self.state.rows(
            """SELECT COUNT(*) AS count FROM messages WHERE source_folder='inbox'
            AND read_state_known=1 AND is_read=0 AND received_at>=?""", (active_cutoff,)
        )[0]["count"]
        review_count = self.state.rows(
            """SELECT COUNT(*) AS count FROM messages WHERE source_folder='inbox'
            AND confidence<0.70 AND received_at>=?""", (active_cutoff,)
        )[0]["count"]
        draft_count = self.state.rows(
            """SELECT COUNT(*) AS count FROM recommendations r
            LEFT JOIN feedback f ON f.message_id=r.message_id AND f.feedback_type='draft'
            JOIN messages m ON m.id=r.message_id
            WHERE f.id IS NULL AND m.received_at>=?""", (active_cutoff,)
        )[0]["count"]
        client_followups = self.state.rows(
            """SELECT f.followup_id,f.title,f.action_type,f.due_at,f.bead_id,
            j.journey_id,j.display_name,j.stage_id FROM client_followups f
            JOIN client_journeys j
              ON j.company_id=f.company_id AND j.journey_id=f.journey_id
            WHERE f.company_id=? AND f.status='open' ORDER BY f.due_at LIMIT 50""",
            (self.company_id,),
        )
        client_followup_count = self.state.rows(
            "SELECT COUNT(*) AS count FROM client_followups WHERE company_id=? AND status='open'",
            (self.company_id,),
        )[0]["count"]
        client_followup_overdue = self.state.rows(
            """SELECT COUNT(*) AS count FROM client_followups
            WHERE company_id=? AND status='open' AND due_at<?""",
            (self.company_id, now.isoformat()),
        )[0]["count"]
        return {
            "generated_at": now.isoformat(),
            "requires_action": action_today,
            "needs_reply": needs_reply,
            "internal_action": internal_action,
            "overdue_cases": overdue,
            "waiting_on_others": waiting,
            "waiting_followup_due": waiting_followup_due,
            "unpaid_overdue_or_ambiguous_invoices": invoices,
            "recommendations_awaiting_feedback": draft_queue,
            "stale_tasks": stale_tasks,
            "low_confidence_messages": review,
            "unread_messages": unread,
            "client_followups": client_followups,
            "counts": {
                "requires_action": int(action_count), "overdue": int(overdue_count), "waiting": int(waiting_count),
                "needs_reply": int(needs_reply_count), "internal_action": int(internal_action_count),
                "unread": int(unread_count), "waiting_followup_due": len(waiting_followup_due),
                "invoice_attention": len(invoices), "draft_review": int(draft_count),
                "stale_tasks": len(stale_tasks), "low_confidence": int(review_count),
                "historical_unresolved_backlog": int(historical_unresolved),
                "client_followups": int(client_followup_count),
                "client_followups_overdue": int(client_followup_overdue),
            },
        }

    def markdown(self, now: datetime = None) -> str:
        data = self.data(now)
        counts = data["counts"]
        lines = [
            "# Gestion Velora Executive Inbox",
            "",
            "- Needs a company reply: {}".format(counts["needs_reply"]),
            "- Internal action after acknowledgement: {}".format(counts["internal_action"]),
            "- Overdue cases: {}".format(counts["overdue"]),
            "- Waiting on others: {}".format(counts["waiting"]),
            "- Waiting follow-ups due: {}".format(counts["waiting_followup_due"]),
            "- Unread messages (separate signal): {}".format(counts["unread"]),
            "- Invoices requiring attention: {}".format(counts["invoice_attention"]),
            "- Recommendations awaiting feedback: {}".format(counts["draft_review"]),
            "- Stale tasks: {}".format(counts["stale_tasks"]),
            "- Low-confidence messages: {}".format(counts["low_confidence"]),
            "- Historical unresolved backlog (older than 30 days): {}".format(counts["historical_unresolved_backlog"]),
            "- Client follow-ups: {} ({} overdue)".format(counts["client_followups"], counts["client_followups_overdue"]),
            "",
            "## Highest-priority cases",
        ]
        seen_case_keys = set()
        priority_cases = []
        for case in data["overdue_cases"] + data["requires_action"]:
            if case["case_key"] not in seen_case_keys:
                seen_case_keys.add(case["case_key"])
                priority_cases.append(case)
        for case in priority_cases[:15]:
            lines.append("- {} — {} — due {}".format(case["case_key"], case["title"], case.get("deadline") or "not set"))
        lines.extend(["", "## Waiting on others"])
        for case in data["waiting_on_others"][:10]:
            lines.append("- {} — waiting for {} — {}".format(
                case["title"], case["waiting_for"] or "external reply",
                case["expected_response"] or "response expected",
            ))
        lines.extend(["", "## Invoice attention"])
        for invoice in data["unpaid_overdue_or_ambiguous_invoices"][:10]:
            lines.append("- Invoice {} — {} — {}".format(invoice["invoice_number"], invoice["customer"], invoice["state"]))
        lines.extend(["", "## Client follow-ups"])
        for item in data["client_followups"][:10]:
            lines.append("- {} — {} — due {} — Bead {}".format(
                item["display_name"], item["title"], item["due_at"], item["bead_id"] or "not created",
            ))
        return "\n".join(lines)


class QualityMeasurement:
    def __init__(self, state: StateStore) -> None:
        self.state = state

    def report(self) -> Dict[str, Any]:
        feedback = self.state.rows(
            """SELECT feedback_type,COUNT(*) AS reviewed,SUM(approved) AS approved
            FROM feedback GROUP BY feedback_type ORDER BY feedback_type"""
        )
        feedback_metrics: List[Dict[str, Any]] = []
        for row in feedback:
            reviewed = int(row["reviewed"])
            approved = int(row["approved"] or 0)
            feedback_metrics.append({
                "type": row["feedback_type"], "reviewed": reviewed, "approved": approved,
                "approval_rate": round(approved / max(1, reviewed), 3),
            })
        task = self.state.rows(
            "SELECT COUNT(*) AS links,COUNT(DISTINCT bead_id) AS beads FROM task_links"
        )[0]
        links, beads = int(task["links"]), int(task["beads"])
        classifications = self.state.rows(
            """SELECT COUNT(*) AS total,SUM(CASE WHEN confidence<0.70 THEN 1 ELSE 0 END) AS low
            FROM messages WHERE source_folder='inbox'"""
        )[0]
        unresolved = self.state.rows(
            "SELECT COUNT(*) AS count FROM cases WHERE status NOT IN ('done','reference') AND deadline<?",
            (datetime.now(timezone.utc).isoformat(),),
        )[0]["count"]
        return {
            "feedback_metrics": feedback_metrics,
            "duplicate_task_rate": round((links - beads) / max(1, links), 3),
            "linked_task_conversations": links,
            "classification_total": int(classifications["total"]),
            "low_confidence_rate": round(int(classifications["low"] or 0) / max(1, int(classifications["total"])), 3),
            "overdue_case_count": int(unresolved),
            "not_yet_measurable": [
                "missed-action rate requires operator feedback",
                "response time requires a complete inbound-to-outbound case sample",
                "average draft edit distance requires approved edited drafts",
            ],
        }

    def json(self) -> str:
        return json.dumps(self.report(), indent=2)
