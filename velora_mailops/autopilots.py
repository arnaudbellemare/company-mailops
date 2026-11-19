import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from .database import StateStore
from .agents import AgentSupervisor, ROUTINE_OWNERS


AUTOPILOTS: List[Dict[str, Any]] = [
    {"id": "waiting-48h", "name": "48-hour follow-up", "description": "Flags active cases waiting more than 48 hours for an external reply.", "cadence": "hourly", "hours": 1},
    {"id": "overdue-invoices", "name": "Morning overdue invoice review", "description": "Builds a review queue for unpaid, overdue, or uncertain invoices.", "cadence": "daily", "hours": 24},
    {"id": "contractor-reminders", "name": "Contractor work reminders", "description": "Flags contractor work due in the next 48 hours.", "cadence": "hourly", "hours": 1},
    {"id": "monday-board-summary", "name": "Monday board summary", "description": "Prepares a weekly board docket every Monday.", "cadence": "weekly", "hours": 24, "weekday": 0},
    {"id": "safety-escalation", "name": "Safety escalation", "description": "Escalates overdue unresolved safety cases for review.", "cadence": "hourly", "hours": 1},
    {"id": "insurance-expiry", "name": "Insurance expiry review", "description": "Flags insurance documents with a detected expiry in the next 45 days.", "cadence": "daily", "hours": 24},
    {"id": "deal-rotting", "name": "Rotting deal review", "description": "Flags open deals with no scheduled next action, a missed one, or no movement for their stage's cadence.", "cadence": "daily", "hours": 24},
    {"id": "client-followup-reminders", "name": "Client follow-up reminders", "description": "Flags due CRM callbacks, visits, appointments, and other client next actions.", "cadence": "hourly", "hours": 1},
    {"id": "obligations-at-risk", "name": "Obligations at risk", "description": "Flags ledger obligations that are breached, due within a week, or waiting on a third party past its promise.", "cadence": "daily", "hours": 24},
    {"id": "funding-radar", "name": "Funding and opportunity radar", "description": "Flags strong new public funding, tender, program, and event matches found by the daily funding scan, changed watch pages, and unreachable sources.", "cadence": "daily", "hours": 24},
]


