"""Reviewable maintenance decisions and outcomes, grounded in a MailOps case.

Recommendations are prompts for an operator, never an authorization to contact
residents, assign a vendor, or diagnose equipment. The source is the stored
message preview, which may omit details from the original correspondence.
"""
import json
import os
import re
import subprocess
from pathlib import Path
from uuid import UUID
from typing import Any, Dict, List

from .database import StateStore, now_iso
from .privacy import redact


ACTIONS = {"ask", "remote_guidance", "dispatch", "escalate", "wait"}
SYSTEMS = {"water", "hvac", "other", "unknown"}
OUTCOMES = {"resolved", "unresolved", "duplicate", "not_confirmed"}
URGENCIES = {"unknown", "routine", "soon", "urgent"}


def _text(value: Any, name: str, limit: int = 2000, required: bool = False) -> str:
    result = str(value or "").strip()
    if len(result) > limit:
        raise ValueError("{} is too long".format(name))
    if required and not result:
        raise ValueError("{} is required".format(name))
    return result


def _signals(text: str) -> List[str]:
    # Flags are leads, not assertions: quoted, negated and historical language
    # cannot establish the current condition. A human must inspect the source.
    patterns = {
        "water": r"\b(leak|leaking|flood|water|fuite|inondation|eau)\b",
        "hvac": r"\b(heat|heating|hvac|furnace|climatisation|chauffage|thermopompe)\b",
        "possible_urgent": r"\b(flooding|burst|active (?:water )?leak|no heat|no heating|gas smell|smoke|inondation|fuite active|sans chauffage|pas de chauffage|odeur de gaz|fumée)\b",
    }
    return [key for key, pattern in patterns.items() if re.search(pattern, text, re.IGNORECASE)]


