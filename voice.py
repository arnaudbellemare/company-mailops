from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional

from .database import StateStore, now_iso


VOICE_INTENTS: Dict[str, Dict[str, str]] = {
    "review_today": {"action": "clacky.start_task", "risk": "medium", "approval": "single"},
    "assign_case": {"action": "clacky.start_task", "risk": "medium", "approval": "single"},
    "snooze_case": {"action": "clacky.start_task", "risk": "medium", "approval": "single"},
    "prepare_reply": {"action": "clacky.start_task", "risk": "medium", "approval": "single"},
    "resolve_alert": {"action": "clacky.start_task", "risk": "medium", "approval": "single"},
    "review_clients": {"action": "clacky.start_task", "risk": "medium", "approval": "single"},
    "advance_client": {"action": "clacky.start_task", "risk": "medium", "approval": "single"},
    "record_visit": {"action": "clacky.start_task", "risk": "medium", "approval": "single"},
    "speak_client_brief": {"action": "clacky.start_task", "risk": "medium", "approval": "single"},
    "schedule_callback": {"action": "reminder.create", "risk": "medium", "approval": "single"},
    "schedule_appointment": {"action": "calendar.create_event", "risk": "high", "approval": "single"},
    "send_reply": {"action": "email.send", "risk": "critical", "approval": "double"},
}


@dataclass
class VoiceProposal:
    proposal_id: str
    intent: str
    utterance: str
    action_id: str
    arguments: Dict[str, str]
    risk: str
    approval: str
    warnings: list


class VoiceCommanderBridge:
    """Creates Voice Commander review cards; it cannot approve or execute them."""

    def __init__(self, state: StateStore, company_id: str = "gestion-velora", endpoint: str = "http://127.0.0.1:4873") -> None:
        self.state = state
        self.company_id = company_id
        self.endpoint = endpoint.rstrip("/")
        parts = urllib.parse.urlsplit(self.endpoint)
        if parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Voice Commander endpoint must be loopback")

    def build(self, intent: str, utterance: str, arguments: Dict[str, Any]) -> VoiceProposal:
        definition = VOICE_INTENTS.get(intent)
        if not definition:
            raise ValueError("Unsupported MailOps voice intent")
        clean = {str(key): str(value) for key, value in arguments.items() if str(value).strip()}
        warnings = ["Voice creates a reviewed proposal; it does not execute the MailOps operation."]
        if intent == "send_reply":
            required = {"recipientEmail", "subject", "body"}
            missing = sorted(required - set(clean))
            if missing:
                raise ValueError("Send proposal is missing: {}".format(", ".join(missing)))
            payload = {key: clean[key] for key in ("recipientName", "recipientEmail", "subject", "body") if key in clean}
            warnings.append("Outlook sending is irreversible and requires two confirmations bound to exact fields.")
        elif intent == "schedule_callback":
            required = {"title", "dueAt"}
            missing = sorted(required - set(clean))
            if missing:
                raise ValueError("Callback reminder is missing: {}".format(", ".join(missing)))
            payload = {key: clean[key] for key in ("title", "dueAt", "notes") if key in clean}
            warnings.append("The reminder is created only after Voice Commander approval; the Beads follow-up remains the operational source of truth.")
        elif intent == "schedule_appointment":
            required = {"title", "startAt"}
            missing = sorted(required - set(clean))
            if missing:
                raise ValueError("Appointment proposal is missing: {}".format(", ".join(missing)))
            payload = {key: clean[key] for key in ("title", "startAt", "endAt", "attendees", "location", "notes") if key in clean}
            warnings.append("Calendar creation requires review of the exact time, attendees, location, and notes.")
        else:
            task = clean.get("prompt") or self._mailops_prompt(intent, clean)
            payload = {"prompt": task}
            warnings.append("Clacky must use the Company MailOps skill and return the resulting case/task state.")
        return VoiceProposal(
            "voice-{}".format(uuid.uuid4().hex), intent, utterance.strip(), definition["action"],
            payload, definition["risk"], definition["approval"], warnings,
        )

    def _mailops_prompt(self, intent: str, arguments: Dict[str, str]) -> str:
        instructions = {
            "review_today": "Use the Company MailOps skill to review today's company email cases, Beads work, and open alerts. Make no Outlook writes.",
            "assign_case": "Use the Company MailOps skill to review and assign the specified case. Preserve evidence and approval boundaries.",
            "snooze_case": "Use the Company MailOps skill to snooze or move the specified case after verifying its current state.",
            "prepare_reply": "Use the Company MailOps skill and Outlook connector to prepare an evidence-backed draft only. Do not send.",
            "resolve_alert": "Use the Company MailOps skill to verify and resolve the specified routine alert.",
            "review_clients": "Use the Company MailOps skill to review active CRM client journeys, overdue callbacks, visits, appointments, and linked Beads work. Make no CRM or Outlook writes.",
            "advance_client": "Use the Company MailOps skill to verify the client journey evidence and propose the next stage. Do not change the external CRM without exact approval.",
            "record_visit": "Use the Company MailOps skill to record reviewed visit outcome evidence, update the linked Beads follow-up, and propose the next client step.",
            "speak_client_brief": "Use the Company MailOps skill to prepare a concise client journey brief, then use MailOps local-only speech playback. Do not expose CRM credentials or make external changes.",
        }
        return "{} Company: {}. Arguments: {}".format(instructions[intent], self.company_id, json.dumps(arguments, sort_keys=True))

    def import_proposal(self, proposal: VoiceProposal, timeout: float = 5.0) -> Dict[str, Any]:
        payload = {
            "actionId": proposal.action_id, "utterance": proposal.utterance,
            "arguments": proposal.arguments, "warnings": proposal.warnings,
        }
        request = urllib.request.Request(
            self.endpoint + "/api/actions/import", data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, socket.timeout, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError("Voice Commander proposal import failed: {}".format(exc)) from exc
        action = result.get("action") or {}
        action_id = str(action.get("id") or "")
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO voice_proposals(
                proposal_id,company_id,intent,utterance,arguments_json,voicecommander_action_id,
                voicecommander_proposal_id,risk_level,approval_mode,status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,'proposed',?,?)""",
                (proposal.proposal_id, self.company_id, proposal.intent, proposal.utterance, json.dumps(proposal.arguments, sort_keys=True), proposal.action_id, action_id, proposal.risk, proposal.approval, timestamp, timestamp),
            )
        self.state.record_audit("voice.proposal.import", "voice_proposal", proposal.proposal_id, {}, {
            "intent": proposal.intent, "action_id": proposal.action_id,
            "voicecommander_proposal_id": action_id, "approval": proposal.approval,
        }, actor="voice-commander", company_id=self.company_id)
        return {"mailops_proposal": proposal.proposal_id, "voicecommander_action": action}