def parse_time(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class AutopilotService:
    """Deterministic, review-only reminder checks; never mutates Outlook."""

    def __init__(self, state: StateStore, company_id: str = "gestion-velora") -> None:
        self.state = state
        self.company_id = company_id
        for definition in AUTOPILOTS:
            self.state.seed_autopilot(definition)
        self.supervisor = AgentSupervisor(state, company_id)

    def definitions(self) -> List[Dict[str, Any]]:
        return self.state.rows("SELECT * FROM autopilots ORDER BY name")

    def _effective_hours(self, definition: Dict[str, Any]) -> float:
        assignment = self.state.rows(
            "SELECT cadence FROM routine_assignments WHERE company_id=? AND routine_id=?",
            (self.supervisor.company_id, definition["id"]),
        )
        return float({"hourly": 1, "daily": 24, "weekly": 168}.get(
            str(assignment[0]["cadence"]) if assignment else "", float(definition["hours"]),
        ))

    def _due(self, definition: Dict[str, Any], now: datetime) -> bool:
        row = self.state.rows("SELECT enabled,last_run_at FROM autopilots WHERE autopilot_id=?", (definition["id"],))[0]
        if not row["enabled"]:
            return False
        assignment = self.state.rows(
            "SELECT enabled FROM routine_assignments WHERE company_id=? AND routine_id=?",
            (self.supervisor.company_id, definition["id"]),
        )
        if assignment and not assignment[0]["enabled"]:
            return False
        last = parse_time(str(row["last_run_at"] or ""))
        anchor = definition.get("weekday")
        if anchor is not None:
            # A weekday-anchored routine must be judged by the calendar, not by elapsed
            # hours: a rolling 168h window pins it to whatever weekday it first ran, so
            # a first run on a Thursday means the Monday check never fires again.
            return now.weekday() == anchor and (not last or last.date() < now.date())
        return not last or now - last >= timedelta(hours=self._effective_hours(definition))

    def _alert(self, definition: Dict[str, Any], match: Dict[str, Any]) -> bool:
        _, created = self.state.upsert_autopilot_alert(
            definition["id"], str(match.get("case_key") or ""), str(match["dedupe_key"]),
            str(match.get("severity") or "medium"), str(match["title"]), str(match["detail"]),
        )
        return created

    def _waiting(self, now: datetime) -> Iterable[Dict[str, Any]]:
        cutoff = (now - timedelta(hours=48)).isoformat()
        recent = (now - timedelta(days=30)).isoformat()
        rows = self.state.rows(
            """SELECT c.case_key,c.title,c.waiting_for,c.expected_response,c.follow_up_at,
            MAX(cm.occurred_at) AS last_activity
            FROM cases c JOIN case_messages cm ON cm.case_key=c.case_key
            JOIN task_links tl ON (tl.dedupe_key=c.case_key
              OR tl.source_message_id IN (SELECT message_id FROM case_messages WHERE case_key=c.case_key))
            WHERE c.reply_state='waiting_external' AND c.response_expected=1
            AND tl.status!='closed' AND cm.occurred_at>=?
            GROUP BY c.case_key
            HAVING (c.follow_up_at!='' AND c.follow_up_at<=?)
              OR (c.follow_up_at='' AND MAX(cm.occurred_at)<=?)""",
            (recent, now.isoformat(), cutoff),
        )
        for row in rows:
            detail = "Waiting since {}{}".format(
                row["last_activity"], " for " + row["waiting_for"] if row["waiting_for"] else "",
            )
            if row["expected_response"]:
                detail += " · Expected: {}".format(row["expected_response"])
            yield {"case_key": row["case_key"], "dedupe_key": row["case_key"], "severity": "medium", "title": "Follow up: {}".format(row["title"]), "detail": detail}

    def _invoices(self, now: datetime) -> Iterable[Dict[str, Any]]:
        recent = (now - timedelta(days=180)).isoformat()
        rows = self.state.rows(
            """SELECT i.*,COALESCE(c.title,i.customer) AS case_title
            FROM invoices i LEFT JOIN cases c ON c.case_key=i.invoice_key
            WHERE i.state IN ('overdue','unpaid','needs_review') AND i.occurred_at>=?""", (recent,),
        )
        day = now.date().isoformat()
        for row in rows:
            yield {"case_key": row["invoice_key"], "dedupe_key": "{}:{}".format(day, row["invoice_key"]), "severity": "high" if row["state"] == "overdue" else "medium", "title": "Invoice review: #{}".format(row["invoice_number"] or "unknown"), "detail": "{} · {} · {}".format(row["state"], row["customer"], row["amount"] or "amount unknown")}

    def _contractors(self, now: datetime) -> Iterable[Dict[str, Any]]:
        horizon = (now + timedelta(hours=48)).isoformat()
        rows = self.state.rows(
            """SELECT DISTINCT c.case_key,c.title,c.deadline FROM cases c
            JOIN task_links tl ON (tl.dedupe_key=c.case_key
              OR tl.source_message_id IN (SELECT message_id FROM case_messages WHERE case_key=c.case_key))
            WHERE c.request_type='contractor' AND c.status!='done' AND tl.status!='closed'
            AND c.deadline>=? AND c.deadline<=?""", (now.isoformat(), horizon),
        )
        for row in rows:
            yield {"case_key": row["case_key"], "dedupe_key": "{}:{}".format(row["case_key"], row["deadline"]), "severity": "medium", "title": "Confirm contractor: {}".format(row["title"]), "detail": "Scheduled work is due {}. Review access and attendance; no message has been sent.".format(row["deadline"])}

    def _board_summary(self, now: datetime) -> Iterable[Dict[str, Any]]:
        if now.weekday() != 0:
            return []
        monday = now.date().isoformat()
        counts = self.state.rows(
            """SELECT SUM(CASE WHEN status='action_needed' THEN 1 ELSE 0 END) AS action_needed,
            SUM(CASE WHEN status='waiting' THEN 1 ELSE 0 END) AS waiting
            FROM cases"""
        )[0]
        return [{"case_key": "", "dedupe_key": monday, "severity": "info", "title": "Monday board summary is ready for review", "detail": "{} action cases · {} waiting cases. Review before sharing with the board.".format(counts["action_needed"] or 0, counts["waiting"] or 0)}]

    def _safety(self, now: datetime) -> Iterable[Dict[str, Any]]:
        rows = self.state.rows(
            """SELECT DISTINCT c.case_key,c.title,c.deadline FROM cases c
            JOIN case_messages cm ON cm.case_key=c.case_key JOIN messages m ON m.id=cm.message_id
            JOIN task_links tl ON (tl.dedupe_key=c.case_key
              OR tl.source_message_id IN (SELECT message_id FROM case_messages WHERE case_key=c.case_key))
            WHERE c.status!='done' AND tl.status!='closed' AND c.deadline IS NOT NULL AND c.deadline<?
            AND (LOWER(m.subject||' '||m.body_preview) LIKE '%safety%'
              OR LOWER(m.subject||' '||m.body_preview) LIKE '%sécurité%'
              OR LOWER(m.subject||' '||m.body_preview) LIKE '%danger%'
              OR LOWER(m.subject||' '||m.body_preview) LIKE '%injury%')""", (now.isoformat(),),
        )
        for row in rows:
            yield {"case_key": row["case_key"], "dedupe_key": row["case_key"], "severity": "critical", "title": "Safety escalation: {}".format(row["title"]), "detail": "This safety-related case is unresolved past {}. Human review is required now.".format(row["deadline"])}

    def _insurance(self, now: datetime) -> Iterable[Dict[str, Any]]:
        rows = self.state.rows(
            """SELECT DISTINCT c.case_key,c.title,m.id,m.subject,m.body_preview FROM cases c
            JOIN case_messages cm ON cm.case_key=c.case_key JOIN messages m ON m.id=cm.message_id
            WHERE c.status!='done' AND (LOWER(m.subject||' '||m.body_preview) LIKE '%insurance%'
              OR LOWER(m.subject||' '||m.body_preview) LIKE '%assurance%')
            AND m.received_at>=?""", ((now - timedelta(days=365)).isoformat(),),
        )
        patterns = (r"\b(20\d{2})[-/]([01]?\d)[-/]([0-3]?\d)\b", r"\b([0-3]?\d)[-/]([01]?\d)[-/](20\d{2})\b")
        horizon = now + timedelta(days=45)
        for row in rows:
            text = "{} {}".format(row["subject"], row["body_preview"])
            dates: List[datetime] = []
            for index, pattern in enumerate(patterns):
                for match in re.finditer(pattern, text):
                    parts = [int(value) for value in match.groups()]
                    year, month, day = parts if index == 0 else (parts[2], parts[1], parts[0])
                    try:
                        dates.append(datetime(year, month, day, tzinfo=timezone.utc))
                    except ValueError:
                        pass
            candidates = [value for value in dates if now <= value <= horizon]
            if candidates:
                expiry = min(candidates)
                yield {"case_key": row["case_key"], "dedupe_key": "{}:{}".format(row["case_key"], expiry.date()), "severity": "high", "title": "Insurance document may expire soon", "detail": "{} contains a detected date {}. Verify that it is an expiry date before acting.".format(row["title"], expiry.date())}

    def _client_followups(self, now: datetime) -> Iterable[Dict[str, Any]]:
        rows = self.state.rows(
            """SELECT f.followup_id,f.journey_id,f.title,f.action_type,f.due_at,f.bead_id,
            j.display_name,j.stage_id FROM client_followups f
            JOIN client_journeys j
              ON j.company_id=f.company_id AND j.journey_id=f.journey_id
            WHERE f.company_id=? AND f.status='open' AND f.due_at<=? ORDER BY f.due_at""",
            (self.company_id, now.isoformat()),
        )
        for row in rows:
            yield {
                "case_key": "",
                "dedupe_key": "{}:{}".format(row["followup_id"], row["due_at"]),
                "severity": "high" if row["due_at"] < (now - timedelta(hours=24)).isoformat() else "medium",
                "title": "Client follow-up: {}".format(row["title"]),
                "detail": "{} · {} · stage {} · due {} · Bead {}. Review before contacting the client.".format(
                    row["display_name"], row["action_type"], row["stage_id"], row["due_at"], row["bead_id"] or "not created",
                ),
            }

    def _rotting_deals(self, now: datetime) -> Iterable[Dict[str, Any]]:
        """Open deals that have lost their next action.

        The mechanic a pipeline lives on: every open deal is expected to carry
        exactly one scheduled next action. Silence is the failure mode this
        catches, and silence produces no email to react to — which is why it has
        to be swept for rather than triggered.
        """
        from .realestate import deal_health
        for deal in deal_health(self.state, self.company_id, now):
            if deal["state"] == "on_track":
                continue
            yield {
                "case_key": "",
                "dedupe_key": "{}:{}:{}".format(deal["deal_id"], deal["state"], now.date()),
                "severity": "high" if deal["state"] in ("rotting", "overdue") else "medium",
                "title": "Deal needs a next action: {}".format(deal["title"]),
                "detail": "{} · stage {} · {} · idle {} day(s).{} Review before contacting the client.".format(
                    deal["person_name"] or "no client linked", deal["stage"],
                    deal["reason"], deal["idle_days"],
                    " Suggested: {}.".format(deal["suggested_action"]) if deal.get("suggested_action") else "",
                ),
            }

    def _funding_radar(self, now: datetime) -> Iterable[Dict[str, Any]]:
        """Surface what the daily funding scan found; reads the database only.

        The network scan itself runs in the scheduled ``funding-scan`` job so an
        hourly autopilot pass never blocks on a slow government site and the
        rest of the checks stay deterministic and offline.
        """
        from .funding import FundingRadar
        return FundingRadar(self.state, self.company_id).radar_alerts(now)

    def _obligations(self, now: datetime) -> Iterable[Dict[str, Any]]:
        from .obligations import ObligationsLedger
        return ObligationsLedger(self.state, self.company_id).radar_alerts(now)

    def run(self, now: Optional[datetime] = None, force: bool = False) -> Dict[str, Any]:
        current = now or datetime.now(timezone.utc)
        checks = {
            "waiting-48h": self._waiting, "overdue-invoices": self._invoices,
            "contractor-reminders": self._contractors, "monday-board-summary": self._board_summary,
            "safety-escalation": self._safety, "insurance-expiry": self._insurance,
            "client-followup-reminders": self._client_followups,
            "deal-rotting": self._rotting_deals,
            "funding-radar": self._funding_radar,
            "obligations-at-risk": self._obligations,
        }
        output: List[Dict[str, Any]] = []
        for definition in AUTOPILOTS:
            if not force and not self._due(definition, current):
                continue
            started = current.isoformat()
            try:
                matches = list(checks[definition["id"]](current))
                created = sum(1 for item in matches if self._alert(definition, item))
                status, detail = "ok", "{} review item(s); {} newly created".format(len(matches), created)
            except Exception as exc:
                matches, created, status, detail = [], 0, "error", str(exc)
            next_run = current + timedelta(hours=self._effective_hours(definition))
            self.state.record_autopilot_run(definition["id"], started, status, len(matches), created, detail, next_run.isoformat())
            agent_run_error = ""
            try:
                self.supervisor.record_run(
                    ROUTINE_OWNERS[definition["id"]], "completed" if status == "ok" else "failed", 1.0,
                    [{"type": "routine", "id": definition["id"], "started_at": started}],
                    {"matches": len(matches), "created_alerts": created, "detail": detail},
                    routine_id=definition["id"],
                )
            except ValueError as exc:
                agent_run_error = str(exc)
            output.append({"id": definition["id"], "role_id": ROUTINE_OWNERS[definition["id"]], "status": status, "matches": len(matches), "created_alerts": created, "agent_run_error": agent_run_error})
        return {"ran_at": current.isoformat(), "checks": output, "created_alerts": sum(item["created_alerts"] for item in output), "outlook_writes": False}