class MaintenanceDispatch:
    def __init__(self, state: StateStore, company_id: str) -> None:
        self.state = state
        self.company_id = _text(company_id, "company", 160, True)

    def _case(self, case_key: str) -> Dict[str, Any]:
        rows = self.state.rows("SELECT case_key,title,topic,request_type,status FROM cases WHERE case_key=?", (case_key,))
        if not rows:
            raise ValueError("Unknown case")
        return rows[0]

    def review(self, case_key: str) -> Dict[str, Any]:
        case_key = _text(case_key, "case", 300, True)
        case = self._case(case_key)
        messages = self.state.rows(
            """SELECT m.id,m.subject,m.body_preview,m.web_link,cm.direction,cm.occurred_at
            FROM case_messages cm JOIN messages m ON m.id=cm.message_id
            WHERE cm.case_key=? ORDER BY cm.occurred_at DESC""", (case_key,))
        attachments = self.state.rows(
            """SELECT a.document_id,a.message_id,a.file_name,a.reported_content_type,
            a.verified_content_type,a.reconciliation_status,a.inspected_at
            FROM outlook_attachments a JOIN case_messages cm ON cm.message_id=a.message_id
            WHERE a.company_id=? AND cm.case_key=? AND a.is_inline=0
            ORDER BY a.last_seen_at DESC LIMIT 25""", (self.company_id, case_key))
        attachments = [{**item, "file_name": redact(str(item["file_name"]))} for item in attachments]
        # Inbound only: earlier outbound advice is not current incident evidence.
        inbound = [m for m in messages if m["direction"] == "inbound"]
        newest = inbound[0] if inbound else None
        source_text = "{} {}".format(newest["subject"], newest["body_preview"]) if newest else case["title"]
        signals = _signals(source_text)
        if "possible_urgent" in signals:
            recommendation = {"action": "escalate", "reason": "Signal pouvant indiquer une urgence : examinez le message original immédiatement.", "options": []}
        elif "water" in signals:
            recommendation = {"action": "ask", "reason": "Demandez si l’eau coule actuellement; escaladez immédiatement si la situation est urgente.", "options": ["Si la situation est sécuritaire, demander une photo de la zone touchée.", "Selon les faits confirmés, envisager un plombier; vérifier d’abord la responsabilité et l’accès."]}
        elif "hvac" in signals:
            recommendation = {"action": "ask", "reason": "Demandez si le chauffage ou la climatisation fonctionne actuellement.", "options": ["Demander une photo du réglage affiché au thermostat, si accessible sans risque.", "Selon les faits confirmés, envisager un spécialiste en chauffage ou climatisation."]}
        else:
            recommendation = {"action": "ask", "reason": "Demandez où se situe le problème avant de choisir une intervention.", "options": []}
        events = self.state.rows(
            "SELECT event_id,event_type,payload_json,created_at FROM maintenance_dispatch_events WHERE company_id=? AND case_key=? ORDER BY event_id DESC",
            (self.company_id, case_key))
        history = [{"id": e["event_id"], "type": e["event_type"], "data": json.loads(e["payload_json"]), "created_at": e["created_at"]} for e in events]
        related = []
        latest_decision = next((event for event in history if event["type"] == "decision"), None)
        if latest_decision and latest_decision["data"].get("building_id") and latest_decision["data"].get("system") != "unknown":
            related_rows = self.state.rows(
                """SELECT event_id,case_key,payload_json,created_at FROM maintenance_dispatch_events
                WHERE company_id=? AND case_key<>? AND event_type='decision'
                AND json_extract(payload_json,'$.building_id')=?
                AND json_extract(payload_json,'$.system')=?
                ORDER BY event_id DESC LIMIT 10""",
                (self.company_id, case_key, latest_decision["data"]["building_id"], latest_decision["data"]["system"]))
            for row in related_rows:
                latest_outcomes = self.state.rows(
                    "SELECT payload_json,created_at FROM maintenance_dispatch_events WHERE company_id=? AND case_key=? AND event_type='outcome' AND json_extract(payload_json,'$.decision_id')=? ORDER BY event_id DESC LIMIT 1",
                    (self.company_id, row["case_key"], row["event_id"]))
                latest_outcome = {"data": json.loads(latest_outcomes[0]["payload_json"]), "created_at": latest_outcomes[0]["created_at"]} if latest_outcomes else None
                related.append({"case_key": row["case_key"], "decision": json.loads(row["payload_json"]), "created_at": row["created_at"], "latest_outcome": latest_outcome})
        return {
            "related_episodes": related, "attachments": attachments,
            "default_building_id": configured_default_building(),
            "case": case, "signals": signals, "recommendation": recommendation,
            "sources": [{"message_id": m["id"], "subject": m["subject"], "web_link": m["web_link"], "occurred_at": m["occurred_at"], "direction": m["direction"]} for m in messages],
            "limitations": ["Les aperçus de messages peuvent être incomplets; consultez la correspondance originale.", "L’immeuble, l’unité, l’historique, la météo, le contenu des photos et la disponibilité des entrepreneurs ne sont pas vérifiés ici.", "Ces signaux demandent une révision : ils ne constituent ni un diagnostic ni une évaluation complète de l’urgence."],
            "history": history,
        }

    def record(self, case_key: str, event_type: str, data: Dict[str, Any]) -> Dict[str, Any]:
        case_key = _text(case_key, "case", 300, True)
        self._case(case_key)
        if event_type == "decision":
            action = _text(data.get("action"), "action", 40, True)
            system = _text(data.get("system"), "system", 40, True)
            if action not in ACTIONS or system not in SYSTEMS:
                raise ValueError("Invalid action or system")
            building_id = _text(data.get("building_id"), "building ID", 64)
            if building_id:
                try:
                    building_id = str(UUID(building_id))
                except ValueError as exc:
                    raise ValueError("Invalid building ID") from exc
            urgency = _text(data.get("urgency") or "unknown", "urgency", 40, True)
            if urgency not in URGENCIES:
                raise ValueError("Invalid urgency")
            payload = {"action": action, "system": system, "urgency": urgency, "building_id": building_id,
                       "observed_condition": _text(data.get("observed_condition"), "observed condition"),
                       "access": _text(data.get("access"), "access", 500),
                       "trade": _text(data.get("trade"), "trade", 200),
                       "responsibility": _text(data.get("responsibility"), "responsibility", 500),
                       "building": _text(data.get("building"), "building", 200),
                       "unit": _text(data.get("unit"), "unit", 100),
                       "reason": _text(data.get("reason"), "reason", required=True),
                       "source": _text(data.get("source"), "source", required=True),
                       "actor": _text(data.get("actor"), "actor", 160, True)}
        elif event_type == "outcome":
            result = _text(data.get("outcome"), "outcome", 40, True)
            if result not in OUTCOMES:
                raise ValueError("Invalid outcome")
            try:
                decision_id = int(data.get("decision_id") or 0)
            except (TypeError, ValueError) as exc:
                raise ValueError("A linked decision is required") from exc
            if not self.state.rows("SELECT event_id FROM maintenance_dispatch_events WHERE company_id=? AND case_key=? AND event_id=? AND event_type='decision'", (self.company_id, case_key, decision_id)):
                raise ValueError("A linked decision from this case is required")
            payload = {"outcome": result, "decision_id": decision_id,
                       "finding": _text(data.get("finding"), "finding", required=True),
                       "evidence": _text(data.get("evidence"), "evidence", required=True),
                       "cost": _text(data.get("cost"), "cost", 100),
                       "contractor": _text(data.get("contractor"), "contractor", 200),
                       "follow_up": _text(data.get("follow_up"), "follow-up", 500),
                       "actor": _text(data.get("actor"), "actor", 160, True)}
        else:
            raise ValueError("Invalid event type")
        created_at = now_iso()
        with self.state.connect(immediate=True) as connection:
            if not connection.execute("SELECT 1 FROM companies WHERE company_id=?", (self.company_id,)).fetchone():
                raise ValueError("Unknown company")
            cursor = connection.execute(
                "INSERT INTO maintenance_dispatch_events(company_id,case_key,event_type,payload_json,created_at) VALUES(?,?,?,?,?)",
                (self.company_id, case_key, event_type, json.dumps(payload, ensure_ascii=False), created_at))
            event_id = cursor.lastrowid
        return {"id": event_id, "type": event_type, "data": payload, "created_at": created_at}


