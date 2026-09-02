from __future__ import annotations

import json
import os
import subprocess
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional

from .database import StateStore, now_iso


class VoiceStreamingClient:
    """Persistent NDJSON bridge to Voice Commander's native Core ML stream."""

    def __init__(self, executable: str = "", model_directory: str = "") -> None:
        support = os.path.expanduser("~/Library/Application Support")
        self.executable = executable or os.environ.get("VOICE_COMMANDER_STREAM_CLI") or os.path.join(
            support, "VoiceCommander", "Build", "Voice Commander.app", "Contents", "MacOS", "VoiceCommanderASRCLI",
        )
        self.model_directory = model_directory or os.environ.get("VOICE_COMMANDER_PARAKEET_MODEL_DIR") or os.path.join(
            support, "FluidAudio", "Models", "parakeet-tdt-0.6b-v3-coreml",
        )
        self._lock = threading.RLock()
        self._process: Optional[subprocess.Popen] = None

    def _stop(self) -> None:
        process, self._process = self._process, None
        if process and process.poll() is None:
            process.terminate()

    def _ensure(self) -> subprocess.Popen:
        if self._process and self._process.poll() is None:
            return self._process
        if not os.path.isfile(self.executable) or not os.access(self.executable, os.X_OK):
            raise RuntimeError("Voice Commander streaming CLI is not installed")
        if not os.path.isdir(self.model_directory):
            raise RuntimeError("Voice Commander Parakeet model is not installed")
        process = subprocess.Popen(
            [self.executable, "--model-dir", self.model_directory, "--serve"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1,
        )
        self._process = process
        line = process.stdout.readline() if process.stdout else ""
        try:
            ready = json.loads(line)
        except json.JSONDecodeError as exc:
            self._stop()
            raise RuntimeError("Voice Commander streaming CLI did not start") from exc
        if ready.get("ready") is not True:
            self._stop()
            raise RuntimeError(str(ready.get("error") or "Voice Commander streaming CLI is not ready"))
        return process

    def _request(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            process = self._ensure()
            if not process.stdin or not process.stdout:
                self._stop()
                raise RuntimeError("Voice Commander streaming pipe is unavailable")
            try:
                process.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
                process.stdin.flush()
                line = process.stdout.readline()
                result = json.loads(line)
            except (BrokenPipeError, OSError, json.JSONDecodeError) as exc:
                self._stop()
                raise RuntimeError("Voice Commander streaming request failed") from exc
            if result.get("error"):
                raise RuntimeError(str(result["error"]))
            return result

    def start(self, session: str) -> Dict[str, Any]:
        return self._request({"op": "start", "session": session})

    def audio(self, session: str, pcm: bytes, sample_rate: int) -> Dict[str, Any]:
        import base64
        return self._request({
            "op": "audio", "session": session, "sampleRate": sample_rate,
            "pcmBase64": base64.b64encode(pcm).decode("ascii"),
        })

    def finish(self, session: str) -> Dict[str, Any]:
        return self._request({"op": "finish", "session": session})

    def cancel(self, session: str) -> Dict[str, Any]:
        return self._request({"op": "cancel", "session": session})


class VoiceRuntimeClient:
    """Small loopback-only adapter for Voice Commander.

    Voice Commander owns Parakeet audio transcription and Commander-1 wording
    cleanup. MailOps receives only the resulting transcript and never gives the
    voice runtime authority to plan or execute a CRM mutation.
    """

    def __init__(self, endpoint: str = "") -> None:
        self.endpoint = (endpoint or os.environ.get("VOICE_COMMANDER_URL") or "http://127.0.0.1:4873").rstrip("/")
        parts = urllib.parse.urlsplit(self.endpoint)
        if parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Voice Commander endpoint must be loopback")

    def _json(self, path: str, data: Optional[bytes] = None,
              headers: Optional[Dict[str, str]] = None, timeout: float = 8.0) -> Dict[str, Any]:
        request = urllib.request.Request(
            self.endpoint + path,
            data=data,
            headers=headers or {},
            method="POST" if data is not None else "GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, socket.timeout, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError("Voice Commander is unavailable: {}".format(exc)) from exc
        if not isinstance(result, dict):
            raise RuntimeError("Voice Commander returned an invalid response")
        return result

    def status(self) -> Dict[str, Any]:
        result = self._json("/api/status", timeout=2.0)
        state = result.get("state") if isinstance(result.get("state"), dict) else {}
        settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
        capabilities = result.get("capabilities") if isinstance(result.get("capabilities"), dict) else {}
        model = result.get("activeModel") if isinstance(result.get("activeModel"), dict) else {}
        return {
            "connected": True,
            "runtime": "voice-commander",
            "transcription_engine": state.get("engine") or model.get("runtime") or "unknown",
            "transcription_model": model.get("shortName") or model.get("displayName") or "Parakeet",
            "cleanup_model": "Commander-1",
            "parakeet_ready": bool(capabilities.get("parakeetConfigured") or capabilities.get("parakeetRuntimeConfigured")),
            "commander_ready": bool(capabilities.get("commander1Configured")),
            "local_only": bool(model.get("localOnly", True)),
            "training_signals": bool(settings.get("trainingSignalCollectionEnabled")),
            "training_redaction": settings.get("trainingSignalRedactionEnabled") is not False,
        }

    def refine(self, text: str) -> Dict[str, Any]:
        result = self._json(
            "/api/command/preview",
            json.dumps({"text": text}).encode("utf-8"),
            {"Content-Type": "application/json"},
            timeout=12.0,
        )
        cleanup = result.get("cleanup") if isinstance(result.get("cleanup"), dict) else {}
        cleaned = str(cleanup.get("cleanedText") or text).strip()
        engine = str(cleanup.get("engineUsed") or "commander-1")
        return {
            "text": cleaned,
            "changed": cleaned != text.strip(),
            "applied": cleanup.get("applied") if isinstance(cleanup.get("applied"), list) else [],
            "runtime": "voice-commander",
            "cleanup_model": "commander-1" if engine not in {"heuristic", "builtin"} else "voice-commander-heuristic",
            "engine_used": engine,
        }

    def transcribe(self, audio: bytes, content_type: str, extension: str) -> Dict[str, Any]:
        return self._json(
            "/api/transcribe",
            audio,
            {"Content-Type": content_type, "X-File-Extension": extension},
            timeout=60.0,
        )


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
