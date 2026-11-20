from datetime import datetime, timedelta, timezone
from typing import Dict, List

from .database import StateStore


class SummaryService:
    def __init__(self, state: StateStore) -> None:
        self.state = state

    def daily(self, now: datetime = None) -> str:
        now = now or datetime.now(timezone.utc)
        start = (now - timedelta(days=1)).isoformat()
        messages = self.state.rows(
            "SELECT subject,topic,workflow_json,confidence,web_link FROM messages WHERE received_at>=? AND source_folder='inbox' ORDER BY received_at DESC",
            (start,),
        )
        sent = self.state.rows(
            "SELECT COUNT(*) AS count FROM messages WHERE received_at>=? AND source_folder='sentitems'",
            (start,),
        )[0]["count"]
        overdue = self.state.rows(
            "SELECT dedupe_key,bead_id,due_at,status FROM task_links WHERE status!='closed' AND due_at<? ORDER BY due_at",
            (now.isoformat(),),
        )
        invoices = self.state.rows(
            "SELECT invoice_number,customer,amount,state FROM invoices WHERE updated_at>=? ORDER BY updated_at DESC",
            (start,),
        )
        from .obligations import ObligationsLedger, assess
        at_risk = []
        for row in ObligationsLedger(self.state).list(include_closed=False, limit=2000):
            level, reason = assess(row, now)
            if level in ("breached", "critical", "high", "waiting_overdue"):
                at_risk.append((level, row, reason))
        urgent = self.state.rows("SELECT message_id,case_key,reason FROM urgent_alerts WHERE status='open' ORDER BY created_at")
        lines = ["# Gestion Velora Daily Mail Brief", "", "## Urgent review"]
        lines.extend("- {} (message {}, case {})".format(x["reason"], x["message_id"], x["case_key"]) for x in urgent)
        if not urgent:
            lines.append("- No open urgent alerts.")
        lines.extend(["", "## Obligations at risk"])
        lines.extend("- [{}] {} — {} — {}".format(level.replace("_", " "), row["title"], row["counterparty"] or "no counterparty", reason) for level, row, reason in at_risk)
        if not at_risk:
            lines.append("- No obligation is breached, due this week, or waiting past its promise.")
        lines.extend(["", "## New and updated mail"])
        for item in messages:
            lines.append("- [{}] {} ({:.0%})".format(item["topic"], item["subject"], item["confidence"]))
        lines.extend(["", "## Overdue tasks"])
        lines.extend("- {} — {} — due {}".format(item["bead_id"], item["dedupe_key"], item["due_at"]) for item in overdue)
        lines.extend(["", "## Invoice changes"])
        lines.extend("- Invoice {}: {} {} ({})".format(item["invoice_number"], item["amount"] or "amount unknown", item["customer"], item["state"]) for item in invoices)
        lines.extend(["", "## Sent-mail context", "- {} sent messages collected.".format(sent)])
        if not messages and not overdue and not invoices:
            lines.append("- No material changes.")
        return "\n".join(lines)

    def weekly(self, now: datetime = None) -> str:
        now = now or datetime.now(timezone.utc)
        start = (now - timedelta(days=7)).isoformat()
        topics = self.state.rows(
            "SELECT topic,COUNT(*) AS count,AVG(confidence) AS confidence FROM messages WHERE received_at>=? AND source_folder='inbox' GROUP BY topic ORDER BY count DESC",
            (start,),
        )
        sent = self.state.rows(
            "SELECT COUNT(*) AS count FROM messages WHERE received_at>=? AND source_folder='sentitems'",
            (start,),
        )[0]["count"]
        tasks = self.state.rows("SELECT status,COUNT(*) AS count FROM task_links GROUP BY status ORDER BY status")
        invoices = self.state.rows("SELECT state,COUNT(*) AS count FROM invoices GROUP BY state ORDER BY state")
        lines = ["# Gestion Velora Weekly Mail Operations", "", "## Volume by topic"]
        lines.extend("- {}: {} ({:.0%} mean confidence)".format(x["topic"], x["count"], x["confidence"]) for x in topics)
        lines.extend(["", "## Task state"])
        lines.extend("- {}: {}".format(x["status"], x["count"]) for x in tasks)
        lines.extend(["", "## Invoice state"])
        lines.extend("- {}: {}".format(x["state"], x["count"]) for x in invoices)
        lines.extend(["", "## Sent-mail context", "- {} sent messages collected.".format(sent)])
        return "\n".join(lines)
