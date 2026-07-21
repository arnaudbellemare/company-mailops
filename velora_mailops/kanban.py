import argparse
import json
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .dashboard import ExecutiveDashboard
from .database import StateStore
from .agents import AgentSupervisor
from .playbooks import PlaybookSupervisor
from .intelligence import SQUADS
from .privacy import redact
from .documents import (
    DocumentExtractionService, DocumentPreviewService, DocumentRepository,
    DocumentThumbnailService,
)
from .outlook import GraphOutlookClient, OutlookClient


COLUMNS = ("triage", "today", "in_progress", "waiting", "done")
ALERT_STATUSES = ("open", "acknowledged", "resolved", "dismissed")
STATIC_ROOT = Path(__file__).resolve().parent / "web"

#: Policy for the dashboard shell and its vendored assets. `worker-src 'self'`
#: is what lets the PDF engine start its own same-origin worker; without it the
#: browser falls back to child-src/script-src and the behaviour varies. No
#: 'unsafe-eval' or 'wasm-unsafe-eval' is granted — the optional WebAssembly
#: decoders are deliberately not vendored, so nothing needs to compile WASM.
SHELL_CSP = (
    "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; "
    "worker-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'"
)


def parse_time(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo else result.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class BeadsClient:
    def __init__(self, workspace: str) -> None:
        self.workspace = Path(workspace)
        self.executable = shutil.which("br") or "/Users/cno/.local/bin/br"
        if not Path(self.executable).exists():
            raise RuntimeError("The Beads executable 'br' was not found")

    def run(self, arguments: List[str]) -> Any:
        process = subprocess.run(
            [self.executable] + arguments + ["--json"], cwd=str(self.workspace),
            capture_output=True, text=True, check=False, timeout=30,
        )
        if process.returncode:
            raise RuntimeError(redact((process.stderr or process.stdout or "Beads command failed").strip()))
        return json.loads(process.stdout) if process.stdout.strip() else {}

    def issues(self) -> List[Dict[str, Any]]:
        result = self.run(["list", "--all", "--limit", "0"])
        values = result.get("issues", []) if isinstance(result, dict) else result
        return [item for item in values if self.is_mail_task(item)]

    @staticmethod
    def is_mail_task(issue: Dict[str, Any]) -> bool:
        issue_id = str(issue.get("id", ""))
        external = str(issue.get("external_ref") or "")
        labels = {str(value).lower() for value in issue.get("labels", [])}
        return (
            issue_id.startswith("gvmail-p0x.")
            or external.startswith("mailops:")
            or external.startswith("outlook:")
            or "email" in labels
        ) and issue.get("issue_type") != "epic"

    def move(self, issue_id: str, column: str, current_status: str) -> None:
        if column == "done":
            if current_status != "closed":
                self.run(["close", issue_id, "--reason", "Closed from MailOps Kanban"])
            return
        if current_status == "closed":
            self.run(["reopen", issue_id, "--reason", "Reopened from MailOps Kanban"])
        desired = "in_progress" if column in ("in_progress", "waiting") else "open"
        self.run(["update", issue_id, "--status", desired])

    def update(self, issue_id: str, changes: Dict[str, Any]) -> None:
        arguments = ["update", issue_id]
        if "title" in changes:
            title = str(changes["title"]).strip()
            if not title:
                raise ValueError("Title cannot be empty")
            arguments.extend(["--title", title[:240]])
        if "priority" in changes:
            priority = int(changes["priority"])
            if priority not in range(5):
                raise ValueError("Priority must be between 0 and 4")
            arguments.extend(["--priority", str(priority)])
        if "due_at" in changes:
            due_at = str(changes["due_at"] or "")
            if due_at and not parse_time(due_at):
                raise ValueError("Due date is invalid")
            arguments.extend(["--due", due_at])
        if "assignee" in changes:
            arguments.extend(["--assignee", str(changes["assignee"] or "")[:120]])
        if len(arguments) == 2:
            raise ValueError("No supported changes supplied")
        self.run(arguments)


class KanbanService:
    def __init__(
        self,
        db_path: str,
        workspace: str,
        company_id: str = "gestion-velora",
        outlook: Optional[OutlookClient] = None,
    ) -> None:
        self.state = StateStore(db_path)
        self.company_id = company_id
        self.supervisor = AgentSupervisor(self.state, company_id)
        self.playbooks = PlaybookSupervisor(self.state, company_id)
        for squad in SQUADS:
            self.state.seed_squad(squad)
        routing = {
            "payment": ("finance", "Invoice or payment workflow"),
            "contractor": ("maintenance", "Contractor or maintenance workflow"),
            "safety": ("maintenance", "Safety review and maintenance escalation"),
            "tenant": ("leasing", "Tenant, occupancy or access workflow"),
            "board": ("board-legal", "Board approval or governance workflow"),
            "legal": ("board-legal", "Legal or insurance workflow"),
        }
        for case in self.state.rows(
            """SELECT c.case_key,c.request_type,c.topic,c.confidence FROM cases c
            LEFT JOIN case_assignments ca ON ca.case_key=c.case_key
            WHERE ca.case_key IS NULL OR ca.routing_status='recommended'"""
        ):
            squad_id, reason = routing.get(case["request_type"], ("operations", "General operations workflow"))
            if case["topic"] == "Contractors / Maintenance":
                squad_id, reason = "maintenance", "Contractor or maintenance classification"
            elif case["topic"] == "Tenants / Leasing":
                squad_id, reason = "leasing", "Tenant or leasing classification"
            elif case["topic"] in ("Finance / Payments", "Invoices"):
                squad_id, reason = "finance", "Finance or invoice classification"
            self.state.recommend_case_assignment(
                case["case_key"], "Arnaud Bellemare", squad_id, float(case["confidence"] or 0), reason,
            )
        self.beads = BeadsClient(workspace)
        self.outlook = outlook
        self.document_repository = DocumentRepository(self.state, company_id)
        self.document_preview = DocumentPreviewService(self.state, outlook, company_id) if outlook else None
        self.document_extraction = DocumentExtractionService(self.state, outlook, company_id) if outlook else None
        # Cached beside the database rather than in the workspace: it is runtime
        # state, so it belongs with var/ where the backup sweep can prune it.
        self.document_thumbnails = DocumentThumbnailService(
            self.document_preview, str(Path(db_path).resolve().parent / "thumbnails"),
        ) if self.document_preview else None
        self._preview_tickets: Dict[str, Dict[str, Any]] = {}
        self._preview_ticket_lock = threading.Lock()

    def _context_maps(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        links = {row["bead_id"]: row for row in self.state.rows("SELECT * FROM task_links")}
        messages = {row["id"]: row for row in self.state.rows("SELECT * FROM messages")}
        cases = {row["case_key"]: row for row in self.state.rows("SELECT * FROM cases")}
        board = {row["bead_id"]: row for row in self.state.rows("SELECT * FROM task_board_state")}
        recommendations = {
            row["message_id"]: row for row in self.state.rows(
                "SELECT * FROM recommendations ORDER BY created_at"
            )
        }
        invoices = {row["invoice_key"]: row for row in self.state.rows("SELECT * FROM invoices")}
        assignments = {row["case_key"]: row for row in self.state.rows(
            """SELECT ca.*,s.name AS squad_name,s.color AS squad_color,s.review_required
            FROM case_assignments ca LEFT JOIN squads s ON s.squad_id=ca.squad_id"""
        )}
        watchers: Dict[str, List[str]] = {}
        for row in self.state.rows("SELECT case_key,watcher FROM case_watchers ORDER BY watcher"):
            watchers.setdefault(row["case_key"], []).append(row["watcher"])
        alerts: Dict[str, List[Dict[str, Any]]] = {}
        for row in self.state.rows("SELECT * FROM autopilot_alerts WHERE status='open' ORDER BY created_at DESC"):
            alerts.setdefault(row["case_key"], []).append(row)
        client_followups = {row["bead_id"]: row for row in self.state.rows(
            """SELECT f.*,j.integration_id,j.external_client_ref,j.display_name,j.pipeline_id,
            j.stage_id,j.status AS journey_status,j.next_action,j.next_action_due_at,j.owner AS journey_owner
            FROM client_followups f JOIN client_journeys j
              ON j.company_id=f.company_id AND j.journey_id=f.journey_id
            WHERE f.company_id=? AND f.bead_id!=''""",
            (self.company_id,),
        )}
        participants: Dict[str, List[Dict[str, Any]]] = {}
        for row in self.state.rows(
            """SELECT cp.case_key,cp.email,cp.role,r.display_name,r.relationship_type,r.preferred_language
            FROM case_participants cp LEFT JOIN relationships r ON r.email=cp.email
            ORDER BY cp.case_key,cp.email"""
        ):
            participants.setdefault(row["case_key"], []).append(row)
        return {
            "links": links, "messages": messages, "cases": cases, "board": board,
            "recommendations": recommendations, "invoices": invoices,
            "participants": participants, "assignments": assignments, "watchers": watchers,
            "alerts": alerts,
            "client_followups": client_followups,
        }

    @staticmethod
    def _column(issue: Dict[str, Any], link: Dict[str, Any], override: Dict[str, Any]) -> str:
        if override and override.get("board_column") in COLUMNS:
            return str(override["board_column"])
        if str(issue.get("status")) == "closed" or str(link.get("status")) == "closed":
            return "done"
        if str(link.get("status")) == "waiting":
            return "waiting"
        if str(issue.get("status")) == "in_progress":
            return "in_progress"
        due = parse_time(str(issue.get("due_at") or link.get("due_at") or ""))
        if int(issue.get("priority") if issue.get("priority") is not None else 4) <= 1 or (due and due <= datetime.now(timezone.utc) + timedelta(hours=24)):
            return "today"
        return "triage"

    def board(self) -> Dict[str, Any]:
        context = self._context_maps()
        cards: List[Dict[str, Any]] = []
        for issue in self.beads.issues():
            issue_id = str(issue["id"])
            link = context["links"].get(issue_id, {})
            message_id = str(link.get("source_message_id") or "")
            external = str(issue.get("external_ref") or "")
            if not message_id and external.startswith("outlook:"):
                message_id = external[len("outlook:"):]
            message = context["messages"].get(message_id, {})
            case_key = str(link.get("dedupe_key") or message.get("task_key") or "")
            case = context["cases"].get(case_key, {})
            recommendation = context["recommendations"].get(message_id, {})
            invoice = context["invoices"].get(case_key, {})
            assignment = context["assignments"].get(case_key, {})
            override = context["board"].get(issue_id, {})
            column = self._column(issue, link, override)
            missing = json.loads(recommendation.get("missing_facts_json") or "[]")
            approvals = json.loads(recommendation.get("approval_reasons_json") or "[]")
            evidence = json.loads(recommendation.get("evidence_json") or "[]")
            client = context["client_followups"].get(issue_id, {})
            cards.append({
                "id": issue_id,
                "title": redact(str(issue.get("title") or message.get("subject") or "Untitled email task")),
                "description": redact(str(issue.get("description") or "")),
                "status": str(issue.get("status") or "open"),
                "column": column,
                "priority": int(issue.get("priority") if issue.get("priority") is not None else 4),
                "labels": list(issue.get("labels") or []),
                "assignee": str(issue.get("assignee") or ""),
                "due_at": str(issue.get("due_at") or link.get("due_at") or ""),
                "updated_at": str(issue.get("updated_at") or ""),
                "mail": {
                    "message_id": message_id,
                    "subject": redact(str(message.get("subject") or "")),
                    "sender": str(message.get("sender") or ""),
                    "received_at": str(message.get("received_at") or ""),
                    "topic": str(message.get("topic") or ""),
                    "confidence": float(message.get("confidence") or 0),
                    "preview": redact(str(message.get("body_preview") or "")),
                    "web_link": str(message.get("web_link") or ""),
                    "workflow": json.loads(message.get("workflow_json") or "[]"),
                },
                "case": {
                    "key": case_key,
                    "status": str(case.get("status") or ""),
                    "owner": str(case.get("owner") or "Gestion Velora"),
                    "waiting_for": str(case.get("waiting_for") or ""),
                    "answered_summary": str(case.get("answered_summary") or ""),
                    "resolution_evidence": str(case.get("resolution_evidence") or ""),
                    "participants": context["participants"].get(case_key, []),
                },
                "assignment": {
                    "owner": str(assignment.get("owner") or case.get("owner") or "Arnaud Bellemare"),
                    "squad_id": str(assignment.get("squad_id") or "operations"),
                    "squad_name": str(assignment.get("squad_name") or "Operations"),
                    "squad_color": str(assignment.get("squad_color") or "#65716d"),
                    "routing_status": str(assignment.get("routing_status") or "recommended"),
                    "routing_confidence": float(assignment.get("routing_confidence") or 0),
                    "routing_reason": str(assignment.get("routing_reason") or "General operations workflow"),
                    "review_required": bool(assignment.get("review_required", True)),
                    "watchers": context["watchers"].get(case_key, []),
                },
                "alerts": context["alerts"].get(case_key, []),
                "recommendation": {
                    "playbook_id": str(recommendation.get("playbook_id") or ""),
                    "missing_facts": missing,
                    "approval_reasons": approvals,
                    "evidence": evidence,
                },
                "invoice": {
                    "number": str(invoice.get("invoice_number") or ""),
                    "customer": str(invoice.get("customer") or ""),
                    "amount": str(invoice.get("amount") or ""),
                    "state": str(invoice.get("state") or ""),
                },
                "client": {
                    "journey_id": str(client.get("journey_id") or ""),
                    "integration_id": str(client.get("integration_id") or ""),
                    "display_name": str(client.get("display_name") or ""),
                    "pipeline_id": str(client.get("pipeline_id") or ""),
                    "stage_id": str(client.get("stage_id") or ""),
                    "journey_status": str(client.get("journey_status") or ""),
                    "action_type": str(client.get("action_type") or ""),
                    "followup_id": str(client.get("followup_id") or ""),
                    "followup_status": str(client.get("status") or ""),
                    "next_action": str(client.get("next_action") or ""),
                    "next_action_due_at": str(client.get("next_action_due_at") or ""),
                },
                "related_beads": [],
            })
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for card in cards:
            group_key = card["case"]["key"] or "bead:{}".format(card["id"])
            grouped.setdefault(group_key, []).append(card)
        merged_cards: List[Dict[str, Any]] = []
        for values in grouped.values():
            values.sort(key=lambda item: (item["status"] == "closed", item["priority"], -len(item["description"]), item["id"]))
            primary = values[0]
            primary["related_beads"] = [
                {"id": item["id"], "title": item["title"], "status": item["status"]}
                for item in values[1:]
            ]
            primary["labels"] = list(dict.fromkeys(label for item in values for label in item["labels"]))
            merged_cards.append(primary)
        cards = merged_cards
        cards.sort(key=lambda item: (
            COLUMNS.index(item["column"]), item["priority"], item["due_at"] or "9999", item["title"].lower()
        ))
        latest = self.state.rows("SELECT MAX(last_seen_at) AS value FROM messages")[0]["value"]
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "latest_mail_sync": latest,
            "columns": list(COLUMNS),
            "cards": cards,
            "counts": {column: sum(card["column"] == column for card in cards) for column in COLUMNS},
            "docket": ExecutiveDashboard(self.state, self.company_id).data()["counts"],
            "open_alerts": self.state.rows("SELECT COUNT(*) AS value FROM autopilot_alerts WHERE status='open'")[0]["value"],
            "agent_supervision": self.supervisor.overview(),
        }

    def field_sales(self) -> Dict[str, Any]:
        """Return the tenant-scoped, read-only field-day workspace model.

        This view deliberately materializes only operational context. It never
        returns approval secrets, raw provider payloads, or mutation tokens.
        """
        board = self.board()
        now = datetime.now(timezone.utc)

        def due_key(item: Dict[str, Any]) -> Tuple[int, str]:
            due_at = parse_time(str(item.get("due_at") or ""))
            return (0 if due_at and due_at < now else 1, str(item.get("due_at") or "9999"))

        active_cards = [card for card in board["cards"] if card["column"] != "done"]
        today = sorted(
            [card for card in active_cards if card["column"] in ("today", "in_progress")],
            key=lambda card: (card["priority"],) + due_key(card),
        )
        waiting = sorted(
            [card for card in active_cards if card["column"] == "waiting"],
            key=lambda card: str(card["due_at"] or "9999"),
        )

        deal_rows = self.state.rows(
            """SELECT d.deal_id,d.title,d.status,d.owner_id,d.value_minor,d.currency,
            d.probability,d.expected_close_at,d.next_action,d.next_action_due_at,
            d.updated_at,d.person_id,d.organization_id,d.pipeline_id,d.stage_id,
            p.display_name AS person_name,p.preferred_language,
            o.name AS organization_name,s.name AS stage_name,s.position AS stage_position
            FROM sales_deals d
            LEFT JOIN sales_people p ON p.company_id=d.company_id AND p.person_id=d.person_id
            LEFT JOIN sales_organizations o ON o.company_id=d.company_id
              AND o.organization_id=d.organization_id
            LEFT JOIN sales_stages s ON s.company_id=d.company_id
              AND s.pipeline_id=d.pipeline_id AND s.stage_id=d.stage_id
            WHERE d.company_id=? AND d.deleted_at IS NULL
            ORDER BY CASE d.status WHEN 'open' THEN 0 ELSE 1 END,
              COALESCE(d.next_action_due_at,d.expected_close_at,'9999'),d.updated_at DESC""",
            (self.supervisor.company_id,),
        )
        activities = self.state.rows(
            """SELECT a.activity_id,a.activity_type,a.subject,a.status,a.owner_id,
            a.person_id,a.organization_id,a.deal_id,a.due_at,a.starts_at,a.ends_at,
            a.bead_id,a.location_json,a.metadata_json,a.updated_at,
            p.display_name AS person_name,o.name AS organization_name,d.title AS deal_title
            FROM sales_activities a
            LEFT JOIN sales_people p ON p.company_id=a.company_id AND p.person_id=a.person_id
            LEFT JOIN sales_organizations o ON o.company_id=a.company_id
              AND o.organization_id=a.organization_id
            LEFT JOIN sales_deals d ON d.company_id=a.company_id AND d.deal_id=a.deal_id
            WHERE a.company_id=? AND a.deleted_at IS NULL AND a.status='open'
            ORDER BY COALESCE(a.starts_at,a.due_at,'9999'),a.updated_at DESC""",
            (self.supervisor.company_id,),
        )

        activities_by_deal: Dict[str, List[Dict[str, Any]]] = {}
        route: List[Dict[str, Any]] = []
        route_types = {"appointment", "meeting", "site_visit", "visit", "showing"}
        for row in activities:
            item = dict(row)
            item["location"] = json.loads(item.pop("location_json") or "{}")
            item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
            if item.get("deal_id"):
                activities_by_deal.setdefault(str(item["deal_id"]), []).append(item)
            if str(item.get("activity_type") or "").lower() in route_types:
                route.append(item)

        # Health rides on each deal so the board can show not just where a deal
        # sits but whether its follow-up loop is armed — the road agent's actual
        # question. Suggested actions arrive with the rot, ready to accept.
        from .realestate import REAL_ESTATE_PIPELINE_ID, deal_health
        health_by_deal = {
            item["deal_id"]: item
            for item in deal_health(self.state, self.supervisor.company_id, now)
        }
        stages = [
            dict(row) for row in self.state.rows(
                """SELECT stage_id,name,position,probability,terminal_outcome
                FROM sales_stages WHERE company_id=? AND pipeline_id=? ORDER BY position""",
                (self.supervisor.company_id, REAL_ESTATE_PIPELINE_ID),
            )
        ]

        clients: List[Dict[str, Any]] = []
        for row in deal_rows:
            item = dict(row)
            item["display_name"] = item.get("person_name") or item.get("organization_name") or item["title"]
            item["activities"] = activities_by_deal.get(str(item["deal_id"]), [])[:3]
            item["next_activity"] = item["activities"][0] if item["activities"] else None
            health = health_by_deal.get(str(item["deal_id"]))
            item["health"] = {
                "state": health["state"], "reason": health["reason"],
                "idle_days": health["idle_days"],
                "suggested_action": health["suggested_action"],
                "suggested_due_days": health["suggested_due_days"],
            } if health else None
            clients.append(item)

        # Legacy client journeys stay visible while providers migrate to the
        # canonical model. They are deduplicated by their stable journey ID.
        known_journeys = {str(client["deal_id"]) for client in clients}
        for card in active_cards:
            journey = card["client"]
            if not journey["journey_id"] or journey["journey_id"] in known_journeys:
                continue
            clients.append({
                "deal_id": journey["journey_id"], "title": card["title"],
                "display_name": journey["display_name"] or card["title"],
                "status": journey["journey_status"] or "open",
                "owner_id": card["assignment"]["owner"], "value_minor": None,
                "currency": "CAD", "probability": None, "expected_close_at": None,
                "next_action": journey["next_action"] or card["title"],
                "next_action_due_at": journey["next_action_due_at"] or card["due_at"],
                "person_id": None, "organization_id": None,
                "pipeline_id": journey["pipeline_id"], "stage_id": journey["stage_id"],
                "stage_name": journey["stage_id"].replace("_", " ").title(),
                "preferred_language": "", "activities": [], "next_activity": None,
                "source_bead_id": card["id"], "updated_at": card["updated_at"],
            })

        approvals: List[Dict[str, Any]] = []
        for row in self.state.rows(
            """SELECT approval_id,role_id,action,risk_level,revision,arguments_json,
            evidence_json,reason,requested_at FROM approval_requests
            WHERE company_id=? AND status='pending' ORDER BY requested_at""",
            (self.supervisor.company_id,),
        ):
            item = dict(row)
            item["arguments"] = json.loads(item.pop("arguments_json") or "{}")
            item["evidence"] = json.loads(item.pop("evidence_json") or "[]")
            approvals.append(item)

        conflicts = self.state.rows(
            """SELECT conflict_id,provider_id,entity_type,local_id,external_id,
            local_hash,remote_hash,detected_at FROM sales_sync_conflicts
            WHERE company_id=? AND status='open' ORDER BY detected_at""",
            (self.supervisor.company_id,),
        )

        return {
            "company_id": self.supervisor.company_id,
            "generated_at": now.isoformat(),
            "latest_mail_sync": board["latest_mail_sync"],
            "today": today,
            "clients": clients,
            "stages": stages,
            "deal_states": {
                key: sum(1 for c in clients if (c.get("health") or {}).get("state") == key)
                for key in ("on_track", "stale", "overdue", "rotting")
            },
            "route": route,
            "approvals": approvals,
            "waiting": waiting,
            "search": {
                "cards": active_cards,
                "clients": clients,
            },
            "conflicts": conflicts,
            "capabilities": {
                "read_only": True,
                "client_briefs": True,
                "route_review": True,
                "online_capture": False,
                "offline_capture": False,
                "voice_capture": False,
                "approval_decisions": False,
            },
            "safety": {
                "outlook_writes": False,
                "crm_writes": False,
                "automatic_sending": False,
                "automatic_calling": False,
                "appointments_with_attendees": False,
                "price_or_commitment_changes": False,
            },
        }

    @staticmethod
    def _document_metadata(value: str) -> Dict[str, Any]:
        """Return only display-safe document metadata.

        Provider payloads can contain signed URLs, local paths, credentials, or
        unreviewed extracted facts. The dashboard receives a deliberately small
        allow-list and never receives storage references or raw payloads.
        """
        try:
            source = json.loads(value or "{}")
        except (TypeError, ValueError):
            source = {}
        if not isinstance(source, dict):
            return {}
        allowed = {
            "file_name", "content_type", "size_bytes", "page_count", "language",
            "document_date", "invoice_number", "unit", "building", "description",
            "approval_state", "evidence_state", "revision_label", "source", "case_key",
        }
        safe: Dict[str, Any] = {}
        for key in allowed:
            value = source.get(key)
            if isinstance(value, bool) or isinstance(value, (int, float)):
                safe[key] = value
            elif isinstance(value, str):
                safe[key] = redact(value[:500])
        return safe

    @staticmethod
    def _preview_kind(title: str, metadata: Dict[str, Any]) -> str:
        content_type = str(metadata.get("content_type") or "").lower()
        name = str(metadata.get("file_name") or title).lower()
        if content_type.startswith("image/") or name.endswith((".jpg", ".jpeg", ".png", ".heic", ".webp")):
            return "image"
        if content_type == "application/pdf" or name.endswith(".pdf"):
            return "pdf"
        if "spreadsheet" in content_type or name.endswith((".xls", ".xlsx", ".csv")):
            return "spreadsheet"
        if "wordprocessing" in content_type or name.endswith((".doc", ".docx")):
            return "document"
        return "file"

    def documents(self) -> Dict[str, Any]:
        """Build the tenant-scoped, read-only document and evidence workspace."""
        company_id = self.supervisor.company_id
        documents: List[Dict[str, Any]] = []
        task_by_case = {
            str(row["dedupe_key"]): str(row["bead_id"])
            for row in self.state.rows(
                "SELECT dedupe_key,bead_id FROM task_links WHERE dedupe_key!='' ORDER BY updated_at DESC"
            )
        }
        for row in self.state.rows(
            """SELECT doc.document_id,doc.document_type,doc.title,doc.status,doc.version,
            doc.storage_provider,doc.opened_at,doc.signed_at,doc.expires_at,
            doc.metadata_json,doc.provenance_json,doc.created_at,doc.updated_at,
            doc.person_id,doc.organization_id,doc.deal_id,doc.project_id,
            p.display_name AS person_name,o.name AS organization_name,
            d.title AS deal_title,d.source_case_key,pr.title AS project_title
            FROM sales_documents doc
            LEFT JOIN sales_people p ON p.company_id=doc.company_id AND p.person_id=doc.person_id
            LEFT JOIN sales_organizations o ON o.company_id=doc.company_id
              AND o.organization_id=doc.organization_id
            LEFT JOIN sales_deals d ON d.company_id=doc.company_id AND d.deal_id=doc.deal_id
            LEFT JOIN sales_projects pr ON pr.company_id=doc.company_id AND pr.project_id=doc.project_id
            WHERE doc.company_id=? ORDER BY doc.updated_at DESC""",
            (company_id,),
        ):
            item = dict(row)
            metadata = self._document_metadata(item.pop("metadata_json"))
            provenance = self._document_metadata(item.pop("provenance_json"))
            case_key = str(item.pop("source_case_key") or provenance.get("case_key") or "")
            title = redact(str(item["title"] or metadata.get("file_name") or "Untitled document"))
            documents.append({
                "id": str(item["document_id"]),
                "title": title,
                "type": str(item["document_type"] or "file"),
                "status": str(item["status"] or "review"),
                "version": int(item["version"] or 1),
                "updated_at": str(item["updated_at"] or ""),
                "created_at": str(item["created_at"] or ""),
                "expires_at": str(item["expires_at"] or ""),
                "opened_at": str(item["opened_at"] or ""),
                "signed_at": str(item["signed_at"] or ""),
                "preview_kind": self._preview_kind(title, metadata),
                "metadata": metadata,
                "provenance": {
                    "source": str(provenance.get("source") or item["storage_provider"] or "MailOps"),
                    "evidence_state": str(provenance.get("evidence_state") or metadata.get("evidence_state") or "recorded"),
                },
                "links": {
                    "person_id": str(item["person_id"] or ""),
                    "person_name": redact(str(item["person_name"] or "")),
                    "organization_id": str(item["organization_id"] or ""),
                    "organization_name": redact(str(item["organization_name"] or "")),
                    "deal_id": str(item["deal_id"] or ""),
                    "deal_title": redact(str(item["deal_title"] or "")),
                    "project_id": str(item["project_id"] or ""),
                    "project_title": redact(str(item["project_title"] or "")),
                    "case_key": case_key,
                    "bead_id": task_by_case.get(case_key, ""),
                },
                "source": {"kind": "crm_document", "label": str(item["storage_provider"] or "MailOps"), "open_url": ""},
                "approval_required": str(item["document_type"]).lower() in {"quote", "proposal", "contract", "signature", "invoice"},
            })

        for row in self.document_repository.list_attachments():
            direction = "Sent" if str(row["source_folder"]).lower() in {"sent", "sentitems", "sent items"} else "Received"
            title = redact(str(row["file_name"] or row["subject"] or "Email attachment"))
            reported_type = str(row["reported_content_type"] or "")
            verified_type = str(row["verified_content_type"] or "")
            preview_kind = self._preview_kind(title, {"content_type": verified_type or reported_type, "file_name": title})
            supported_hint = preview_kind in {"pdf", "image"} and int(row["size_bytes"] or 0) <= 15 * 1024 * 1024
            reconciliation = str(row["reconciliation_status"] or "observed")
            extraction = self.document_repository.extraction(str(row["document_id"]))
            facts = extraction.get("facts") or []
            proposed_facts = sum(1 for fact in facts if fact.get("review_status") == "proposed")
            status = "review" if proposed_facts or reconciliation in {"observed", "failed"} else "recorded"
            if reconciliation == "unsupported":
                status = "unavailable"
            documents.append({
                "id": str(row["document_id"]),
                "title": title,
                "type": "email_attachment",
                "status": status,
                "version": int(extraction.get("extraction_revision") or 1),
                "updated_at": str(row["last_seen_at"] or row["received_at"] or ""),
                "created_at": str(row["first_seen_at"] or row["received_at"] or ""),
                "expires_at": "", "opened_at": "", "signed_at": "",
                "preview_kind": preview_kind,
                "metadata": {
                    "file_name": title,
                    "content_type": verified_type or reported_type,
                    "size_bytes": int(row["size_bytes"] or 0),
                    "description": "{} attachment from {}".format(direction, redact(str(row["subject"] or "email"))),
                    "page_count": int(extraction.get("page_count") or 0),
                },
                "provenance": {
                    "source": "Outlook",
                    "evidence_state": "{} · {}".format(reconciliation, "bytes verified" if verified_type else "metadata observed"),
                    "document_revision": str(row["document_revision"] or ""),
                },
                "links": {
                    "person_id": "", "person_name": redact(str(row["sender"] or "")),
                    "organization_id": "", "organization_name": "", "deal_id": "",
                    "deal_title": "", "project_id": "", "project_title": "",
                    "case_key": str(row["dedupe_key"] or row["task_key"] or ""),
                    "bead_id": str(row["bead_id"] or ""),
                },
                "source": {
                    "kind": "outlook_attachment",
                    "label": "{} · {}".format(direction, row["topic"] or "Email"),
                    "open_url": str(row["web_link"] or ""),
                },
                "preview": {
                    "available": bool(supported_hint and self.document_preview),
                    "state": "verified" if verified_type else "available" if supported_hint else "unsupported",
                    "ticket_required": True,
                },
                "extraction": extraction,
                "approval_required": any(fact.get("sensitivity") in {"financial", "legal", "commitment"} for fact in facts),
            })

        for row in self.state.rows(
            """SELECT m.id,m.subject,m.sender,m.received_at,m.source_folder,m.topic,
            m.web_link,m.task_key,tl.bead_id,tl.dedupe_key
            FROM messages m LEFT JOIN task_links tl ON tl.source_message_id=m.id
            WHERE m.has_attachments=1 AND NOT EXISTS(
              SELECT 1 FROM outlook_attachments a
              WHERE a.company_id=? AND a.message_id=m.id AND a.reconciliation_status!='missing'
            ) ORDER BY m.received_at DESC""",
            (company_id,),
        ):
            direction = "Sent" if str(row["source_folder"]).lower() in {"sent", "sentitems", "sent items"} else "Received"
            title = redact(str(row["subject"] or "Email attachments"))
            documents.append({
                "id": "outlook:{}".format(row["id"]),
                "title": title,
                "type": "email_attachment",
                "status": "recorded",
                "version": 1,
                "updated_at": str(row["received_at"] or ""),
                "created_at": str(row["received_at"] or ""),
                "expires_at": "", "opened_at": "", "signed_at": "",
                "preview_kind": "attachment_bundle",
                "metadata": {"description": "{} email with one or more attachments".format(direction), "language": ""},
                "provenance": {"source": "Outlook", "evidence_state": "source email retained"},
                "links": {
                    "person_id": "", "person_name": redact(str(row["sender"] or "")),
                    "organization_id": "", "organization_name": "", "deal_id": "",
                    "deal_title": "", "project_id": "", "project_title": "",
                    "case_key": str(row["dedupe_key"] or row["task_key"] or ""),
                    "bead_id": str(row["bead_id"] or ""),
                },
                "source": {"kind": "outlook_email", "label": "{} · {}".format(direction, row["topic"] or "Email"), "open_url": str(row["web_link"] or "")},
                "approval_required": False,
            })

        documents.sort(key=lambda item: str(item["updated_at"] or ""), reverse=True)
        counts: Dict[str, int] = {"all": len(documents), "review": 0, "approved": 0, "expiring": 0}
        now = datetime.now(timezone.utc)
        for item in documents:
            status = str(item["status"])
            if status in {"draft", "review", "declined", "unavailable"} or item["approval_required"] and status not in {"signed", "archived"}:
                counts["review"] += 1
            if status in {"shared", "opened", "signed", "archived", "recorded"}:
                counts["approved"] += 1
            expires = parse_time(str(item["expires_at"] or ""))
            if expires and now <= expires <= now + timedelta(days=45):
                counts["expiring"] += 1
        return {
            "company_id": company_id,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "documents": documents,
            "counts": counts,
            "capabilities": {
                "read_only": True,
                "search": True,
                "preview_metadata": True,
                "secure_preview": bool(self.document_preview),
                "local_extraction": bool(self.document_extraction),
                "extractors": self.document_extraction.status() if self.document_extraction else {
                    "pdf_text": False,
                    "image_ocr": False,
                    "frankenocr": {
                        "installed": False,
                        "available": False,
                        "mode": "offline_optional_fallback",
                        "model_downloaded_by_mailops": False,
                        "cloud_upload": False,
                        "reason": "Document extraction is not configured",
                    },
                },
                "fact_review": True,
                "upload": False,
                "download": False,
                "signature": False,
                "share": False,
            },
            "safety": {
                "storage_references_exposed": False,
                "signed_urls_exposed": False,
                "outlook_writes": False,
                "crm_writes": False,
                "protected_actions_require_exact_approval": True,
            },
        }

    def create_preview_ticket(self, document_id: str, client_address: str) -> Dict[str, Any]:
        if not self.document_preview:
            raise ValueError("Secure Outlook preview is not configured for this dashboard process")
        item = self.document_repository.attachment(document_id)
        if item["attachment_kind"] != "file":
            raise ValueError("This attachment type cannot be safely previewed")
        if int(item["size_bytes"] or 0) > 15 * 1024 * 1024:
            raise ValueError("Attachment exceeds the 15 MB preview limit")
        token = secrets.token_urlsafe(32)
        expires_at = time.monotonic() + 90
        with self._preview_ticket_lock:
            now = time.monotonic()
            self._preview_tickets = {
                key: value for key, value in self._preview_tickets.items()
                if float(value["expires_at"]) > now
            }
            self._preview_tickets[token] = {
                "document_id": document_id,
                "company_id": self.supervisor.company_id,
                "client_address": client_address,
                "expires_at": expires_at,
                "uses": 0,
            }
        return {
            "url": "/api/documents/{}/preview?ticket={}".format(
                urllib.parse.quote(document_id, safe=""), urllib.parse.quote(token, safe=""),
            ),
            "expires_in_seconds": 90,
            "content_type": str(item["verified_content_type"] or item["reported_content_type"] or ""),
        }

    def consume_preview(self, document_id: str, ticket: str, client_address: str) -> Any:
        if not self.document_preview:
            raise PermissionError("Secure Outlook preview is not configured")
        with self._preview_ticket_lock:
            value = self._preview_tickets.get(ticket)
            if not value or float(value["expires_at"]) <= time.monotonic():
                self._preview_tickets.pop(ticket, None)
                raise PermissionError("Preview access expired; request a fresh preview")
            if not secrets.compare_digest(str(value["document_id"]), document_id):
                raise PermissionError("Preview ticket is bound to a different document")
            if value["company_id"] != self.supervisor.company_id or value["client_address"] != client_address:
                raise PermissionError("Preview ticket does not belong to this session")
            if int(value["uses"]) >= 8:
                self._preview_tickets.pop(ticket, None)
                raise PermissionError("Preview access expired; request a fresh preview")
            value["uses"] = int(value["uses"]) + 1
        return self.document_preview.load(document_id)

    def document_thumbnail(self, document_id: str) -> bytes:
        if not self.document_thumbnails:
            raise ValueError("Thumbnails are not configured for this dashboard process")
        return self.document_thumbnails.thumbnail(document_id)

    def clients(self) -> Dict[str, Any]:
        """The client roster, for the deal composer's picker."""
        rows = self.state.rows(
            """SELECT p.person_id, p.display_name, c.value AS email
               FROM sales_people p
               LEFT JOIN sales_person_channels c
                 ON c.company_id=p.company_id AND c.person_id=p.person_id
                AND c.channel_type='email' AND c.is_primary=1
               WHERE p.company_id=? AND p.deleted_at IS NULL
               ORDER BY p.display_name""",
            (self.supervisor.company_id,),
        )
        return {"clients": [dict(row) for row in rows]}

    def create_deal_from_board(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Open a deal from the operator's own board, creating the client if new.

        A direct operator write, like move/assign/next-action: the mutation token
        and Host guard authenticate the human, and the approval loop stays what it
        is — the gate for agent-initiated writes, not for the operator's own hand.
        Everything lands through SalesRecordService, so it is audited identically.
        """
        from .realestate import (
            REAL_ESTATE_PIPELINE_ID, display_name_for, find_person_by_email,
            set_next_action,
        )
        from .sales import SalesDealInput, SalesPersonInput, SalesRecordService

        company_id = self.supervisor.company_id
        title = str(body.get("title") or "").strip()
        if not title:
            raise ValueError("A deal title is required")
        stage_id = str(body.get("stage_id") or "").strip()
        stages = {
            str(row["stage_id"]) for row in self.state.rows(
                """SELECT stage_id FROM sales_stages
                   WHERE company_id=? AND pipeline_id=? AND terminal_outcome='none'""",
                (company_id, REAL_ESTATE_PIPELINE_ID),
            )
        }
        if stage_id not in stages:
            raise ValueError("Stage must be one of the pipeline's working stages")
        records = SalesRecordService(self.state, company_id)

        person_id = str(body.get("person_id") or "").strip()
        email = str(body.get("client_email") or "").strip().lower()
        created_client = False
        if not person_id and email:
            person_id = find_person_by_email(self.state, company_id, email)
            if not person_id:
                if "@" not in email:
                    raise ValueError("Client email is not a valid address")
                person = records.create_person(SalesPersonInput(
                    display_name=display_name_for(email, str(body.get("client_name") or "")),
                    provenance={"source": "operator", "surface": "deal-board"},
                ))
                person_id = str(person["person_id"])
                records.add_person_channel(
                    person_id, "email", email, primary=True,
                    provenance={"source": "operator", "surface": "deal-board"},
                )
                created_client = True
        if not person_id:
            raise ValueError("Pick an existing client or provide an email for a new one")

        value_dollars = body.get("value")
        value_minor = None
        if value_dollars not in (None, ""):
            try:
                value_minor = int(round(float(value_dollars) * 100))
            except (TypeError, ValueError):
                raise ValueError("Deal value must be a number of dollars")
            if value_minor < 0:
                raise ValueError("Deal value cannot be negative")

        deal = records.create_deal(SalesDealInput(
            title=title, pipeline_id=REAL_ESTATE_PIPELINE_ID, stage_id=stage_id,
            person_id=person_id, value_minor=value_minor,
            provenance={"source": "operator", "surface": "deal-board"},
        ))
        next_action = str(body.get("next_action") or "").strip()
        if next_action:
            set_next_action(
                self.state, company_id, str(deal["deal_id"]), next_action,
                str(body.get("next_action_due_at") or ""), "Operator",
            )
        return {
            "deal_id": str(deal["deal_id"]), "person_id": person_id,
            "created_client": created_client, "stage_id": stage_id,
        }

    def deal_detail(self, deal_id: str) -> Dict[str, Any]:
        """One deal, its client, and everything hanging off both — the drawer."""
        from .realestate import client_file, deal_health
        rows = self.state.rows(
            """SELECT d.deal_id, d.title, d.stage_id, d.status, d.value_minor, d.currency,
                      d.probability, d.next_action, d.next_action_due_at, d.loss_reason,
                      d.person_id, d.created_at, d.updated_at,
                      p.display_name AS person_name
               FROM sales_deals d
               LEFT JOIN sales_people p ON p.company_id=d.company_id AND p.person_id=d.person_id
               WHERE d.company_id=? AND d.deal_id=? AND d.deleted_at IS NULL""",
            (self.supervisor.company_id, deal_id),
        )
        if not rows:
            raise ValueError("Unknown deal")
        deal = dict(rows[0])
        health = next((item for item in deal_health(self.state, self.supervisor.company_id)
                       if item["deal_id"] == deal_id), None)
        deal["health"] = health
        person_id = str(deal.get("person_id") or "")
        client = None
        if person_id:
            try:
                client = client_file(self.state, self.supervisor.company_id, person_id)
            except ValueError:
                client = None
        stages = [dict(row) for row in self.state.rows(
            """SELECT stage_id, name, terminal_outcome FROM sales_stages
               WHERE company_id=? AND pipeline_id=(
                   SELECT pipeline_id FROM sales_deals WHERE company_id=? AND deal_id=?)
               ORDER BY position""",
            (self.supervisor.company_id, self.supervisor.company_id, deal_id),
        )]
        return {"deal": deal, "client": client, "stages": stages}

    def update_client_info(self, person_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        from .realestate import update_client
        return update_client(
            self.state, self.supervisor.company_id, person_id,
            str(body.get("by") or "Operator"),
            display_name=body.get("display_name"),
            email=body.get("email"),
            phone=body.get("phone"),
            preferred_areas=body.get("preferred_areas"),
            language=body.get("language"),
        )

    def move_deal(self, deal_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        from .realestate import move_deal_stage
        return move_deal_stage(
            self.state, self.supervisor.company_id, deal_id,
            str(body.get("stage_id") or ""), str(body.get("by") or "Operator"),
            loss_reason=str(body.get("loss_reason") or ""),
        )

    def set_deal_next_action(self, deal_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        from .realestate import set_next_action
        return set_next_action(
            self.state, self.supervisor.company_id, deal_id,
            str(body.get("action") or ""), str(body.get("due_at") or ""),
            str(body.get("by") or "Operator"),
        )

    def extract_document(self, document_id: str) -> Dict[str, Any]:
        if not self.document_extraction:
            raise ValueError("Local document extraction is not configured for this dashboard process")
        return self.document_extraction.extract(document_id)

    def review_document_fact(self, document_id: str, fact_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        return self.document_repository.review_fact(
            document_id=document_id,
            fact_id=fact_id,
            decision=str(body.get("decision") or ""),
            selected_value=str(body.get("selected_value") or ""),
            expected_document_revision=str(body.get("document_revision") or ""),
            expected_extraction_revision=int(body.get("extraction_revision") or 0),
            reviewer=str(body.get("reviewer") or "Operator"),
            selected_is_null=bool(body.get("selected_is_null")),
        )

    def detail(self, issue_id: str) -> Dict[str, Any]:
        card = next((item for item in self.board()["cards"] if item["id"] == issue_id or any(
            related["id"] == issue_id for related in item["related_beads"]
        )), None)
        if not card:
            raise ValueError("Unknown email task: {}".format(issue_id))
        case_key = card["case"]["key"]
        bead_ids = [card["id"]] + [item["id"] for item in card["related_beads"]]
        timeline: List[Dict[str, Any]] = self.state.rows(
            "SELECT occurred_at,event_type,title,detail,actor,source_type,source_id,metadata_json FROM case_activity WHERE case_key=?",
            (case_key,),
        )
        recorded_message_ids = {item["source_id"] for item in timeline if item["source_type"] == "outlook_message"}
        recorded_classification_ids = {item["source_id"] for item in timeline if item["source_type"] == "classification"}
        for row in self.state.rows(
            """SELECT cm.occurred_at,cm.direction,m.id,m.subject,m.sender,m.topic
            FROM case_messages cm JOIN messages m ON m.id=cm.message_id
            WHERE cm.case_key=? ORDER BY cm.occurred_at""", (case_key,),
        ):
            if row["id"] in recorded_message_ids:
                pass
            else:
                timeline.append({"occurred_at": row["occurred_at"], "event_type": "email." + ("sent" if row["direction"] == "outbound" else "received"), "title": "Sent reply" if row["direction"] == "outbound" else "Email received", "detail": row["subject"], "actor": "Arnaud Bellemare" if row["direction"] == "outbound" else row["sender"], "source_type": "outlook_message", "source_id": row["id"], "metadata_json": json.dumps({"topic": row["topic"]})})
            if row["id"] not in recorded_classification_ids:
                timeline.append({"occurred_at": row["occurred_at"], "event_type": "automation.classified", "title": "MailOps classification", "detail": row["topic"], "actor": "MailOps", "source_type": "classification", "source_id": row["id"], "metadata_json": "{}"})
        for row in self.state.rows("SELECT * FROM recommendations WHERE case_key=?", (case_key,)):
            timeline.append({"occurred_at": row["created_at"], "event_type": "automation.recommended", "title": "Reply evidence assembled", "detail": "Playbook {} · {:.0f}% confidence".format(row["playbook_id"], row["confidence"] * 100), "actor": "MailOps", "source_type": "recommendation", "source_id": str(row["id"]), "metadata_json": row["evidence_json"]})
        for row in self.state.rows("SELECT * FROM feedback WHERE case_key=?", (case_key,)):
            timeline.append({"occurred_at": row["created_at"], "event_type": "operator.feedback", "title": "{} {}".format(row["feedback_type"].title(), "approved" if row["approved"] else "corrected"), "detail": row["notes"] or "Deliberate operator feedback recorded", "actor": "Operator", "source_type": "feedback", "source_id": str(row["id"]), "metadata_json": row["corrected_json"]})
        for bead_id in bead_ids:
            for row in self.state.rows("SELECT * FROM audit_events WHERE entity_id=? AND action!='message.upsert'", (bead_id,)):
                timeline.append({"occurred_at": row["created_at"], "event_type": row["action"], "title": "Beads activity", "detail": row["action"].replace(".", " ").title(), "actor": row["actor"], "source_type": "audit", "source_id": str(row["id"]), "metadata_json": row["after_json"]})
        if card["client"]["journey_id"]:
            for row in self.state.rows(
                "SELECT * FROM client_journey_activity WHERE journey_id=?",
                (card["client"]["journey_id"],),
            ):
                timeline.append({
                    "occurred_at": row["occurred_at"], "event_type": row["event_type"],
                    "title": row["title"], "detail": row["detail"], "actor": row["actor"],
                    "source_type": "client_journey", "source_id": str(row["id"]),
                    "metadata_json": row["metadata_json"],
                })
        timeline.sort(key=lambda item: str(item["occurred_at"]), reverse=True)
        return {
            "card": card, "timeline": timeline,
            "squads": self.state.rows("SELECT * FROM squads ORDER BY name"),
            "autopilot_alerts": self.state.rows("SELECT * FROM autopilot_alerts WHERE case_key=? ORDER BY created_at DESC", (case_key,)),
        }

    def assign(self, issue_id: str, changes: Dict[str, Any]) -> Dict[str, Any]:
        detail = self.detail(issue_id)
        case_key = detail["card"]["case"]["key"]
        squad_id = str(changes.get("squad_id") or "operations")
        if not self.state.rows("SELECT squad_id FROM squads WHERE squad_id=?", (squad_id,)):
            raise ValueError("Unknown squad")
        watchers = changes.get("watchers") or []
        if not isinstance(watchers, list):
            raise ValueError("Watchers must be a list")
        self.state.update_case_assignment(
            case_key, str(changes.get("owner") or "Arnaud Bellemare"), squad_id,
            bool(changes.get("approved")), [str(item) for item in watchers],
        )
        return {"case_key": case_key, "approved": bool(changes.get("approved"))}

    def alert_status(self, alert_id: int, status: str) -> Dict[str, Any]:
        if status not in ALERT_STATUSES:
            raise ValueError("Unknown alert status")
        self.state.resolve_autopilot_alert(alert_id, status)
        return {"id": alert_id, "status": status}

    def move(self, issue_id: str, column: str) -> Dict[str, Any]:
        if column not in COLUMNS:
            raise ValueError("Unknown board column")
        issues = self.beads.issues()
        issue = next((item for item in issues if str(item["id"]) == issue_id), None)
        if not issue:
            raise ValueError("Unknown email task: {}".format(issue_id))
        board_card = next(
            (card for card in self.board()["cards"] if card["id"] == issue_id or any(value["id"] == issue_id for value in card["related_beads"])),
            None,
        )
        related_ids = [issue_id]
        if board_card:
            related_ids = [board_card["id"]] + [value["id"] for value in board_card["related_beads"]]
        issue_map = {str(item["id"]): item for item in issues}
        linked_ids = {row["bead_id"] for row in self.state.rows("SELECT bead_id FROM task_links")}
        for related_id in related_ids:
            related_issue = issue_map.get(related_id)
            if not related_issue:
                continue
            self.beads.move(related_id, column, str(related_issue.get("status") or "open"))
            self.state.set_task_board_column(related_id, column)
            if related_id in linked_ids:
                mapped = {"triage": "open", "today": "open", "in_progress": "in_progress", "waiting": "waiting", "done": "closed"}[column]
                self.state.update_task_status(related_id, mapped)
        if board_card and board_card["case"]["key"]:
            self.state.record_case_activity(
                board_card["case"]["key"], "beads.moved", "Task moved",
                "{} → {}".format(board_card["column"], column), "Operator", "bead",
                "{}:{}".format(issue_id, datetime.now(timezone.utc).isoformat()),
                metadata={"related_beads": related_ids},
            )
        return {"id": issue_id, "column": column, "synchronized_beads": related_ids}

    def update(self, issue_id: str, changes: Dict[str, Any]) -> Dict[str, Any]:
        card = next((item for item in self.board()["cards"] if item["id"] == issue_id), None)
        self.beads.update(issue_id, changes)
        self.state.record_audit("task.board.edit", "task", issue_id, {}, changes)
        if card and card["case"]["key"]:
            self.state.record_case_activity(
                card["case"]["key"], "beads.edited", "Task edited",
                "Updated {}".format(", ".join(sorted(changes))), "Operator", "bead_edit",
                "{}:{}".format(issue_id, datetime.now(timezone.utc).isoformat()),
                metadata=changes,
            )
        return {"id": issue_id, "updated": sorted(changes)}


class KanbanHandler(BaseHTTPRequestHandler):
    service: KanbanService
    mutation_token: str
    allowed_hosts: frozenset = frozenset()

    def log_message(self, format_value: str, *args: Any) -> None:
        message = format_value % args
        message = re.sub(r"([?&]ticket=)[^&\s]+", r"\1[REDACTED]", message)
        print("kanban {} - {}".format(self.address_string(), message))

    def _json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _static(self, name: str) -> None:
        path = STATIC_ROOT / name
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self._send_asset(path)

    def _vendor(self, relative: str) -> None:
        """Serve a vendored third-party asset from web/vendor.

        The rest of the static surface is an exact-name whitelist, but a library
        fetches its own worker and font files by relative path, so this one arm
        takes a caller-supplied suffix. It is resolved and then required to sit
        under the vendor root, which rejects traversal after symlinks are
        followed rather than trusting the string.
        """
        root = (STATIC_ROOT / "vendor").resolve()
        try:
            path = (root / relative).resolve()
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if root not in path.parents or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self._send_asset(path, cacheable=True)

    def _send_asset(self, path: Path, cacheable: bool = False) -> None:
        body = path.read_bytes()
        if path.suffix == ".webmanifest":
            content_type = "application/manifest+json"
        elif path.suffix == ".mjs":
            # Python 3.9's mimetypes does not know .mjs, and a module served as
            # anything but a JavaScript type is refused by the browser.
            content_type = "text/javascript"
        else:
            content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type + ("; charset=utf-8" if content_type.startswith("text/") else ""))
        self.send_header("Content-Length", str(len(body)))
        # Vendored files are immutable for a given deploy and total a couple of
        # megabytes; re-reading them on every navigation is pure waste.
        self.send_header("Cache-Control", "private, max-age=86400" if cacheable else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", SHELL_CSP)
        self.end_headers()
        self.wfile.write(body)

    def _preview(self, document_id: str, ticket: str) -> None:
        payload = self.service.consume_preview(document_id, ticket, self.client_address[0])
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", payload.content_type)
        self.send_header("Content-Length", str(len(payload.content)))
        self.send_header("Content-Disposition", "inline; filename*=UTF-8''{}".format(
            urllib.parse.quote(payload.file_name, safe=""),
        ))
        self.send_header("Cache-Control", "no-store, private, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _preview_csp(payload.content_type))
        self.end_headers()
        self.wfile.write(payload.content)

    def _thumbnail(self, document_id: str) -> None:
        body = self.service.document_thumbnail(document_id)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        # The revision is in the query string, so a replaced attachment changes
        # the URL and this cannot go stale. The service worker skips /api/ paths,
        # so nothing outlives the browser session's own cache.
        self.send_header("Cache-Control", "private, max-age=600")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _origin_allowed(self) -> bool:
        """Reject DNS-rebinding and cross-site calls against the local dashboard.

        The mutation token alone is not a defence: it is vended by an unauthenticated
        GET, so a page that has rebound a hostname to this loopback socket can read it
        and then mutate. Pinning the Host header to the address we actually bound, and
        refusing cross-site fetches, closes that path.
        """
        if str(self.headers.get("Sec-Fetch-Site", "")).lower() in ("cross-site", "same-site"):
            return False
        host = str(self.headers.get("Host", "")).strip().lower()
        if not host:
            return False
        return host in self.allowed_hosts

    def _guard(self) -> bool:
        if self._origin_allowed():
            return True
        self._json({"error": "Untrusted request origin"}, HTTPStatus.FORBIDDEN)
        return False

    def do_GET(self) -> None:
        if not self._guard():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        parts = [urllib.parse.unquote(value) for value in path.split("/") if value]
        try:
            if len(parts) == 4 and parts[:2] == ["api", "documents"] and parts[3] == "preview":
                ticket = urllib.parse.parse_qs(parsed.query).get("ticket", [""])[0]
                self._preview(parts[2], ticket)
            elif len(parts) == 4 and parts[:2] == ["api", "documents"] and parts[3] == "thumbnail":
                self._thumbnail(parts[2])
            elif len(parts) >= 2 and parts[0] == "vendor":
                self._vendor("/".join(parts[1:]))
            elif path == "/api/health":
                company = self.service.supervisor.overview()["company"]
                self._json({"ok": True, "service": "Company MailOps Kanban", "company": company["display_name"]})
            elif path == "/api/session":
                self._json({"mutation_token": self.mutation_token})
            elif path == "/api/board":
                self._json(self.service.board())
            elif path == "/api/field-sales":
                self._json(self.service.field_sales())
            elif path == "/api/documents":
                self._json(self.service.documents())
            elif len(parts) == 3 and parts[:2] == ["api", "deals"]:
                self._json(self.service.deal_detail(parts[2]))
            elif path == "/api/clients":
                self._json(self.service.clients())
            elif path == "/api/agents":
                self._json(self.service.supervisor.overview())
            elif path == "/api/playbooks":
                self._json(self.service.playbooks.report())
            elif len([value for value in path.split("/") if value]) == 3 and path.startswith("/api/tasks/"):
                self._json(self.service.detail(urllib.parse.unquote(path.rsplit("/", 1)[-1])))
            elif path in ("/", "/index.html"):
                self._static("kanban.html")
            elif path == "/app.js":
                self._static("app.js")
            elif path == "/styles.css":
                self._static("styles.css")
            elif path == "/manifest.webmanifest":
                self._static("manifest.webmanifest")
            elif path == "/service-worker.js":
                self._static("service-worker.js")
            elif path == "/app-icon.svg":
                self._static("app-icon.svg")
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
        except PermissionError as exc:
            self._json({"error": redact(str(exc))}, HTTPStatus.FORBIDDEN)
        except ValueError as exc:
            self._json({"error": redact(str(exc))}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._json({"error": redact(str(exc))}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _body(self) -> Dict[str, Any]:
        if not secrets.compare_digest(
            str(self.headers.get("X-MailOps-Token") or ""), str(self.mutation_token)
        ):
            raise PermissionError("Invalid mutation token")
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 65536:
            raise ValueError("Invalid request size")
        value = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object")
        return value

    def do_POST(self) -> None:
        if not self._guard():
            return
        path = urllib.parse.urlparse(self.path).path
        parts = [urllib.parse.unquote(value) for value in path.split("/") if value]
        try:
            body = self._body()
            if len(parts) == 4 and parts[:2] == ["api", "clients"] and parts[3] == "update":
                self._json(self.service.update_client_info(parts[2], body))
            elif len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "move":
                self._json(self.service.move(parts[2], str(body.get("column") or "")))
            elif len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "update":
                self._json(self.service.update(parts[2], body))
            elif len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "assign":
                self._json(self.service.assign(parts[2], body))
            elif len(parts) == 3 and parts[:2] == ["api", "deals"] and parts[2] == "create":
                self._json(self.service.create_deal_from_board(body))
            elif len(parts) == 4 and parts[:2] == ["api", "deals"] and parts[3] == "move":
                self._json(self.service.move_deal(parts[2], body))
            elif len(parts) == 4 and parts[:2] == ["api", "deals"] and parts[3] == "next-action":
                self._json(self.service.set_deal_next_action(parts[2], body))
            elif len(parts) == 4 and parts[:2] == ["api", "alerts"] and parts[3] == "status":
                self._json(self.service.alert_status(int(parts[2]), str(body.get("status") or "")))
            elif len(parts) == 4 and parts[:2] == ["api", "documents"] and parts[3] == "preview-ticket":
                self._json(self.service.create_preview_ticket(parts[2], self.client_address[0]))
            elif len(parts) == 4 and parts[:2] == ["api", "documents"] and parts[3] == "extract":
                self._json(self.service.extract_document(parts[2]))
            elif len(parts) == 6 and parts[:2] == ["api", "documents"] and parts[3] == "facts" and parts[5] == "review":
                self._json(self.service.review_document_fact(parts[2], parts[4], body))
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
        except PermissionError as exc:
            self._json({"error": str(exc)}, HTTPStatus.FORBIDDEN)
        except (ValueError, RuntimeError, json.JSONDecodeError) as exc:
            self._json({"error": redact(str(exc))}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self._json({"error": redact(str(exc))}, HTTPStatus.INTERNAL_SERVER_ERROR)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Company MailOps Kanban")
    result.add_argument("--db", default="var/mailops.db")
    result.add_argument("--workspace", default=".")
    result.add_argument("--host", default="127.0.0.1")
    result.add_argument("--port", type=int, default=8765)
    result.add_argument("--company", default="gestion-velora")
    result.add_argument("--mailbox", default=os.environ.get("MS_GRAPH_MAILBOX", "info@gestionvelora.com"))
    return result


def _preview_csp(content_type: str) -> str:
    """Policy for raw preview bytes.

    Nothing renders these in a browsing context any more — the PDF engine reads
    them with fetch and draws to its own canvas — so no sandbox grant is needed
    and none is given. `sandbox` with no tokens is the most restrictive form.
    """
    return "default-src 'none'; frame-ancestors 'self'; sandbox"


def allowed_hosts(host: str, port: int) -> frozenset:
    """Host header values accepted for the address the dashboard is bound to.

    A bare hostname (no port) is accepted only on the default port, mirroring how a
    browser omits :80/:443. Binding to a wildcard address cannot be pinned to one
    name, so the loopback names are allowed and any other name is refused.
    """
    loopback = {"127.0.0.1", "localhost", "::1", "[::1]"}
    names = {host.lower()}
    if host.lower() in loopback or host in ("0.0.0.0", "::", ""):
        # The operator may reach a loopback socket by any of its names, so accepting
        # one of them must accept all of them.
        names = set(loopback)
    values = set()
    for name in names:
        values.add("{}:{}".format(name, port))
        if port in (80, 443):
            values.add(name)
    return frozenset(values)


def _build_service_with_retry(args: argparse.Namespace, outlook: Optional[OutlookClient],
                              attempts: int = 12, delay: float = 1.0) -> KanbanService:
    """Construct the service, riding over transient startup write contention.

    Several processes (the dashboard, scheduled jobs, and per-session MCP servers)
    share one SQLite database, and startup runs an idempotent seed. A momentary
    "database is locked" there must not kill the process: crashing rotates the
    in-memory mutation token and refuses in-flight requests, which surfaces to the
    operator as a preview that "could not be opened". Retry instead of dying.
    """
    last: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            return KanbanService(args.db, args.workspace, args.company, outlook=outlook)
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower():
                raise
            last = exc
            print(
                "kanban startup: database busy, retrying ({}/{})".format(attempt + 1, attempts),
                flush=True,
            )
            time.sleep(min(delay * (attempt + 1), 8.0))
    raise RuntimeError("kanban could not open the database after {} attempts: {}".format(attempts, last))


def main() -> int:
    args = parser().parse_args()
    graph_configured = bool(
        os.environ.get("MS_GRAPH_TOKEN")
        or (os.environ.get("MS_GRAPH_TENANT_ID") and os.environ.get("MS_GRAPH_CLIENT_ID"))
    )
    outlook = GraphOutlookClient(mailbox=args.mailbox) if graph_configured else None
    service = _build_service_with_retry(args, outlook)
    handler = type("ConfiguredKanbanHandler", (KanbanHandler,), {
        "service": service,
        "mutation_token": secrets.token_urlsafe(32),
        "allowed_hosts": allowed_hosts(args.host, args.port),
    })
    server = ThreadingHTTPServer((args.host, args.port), handler)
    print("Gestion Velora MailOps Kanban: http://{}:{}".format(args.host, args.port), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