def configured_default_building() -> str:
    value = os.environ.get("MANAGER_DISPATCH_DEFAULT_BUILDING", "").strip()
    if not value:
        return ""
    try:
        return str(UUID(value))
    except ValueError:
        return ""


def manager_context(building_id: str, asset_id: str = "", offset: int = 0) -> Dict[str, Any]:
    """Read a deliberately selected building through the configured gateway.

    Credentials stay in the process environment; no case contents are passed to
    the gateway. The response is a page of building records, not proof that any
    item is related to this incident.
    """
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0 or offset > 100000:
        raise ValueError("Invalid history page")
    try:
        building = str(UUID(_text(building_id or configured_default_building(), "building ID", 64, True)))
    except (ValueError, AttributeError) as exc:
        raise ValueError("A valid ManagerSyndicat building UUID is required") from exc
    local_preview = os.environ.get("MANAGER_DISPATCH_LOCAL_PREVIEW", "").strip()
    if local_preview:
        preview_script = Path(local_preview).expanduser().resolve()
        if not preview_script.is_file() or preview_script.name != "rehearse-existing-login.mjs":
            raise ValueError("ManagerSyndicat local preview path is invalid")
        command = ["node", str(preview_script), "--cli", "dispatch-context", "--building", building, "--limit", "25", "--offset", str(offset), "--json"]
        asset = ""
        if asset_id:
            try:
                asset = str(UUID(_text(asset_id, "asset ID", 64, True)))
            except ValueError as exc:
                raise ValueError("A valid ManagerSyndicat asset UUID is required") from exc
            command.extend(["--asset", asset])
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=180, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("ManagerSyndicat local preview is unavailable") from exc
        if result.returncode != 0:
            if "ENOSPC" in result.stderr or "No space left on device" in result.stderr:
                raise ValueError("Insufficient disk space for the read-only Enticy preview copy")
            raise ValueError("ManagerSyndicat local preview could not be loaded; check that the source database is stopped")
        if len(result.stdout) > 1_000_000:
            raise ValueError("ManagerSyndicat local preview returned too much data")
        try:
            bundle = json.loads(result.stdout)
            if bundle.get("source") != "manager-syndicat" or bundle.get("buildingId", "").lower() != building:
                raise ValueError("Mismatched building")
            pages = {}
            for kind in ("requests", "work_orders", "equipment"):
                page = bundle["pages"][kind]
                if page.get("kind") != kind or page.get("buildingId", "").lower() != building or not isinstance(page.get("items"), list):
                    raise ValueError("Invalid page")
                if any(str(item.get("building_id", "")).lower() != building for item in page["items"]):
                    raise ValueError("Mismatched record")
                pages[kind] = {"items": page["items"], "has_more": bool(page.get("hasMore"))}
            history = bundle.get("assetHistory")
            if asset:
                if not isinstance(history, dict) or history.get("asset", {}).get("id", "").lower() != asset or history.get("asset", {}).get("building_id", "").lower() != building or not isinstance(history.get("history", {}).get("items"), list):
                    raise ValueError("Mismatched asset")
                if any(str(item.get("building_id", "")).lower() != building or str(item.get("equipment_id", "")).lower() != asset for item in history["history"]["items"]):
                    raise ValueError("Mismatched asset history")
            elif history is not None:
                raise ValueError("Unexpected asset history")
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            raise ValueError("ManagerSyndicat local preview returned invalid scoped data") from exc
        return {"building_id": building, "offset": offset, "source_label": "Copie locale temporaire en lecture seule", "pages": pages, "asset_history": history, "limitations": ["Les résultats sont paginés; une seule page ne constitue pas un historique complet.", "Ces dossiers concernent l’immeuble choisi mais peuvent être sans rapport avec cette demande."]}

    local_client = os.environ.get("MANAGER_DISPATCH_LOCAL_CLIENT", "").strip()
    configured = local_client or os.environ.get("MANAGER_DISPATCH_GATEWAY", "").strip()
    if not configured:
        raise ValueError("ManagerSyndicat gateway is not configured for this MailOps process")
    gateway = Path(configured).expanduser().resolve()
    expected_name = "persistent-enticy-client.mjs" if local_client else "cli.mjs"
    if not gateway.is_file() or gateway.name != expected_name:
        raise ValueError("ManagerSyndicat gateway path is invalid")
    command = ["node", str(gateway)] + (["cli"] if local_client else [])
    pages = {}
    for kind in ("requests", "work_orders", "equipment"):
        try:
            result = subprocess.run(
                command + ["list", "--kind", kind, "--building", building, "--limit", "25", "--offset", str(offset), "--json"],
                capture_output=True, text=True, timeout=20, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("ManagerSyndicat history is unavailable; check the local gateway") from exc
        if result.returncode != 0 or len(result.stdout) > 1_000_000:
            raise ValueError("ManagerSyndicat history could not be loaded; check gateway access and permissions")
        try:
            page = json.loads(result.stdout)
            if page.get("source") != "manager-syndicat" or page.get("kind") != kind or page.get("buildingId", "").lower() != building or not isinstance(page.get("items"), list):
                raise ValueError("Unexpected response")
            if any(str(item.get("building_id", "")).lower() != building for item in page["items"]):
                raise ValueError("Mismatched building")
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("ManagerSyndicat returned invalid building-scoped data") from exc
        pages[kind] = {"items": page["items"], "has_more": bool(page.get("hasMore"))}
    asset_history = None
    if asset_id:
        try:
            asset = str(UUID(_text(asset_id, "asset ID", 64, True)))
        except (ValueError, AttributeError) as exc:
            raise ValueError("A valid ManagerSyndicat asset UUID is required") from exc
        try:
            result = subprocess.run(command + ["asset-history", "--building", building, "--asset", asset, "--limit", "25", "--offset", str(offset), "--json"], capture_output=True, text=True, timeout=20, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("ManagerSyndicat asset history is unavailable") from exc
        if result.returncode != 0 or len(result.stdout) > 1_000_000:
            raise ValueError("ManagerSyndicat asset history could not be loaded")
        try:
            asset_history = json.loads(result.stdout)
            if asset_history.get("source") != "manager-syndicat" or asset_history.get("buildingId", "").lower() != building or asset_history.get("asset", {}).get("id", "").lower() != asset or asset_history.get("asset", {}).get("building_id", "").lower() != building:
                raise ValueError("Mismatched asset")
            if not isinstance(asset_history.get("history", {}).get("items"), list):
                raise ValueError("Invalid history")
            if any(str(item.get("building_id", "")).lower() != building or str(item.get("equipment_id", "")).lower() != asset for item in asset_history["history"]["items"]):
                raise ValueError("Mismatched history")
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("ManagerSyndicat returned invalid asset history") from exc
    return {"building_id": building, "offset": offset, "source_label": "Copie locale de test Enticy" if local_client else "Passerelle ManagerSyndicat configurée", "pages": pages, "asset_history": asset_history, "limitations": ["Les résultats sont paginés et classés par identifiant; une seule page ne constitue pas un historique complet.", "Ces dossiers concernent l’immeuble choisi mais leur lien avec cette demande n’est pas vérifié."]}
