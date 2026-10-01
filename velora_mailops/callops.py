from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .agents import AgentSupervisor, canonical_json, require_live_approval
from .beads import TaskStore
from .database import StateStore, now_iso
from .models import TaskCandidate
from .privacy import redact
from .sales import SalesActivityInput, SalesRecordService, normalize_channel, stable_id


MAX_RECORDING_BYTES = 100 * 1024 * 1024
CALL_STATES = {"proposed", "approved", "media_ready", "ringing", "active", "completed", "failed", "cancelled"}
SPEAKER_ROLES = {"agent", "customer", "prospect", "unknown"}
# Statuses in which a call is live enough to accept transcript or recording data.
# `completed`, `cancelled`, and `failed` are deliberately excluded.
LIVE_CALL_STATUSES = {"media_ready", "ringing", "active"}
_FALSE_TEXT = {"false", "0", "no", "off", "none", "null", ""}


def _attested(value: Any) -> bool:
    """Strict truthiness for an operator attestation.

    ``bool("false")`` is ``True``, which would let the string "false" satisfy a
    do-not-call check, so textual negatives are resolved explicitly.
    """
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_TEXT
    return bool(value)


def _confidence(value: Any) -> float:
    """Transcript confidence, tolerating an explicit null or unparseable value."""
    if value is None:
        return 1.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 1.0


def _parse_json(value: Any, fallback: Any) -> Any:
    try:
        return json.loads(str(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        return fallback


def _recording_type(content: bytes) -> str:
    if content.startswith(b"RIFF") and content[8:12] == b"WAVE":
        return "audio/wav"
    if content.startswith(b"ID3") or content[:2] in {b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"}:
        return "audio/mpeg"
    if content.startswith(b"OggS"):
        return "audio/ogg"
    if len(content) >= 12 and content[4:8] == b"ftyp":
        return "audio/mp4"
    return ""


class CallOpsService:
    """Tenant-scoped voice-provider control plane.

    This owns agents, playbooks, media evidence and business outcomes. A SIP
    trunk is still required to terminate calls on the public phone network; it
    receives no authority to interpret calls or mutate company systems.
    """

    def __init__(
        self,
        state: StateStore,
        company_id: str = "gestion-velora",
        task_store: Optional[TaskStore] = None,
        recording_root: str = "",
    ) -> None:
        self.state = state
        self.company_id = company_id
        self.supervisor = AgentSupervisor(state, company_id)
        self.sales = SalesRecordService(state, company_id)
        self.task_store = task_store
        self.recording_root = Path(recording_root) if recording_root else state.path.parent / "call-recordings"
        self.seed_defaults()

    def seed_defaults(self) -> None:
        timestamp = now_iso()
        profiles = [
            ("voice-fr-ca-professional", "Français canadien — professionnel", "fr-CA", "Québec", "calm, clear, concise", "Amelie"),
            ("voice-en-ca-professional", "Canadian English — professional", "en-CA", "Canada", "warm, clear, concise", "Samantha"),
        ]
        playbooks = [
            (
                "reception-inbound", "Réception / Reception", "inbound",
                "Identify the caller, understand the request, route it, and create a reviewed next action.",
                "operations-manager", "voice-fr-ca-professional",
                "Bonjour, vous parlez avec l’assistant téléphonique de Gestion Velora. Je peux recueillir votre demande et vous transférer au besoin.",
                ["Quel est votre nom?", "Pour quel immeuble ou projet appelez-vous?", "Que pouvons-nous faire pour vous?", "Y a-t-il une échéance ou une urgence?"],
            ),
            (
                "sales-qualification-outbound", "Qualification commerciale", "outbound",
                "Confirm consent to continue, qualify the opportunity, record objections, and propose a next step.",
                "operations-manager", "voice-fr-ca-professional",
                "Bonjour, je suis l’assistant téléphonique de Gestion Velora. Cet appel est effectué avec l’autorisation de l’entreprise. Est-ce un bon moment pour parler?",
                ["Quel besoin cherchez-vous à résoudre?", "Quel est votre échéancier?", "Qui participe à la décision?", "Quelle serait la meilleure prochaine étape?"],
            ),
            (
                "service-maintenance-inbound", "Demande de service / Maintenance", "inbound",
                "Capture the location, issue, access constraints, safety risk, evidence, and preferred follow-up.",
                "maintenance-dispatcher", "voice-fr-ca-professional",
                "Bonjour, vous parlez avec l’assistant de service de Gestion Velora. Je vais documenter la situation et organiser le suivi approprié.",
                ["Quelle est l’adresse et l’unité?", "Que s’est-il passé?", "Y a-t-il un risque immédiat?", "Quand pouvons-nous accéder aux lieux?"],
            ),
        ]
        with self.state.connect() as connection:
            for profile_id, name, locale, accent, persona, voice in profiles:
                connection.execute(
                    """INSERT OR IGNORE INTO call_voice_profiles(
                    company_id,voice_profile_id,display_name,locale,accent,persona,tts_engine,
                    tts_voice,speaking_rate,settings_json,enabled,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,'voice-commander',?,1.0,?,1,?,?)""",
                    (
                        self.company_id, profile_id, name, locale, accent, persona, voice,
                        canonical_json({"cleanup_model": "commander-1", "streaming_audio": True}),
                        timestamp, timestamp,
                    ),
                )
            for playbook_id, name, direction, purpose, role, voice_id, disclosure, questions in playbooks:
                connection.execute(
                    """INSERT OR IGNORE INTO call_playbooks(
                    company_id,playbook_id,name,direction,purpose,agent_role,voice_profile_id,
                    opening_disclosure,questions_json,qualification_json,escalation_json,
                    protected_topics_json,enabled,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?, ?,1,?,?)""",
                    (
                        self.company_id, playbook_id, name, direction, purpose, role, voice_id,
                        disclosure, canonical_json(questions), canonical_json([
                            "identity", "need", "deadline", "decision_process", "next_action",
                        ]), canonical_json({
                            "human_transfer": ["safety", "legal", "payment", "complaint", "requested_by_caller"],
                        }), canonical_json([
                            "price", "discount", "contract", "legal_advice", "payment", "promised_date",
                        ]), timestamp, timestamp,
                    ),
                )
            connection.execute(
                """INSERT OR IGNORE INTO call_policies(
                company_id,jurisdiction,recording_mode,retention_days,outbound_mode,
                do_not_call_required,allowed_hours_json,human_transfer_required,updated_by,updated_at)
                VALUES(?,'CA-QC','explicit_consent',30,'approved_only',1,?,1,'system-safe-default',?)""",
                (
                    self.company_id,
                    canonical_json({"timezone": "America/Toronto", "weekdays": "09:00-17:00"}),
                    timestamp,
                ),
            )

    def capabilities(self) -> Dict[str, Any]:
        return {
            "company_id": self.company_id,
            "provider": "mailops-callops",
            "voice_runtime": "voice-commander",
            "transcript_cleanup": "commander-1",
            "speech_to_text": "pluggable-local-streaming-adapter",
            "speaker_separation": "segment-level speaker labels and roles",
            "text_to_speech": "configurable voice profiles",
            "recording_ingestion": {"local_only": True, "maximum_bytes": MAX_RECORDING_BYTES},
            "public_phone_network": {
                "owned_by_callops": False,
                "boundary": "A regulated SIP carrier supplies numbers and PSTN termination only",
            },
            "protected": [
                "start_or_answer_call", "recording", "crm_write", "email_send", "price",
                "promise", "legal_or_financial_commitment",
            ],
            "automatic_outbound_calls": False,
        }

    def configuration(self) -> Dict[str, Any]:
        profiles = self.state.rows(
            """SELECT voice_profile_id,display_name,locale,accent,persona,tts_engine,tts_voice,
            speaking_rate,enabled,settings_json,updated_at FROM call_voice_profiles
            WHERE company_id=? ORDER BY display_name""", (self.company_id,),
        )
        for profile in profiles:
            profile["settings"] = _parse_json(profile.pop("settings_json"), {})
        playbooks = self.state.rows(
            "SELECT * FROM call_playbooks WHERE company_id=? ORDER BY name", (self.company_id,),
        )
        for playbook in playbooks:
            for source, target, fallback in (
                ("questions_json", "questions", []), ("qualification_json", "qualification", []),
                ("escalation_json", "escalation", {}), ("protected_topics_json", "protected_topics", []),
            ):
                playbook[target] = _parse_json(playbook.pop(source), fallback)
        policy = self.state.rows("SELECT * FROM call_policies WHERE company_id=?", (self.company_id,))[0]
        policy["allowed_hours"] = _parse_json(policy.pop("allowed_hours_json"), {})
        return {"company_id": self.company_id, "profiles": profiles, "playbooks": playbooks, "policy": policy}

    def propose_session(self, arguments: Mapping[str, Any]) -> Dict[str, Any]:
        operation_id = stable_id("call-operation", str(arguments.get("operation_id") or ""))
        direction = str(arguments.get("direction") or "").strip().lower()
        if direction not in {"inbound", "outbound"}:
            raise ValueError("Call direction must be inbound or outbound")
        from_address = str(arguments.get("from") or "").strip()
        to_address = str(arguments.get("to") or "").strip()
        if not from_address or not to_address:
            raise ValueError("Exact from and to addresses are required")
        playbook_id = str(arguments.get("playbook_id") or "").strip()
        voice_profile_id = str(arguments.get("voice_profile_id") or "").strip()
        playbook_rows = self.state.rows(
            """SELECT * FROM call_playbooks WHERE company_id=? AND playbook_id=? AND enabled=1""",
            (self.company_id, playbook_id),
        )
        if not playbook_rows:
            raise ValueError("Unknown or disabled call playbook")
        playbook = playbook_rows[0]
        if playbook["direction"] not in {direction, "both"}:
            raise ValueError("Call playbook does not support this direction")
        if not self.state.rows(
            """SELECT voice_profile_id FROM call_voice_profiles
            WHERE company_id=? AND voice_profile_id=? AND enabled=1""",
            (self.company_id, voice_profile_id),
        ):
            raise ValueError("Unknown or disabled voice profile")
        policy = self.state.rows("SELECT * FROM call_policies WHERE company_id=?", (self.company_id,))[0]
        if direction == "outbound" and policy["outbound_mode"] == "disabled":
            raise ValueError("Outbound calls are disabled by company policy")
        outbound_basis = ""
        if direction == "outbound":
            try:
                normalized_target = normalize_channel("phone", to_address)
            except ValueError as exc:
                raise ValueError("Outbound target must be a valid phone channel") from exc
            channels = self.state.rows(
                """SELECT consent_status FROM sales_person_channels
                WHERE company_id=? AND channel_type='phone' AND normalized_value=?""",
                (self.company_id, normalized_target),
            )
            statuses = {str(row["consent_status"] or "unknown") for row in channels}
            if statuses & {"denied", "revoked", "opted_out"}:
                raise ValueError("Outbound call is blocked by the contact consent state")
            if "granted" in statuses:
                outbound_basis = "crm_phone_consent_granted"
            elif _attested(arguments.get("do_not_call_checked")) and str(arguments.get("contact_basis") or "").strip():
                # Calling-window rules govern cold outreach. Returning a call from a
                # contact who has granted consent is deliberately not restricted.
                self._require_allowed_hours(policy)
                outbound_basis = redact(str(arguments.get("contact_basis")))[:500]
            else:
                raise ValueError("Outbound prospecting requires a documented contact basis and do-not-call check")
        recording = bool(arguments.get("recording"))
        if recording and policy["recording_mode"] == "disabled":
            raise ValueError("Recording is disabled by company policy")
        call_id = "call-{}".format(hashlib.sha256(operation_id.encode("utf-8")).hexdigest()[:28])
        exact = {
            "operation_id": operation_id,
            "call_id": call_id,
            "direction": direction,
            "from": from_address,
            "to": to_address,
            "playbook_id": playbook_id,
            "voice_profile_id": voice_profile_id,
            "recording": recording,
            "person_id": str(arguments.get("person_id") or ""),
            "deal_id": str(arguments.get("deal_id") or ""),
            "case_key": str(arguments.get("case_key") or ""),
            "purpose": redact(str(arguments.get("purpose") or playbook["purpose"]))[:1000],
            "outbound_control": outbound_basis,
        }
        existing = self.state.rows(
            "SELECT * FROM call_sessions WHERE company_id=? AND operation_id=?",
            (self.company_id, operation_id),
        )
        if existing:
            existing_exact = self._session_exact(existing[0])
            if canonical_json(existing_exact) != canonical_json(exact):
                raise ValueError("Call operation id is already bound to different arguments")
            approval = self.state.rows(
                """SELECT approval_id,status,arguments_json FROM approval_requests
                WHERE company_id=? AND action='call.session.start' AND arguments_json=?
                ORDER BY requested_at DESC LIMIT 1""", (self.company_id, canonical_json(exact)),
            )
            return {
                "status": approval[0]["status"] if approval else existing[0]["status"],
                "call_id": call_id, "approval_id": approval[0]["approval_id"] if approval else "",
                "arguments": exact, "reused": True, "network_connected": False,
            }
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO call_sessions(
                company_id,call_id,operation_id,direction,status,revision,playbook_id,
                voice_profile_id,from_address,to_address,person_id,deal_id,case_key,
                consent_status,recording_state,language,summary,created_at,updated_at)
                VALUES(?,?,?,?,'proposed',1,?,?,?,?,?,?,?,'unknown',?,?,'',?,?)""",
                (
                    self.company_id, call_id, operation_id, direction, playbook_id,
                    voice_profile_id, from_address, to_address, exact["person_id"], exact["deal_id"],
                    exact["case_key"], "requested" if recording else "off",
                    self._profile_locale(voice_profile_id), timestamp, timestamp,
                ),
            )
            participants = (
                ("participant-agent", "agent", from_address if direction == "outbound" else to_address),
                ("participant-caller", "prospect" if direction == "outbound" else "customer", to_address if direction == "outbound" else from_address),
            )
            for participant_id, role, channel in participants:
                connection.execute(
                    """INSERT INTO call_participants(
                    company_id,call_id,participant_id,role,channel_type,channel_value,
                    created_at,updated_at) VALUES(?,?,?,?, 'phone',?,?,?)""",
                    (self.company_id, call_id, participant_id, role, channel, timestamp, timestamp),
                )
        approval_id = self.supervisor.request_approval(
            "operations-manager", "call.session.start", exact,
            list(arguments.get("evidence") or []),
            str(arguments.get("reason") or "Start or answer a reviewed company call."),
            "critical" if direction == "outbound" or recording else "high",
        )
        return {
            "status": "pending", "call_id": call_id, "approval_id": approval_id,
            "arguments": exact, "approval_required": True, "network_connected": False,
        }

    def execute_session(self, approval_id: str) -> Dict[str, Any]:
        request = self._approved_request(approval_id, "call.session.start")
        exact = json.loads(request["arguments_json"])
        call_id = str(exact["call_id"])
        rows = self.state.rows(
            "SELECT * FROM call_sessions WHERE company_id=? AND call_id=?", (self.company_id, call_id),
        )
        if not rows:
            raise ValueError("Approved call session is missing")
        previous = self._prior_execution(str(exact["operation_id"]), approval_id)
        if previous:
            return _parse_json(previous["result_json"], {})
        # Company OS decides: raises unless a person's grant for this exact call was
        # consumed just now. Nothing below runs without it.
        self.supervisor.consume_company_os_grant(request)
        with self.state.connect() as connection:
            updated = connection.execute(
                """UPDATE call_sessions SET status='media_ready',revision=revision+1,updated_at=?
                WHERE company_id=? AND call_id=? AND status IN ('proposed','approved')""",
                (now_iso(), self.company_id, call_id),
            ).rowcount
        if not updated:
            current = self._session(call_id)
            # A finished call must not report itself newly media_ready; only a session
            # already in a live state is a tolerable idempotent replay.
            if current["status"] not in LIVE_CALL_STATUSES:
                raise ValueError("Call session is {} and cannot become media_ready".format(current["status"]))
        result = {
            "status": "media_ready", "call_id": call_id, "approval_id": approval_id,
            "voice_runtime": "voice-commander", "cleanup_model": "commander-1",
            "network_connected": False,
            "carrier_boundary": "Attach an approved SIP trunk to place or answer the public-network call",
        }
        self._record_execution(exact["operation_id"], approval_id, request, "call.session.start", result)
        return result

    def _require_allowed_hours(self, policy: Mapping[str, Any], now: Optional[datetime] = None) -> None:
        """Enforce the calling window the company policy declares.

        ``allowed_hours_json`` was seeded but never checked, so the outbound
        time-window control the policy implies did not exist. An unparseable or
        absent window is treated as "no restriction" rather than a hard block.
        """
        window = _parse_json(policy["allowed_hours_json"] if "allowed_hours_json" in policy.keys() else "", {})
        if not isinstance(window, dict):
            return
        span = str(window.get("weekdays") or "").strip()
        if not span or "-" not in span:
            return
        moment = now or datetime.now(timezone.utc)
        zone = str(window.get("timezone") or "").strip()
        if zone:
            try:
                from zoneinfo import ZoneInfo

                moment = moment.astimezone(ZoneInfo(zone))
            except Exception:
                return
        try:
            start_text, end_text = span.split("-", 1)
            start = datetime.strptime(start_text.strip(), "%H:%M").time()
            end = datetime.strptime(end_text.strip(), "%H:%M").time()
        except ValueError:
            return
        if moment.weekday() >= 5 or not (start <= moment.time() <= end):
            raise ValueError(
                "Outbound calling is outside the {} window allowed by company policy".format(span)
            )

    def append_transcript(self, call_id: str, ingestion_id: str, segments: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        session = self._session(call_id)
        # Appending after completion bumps the transcript revision and silently
        # invalidates any in-flight outcome proposal, so a finished call is closed.
        if session["status"] not in LIVE_CALL_STATUSES:
            raise ValueError("Call session is {} and cannot accept transcript segments".format(session["status"]))
        if not segments or len(segments) > 100:
            raise ValueError("Provide between one and 100 transcript segments")
        ingestion_id = stable_id("transcript-batch", ingestion_id)
        replay = self.state.rows(
            """SELECT * FROM call_transcript_segments WHERE company_id=? AND call_id=?
            AND ingestion_id=? ORDER BY sequence_number""", (self.company_id, call_id, ingestion_id),
        )
        if replay:
            if len(replay) != len(segments):
                raise ValueError("Transcript ingestion id is already bound to different segments")
            for stored, incoming in zip(replay, segments):
                incoming_role = str(incoming.get("speaker_role") or "unknown").lower()
                comparable = {
                    "speaker_label": redact(str(incoming.get("speaker_label") or incoming_role))[:120],
                    "speaker_role": incoming_role,
                    "start_ms": max(0, int(incoming.get("start_ms") or 0)),
                    "end_ms": max(max(0, int(incoming.get("start_ms") or 0)), int(incoming.get("end_ms") or incoming.get("start_ms") or 0)),
                    "raw_text": redact(str(incoming.get("raw_text") or incoming.get("text") or "").strip())[:10000],
                    "cleaned_text": redact(str(incoming.get("cleaned_text") or incoming.get("raw_text") or incoming.get("text") or "").strip())[:10000],
                }
                if any(stored[key] != value for key, value in comparable.items()):
                    raise ValueError("Transcript ingestion id is already bound to different segments")
            return {
                "call_id": call_id, "transcript_revision": replay[0]["transcript_revision"],
                "segment_ids": [row["segment_id"] for row in replay],
                "final_segments": len(replay), "replayed": True,
            }
        current = self.state.rows(
            """SELECT COALESCE(MAX(transcript_revision),0) AS revision,
            COALESCE(MAX(sequence_number),-1) AS sequence_number FROM call_transcript_segments
            WHERE company_id=? AND call_id=?""", (self.company_id, call_id),
        )[0]
        revision = int(current["revision"]) + 1
        next_sequence = int(current["sequence_number"]) + 1
        timestamp = now_iso()
        created: List[str] = []
        try:
            with self.state.connect() as connection:
                for offset, raw in enumerate(segments):
                    role = str(raw.get("speaker_role") or "unknown").lower()
                    if role not in SPEAKER_ROLES:
                        raise ValueError("Unknown transcript speaker role")
                    raw_text = str(raw.get("raw_text") or raw.get("text") or "").strip()
                    cleaned = str(raw.get("cleaned_text") or raw_text).strip()
                    if not raw_text or not cleaned:
                        raise ValueError("Transcript segment text is required")
                    start_ms = max(0, int(raw.get("start_ms") or 0))
                    end_ms = max(start_ms, int(raw.get("end_ms") or start_ms))
                    sequence = next_sequence + offset
                    segment_id = str(raw.get("segment_id") or "segment-{}".format(
                        hashlib.sha256("{}:{}:{}".format(call_id, revision, sequence).encode("utf-8")).hexdigest()[:24]
                    ))
                    connection.execute(
                        """INSERT INTO call_transcript_segments(
                        company_id,call_id,segment_id,ingestion_id,sequence_number,transcript_revision,
                        speaker_label,speaker_role,start_ms,end_ms,raw_text,cleaned_text,
                        language,confidence,is_final,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            self.company_id, call_id, segment_id, ingestion_id, sequence, revision,
                            redact(str(raw.get("speaker_label") or role))[:120], role, start_ms, end_ms,
                            redact(raw_text)[:10000], redact(cleaned)[:10000],
                            str(raw.get("language") or session["language"] or "")[:20],
                            min(1.0, max(0.0, _confidence(raw.get("confidence", 1.0)))),
                            int(bool(raw.get("is_final", True))), timestamp,
                        ),
                    )
                    created.append(segment_id)
                connection.execute(
                    """UPDATE call_sessions SET revision=revision+1,status=CASE
                    WHEN status='media_ready' THEN 'active' ELSE status END,
                    started_at=COALESCE(started_at,?),updated_at=? WHERE company_id=? AND call_id=?""",
                    (timestamp, timestamp, self.company_id, call_id),
                )
        except sqlite3.IntegrityError as exc:
            raise ValueError("Concurrent transcript append detected; retry") from exc
        self.state.record_audit(
            "call.transcript.append", "call", call_id, {},
            {"transcript_revision": revision, "segments": len(created), "cleanup_model": "commander-1"},
            actor="voice-commander", company_id=self.company_id,
        )
        return {"call_id": call_id, "transcript_revision": revision, "segment_ids": created, "final_segments": len(created), "replayed": False}

    def record_consent(self, call_id: str, status: str, method: str, evidence_segment_id: str, actor: str) -> Dict[str, Any]:
        session = self._session(call_id)
        if status not in {"disclosed", "granted", "denied", "revoked"}:
            raise ValueError("Unsupported call consent status")
        if status in {"granted", "disclosed"} and not evidence_segment_id:
            raise ValueError("Consent disclosure or grant requires transcript evidence")
        if evidence_segment_id and not self.state.rows(
            """SELECT segment_id FROM call_transcript_segments
            WHERE company_id=? AND call_id=? AND segment_id=?""",
            (self.company_id, call_id, evidence_segment_id),
        ):
            raise ValueError("Consent evidence segment is not part of this call")
        event_id = "consent-{}".format(uuid.uuid4().hex)
        recording_state = session["recording_state"]
        stored_recordings = 0
        if status == "granted" and recording_state == "requested":
            recording_state = "consented"
        elif status in {"denied", "revoked"}:
            recording_state = "off"
            stored_recordings = int(self.state.rows(
                """SELECT COUNT(*) AS total FROM call_recordings
                WHERE company_id=? AND call_id=? AND deleted_at IS NULL""",
                (self.company_id, call_id),
            )[0]["total"])
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO call_consent_events(
                event_id,company_id,call_id,status,method,evidence_segment_id,actor,occurred_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (event_id, self.company_id, call_id, status, redact(method), evidence_segment_id, redact(actor), now_iso()),
            )
            connection.execute(
                """UPDATE call_sessions SET consent_status=?,recording_state=?,revision=revision+1,updated_at=?
                WHERE company_id=? AND call_id=?""",
                (status, recording_state, now_iso(), self.company_id, call_id),
            )
        if stored_recordings:
            self.state.record_audit(
                "call.consent.recordings_retained", "call", call_id, {},
                {"consent_status": status, "stored_recordings": stored_recordings, "requires_review": True},
                actor="voice-commander", company_id=self.company_id,
            )
        return {"call_id": call_id, "consent_status": status, "recording_state": recording_state, "event_id": event_id, "stored_recordings": stored_recordings}

    def ingest_recording(self, call_id: str, content: bytes, reported_type: str, duration_ms: int = 0) -> Dict[str, Any]:
        session = self._session(call_id)
        # Assert the session lifecycle independently rather than relying on the
        # transcript gate: a cancelled or unapproved call must never accept audio.
        if session["status"] not in LIVE_CALL_STATUSES:
            raise ValueError("Call session is {} and cannot accept a recording".format(session["status"]))
        if session["consent_status"] != "granted" or session["recording_state"] not in {"consented", "recording", "stored"}:
            raise ValueError("Recording ingestion requires explicit recorded consent")
        if not content or len(content) > MAX_RECORDING_BYTES:
            raise ValueError("Call recording must be between 1 byte and 100 MB")
        verified_type = _recording_type(content)
        reported = str(reported_type or "").split(";", 1)[0].strip().lower()
        if not verified_type or reported not in {verified_type, "application/octet-stream"}:
            raise ValueError("Recording bytes do not match an approved audio type")
        digest = hashlib.sha256(content).hexdigest()
        existing = self.state.rows(
            """SELECT recording_id,content_type,size_bytes,duration_ms,retention_until,status
            FROM call_recordings WHERE company_id=? AND call_id=? AND content_sha256=?""",
            (self.company_id, call_id, digest),
        )
        if existing:
            return {"call_id": call_id, **existing[0], "reused": True, "local_only": True}
        policy = self.state.rows("SELECT retention_days FROM call_policies WHERE company_id=?", (self.company_id,))[0]
        retention_until = (datetime.now(timezone.utc) + timedelta(days=int(policy["retention_days"]))).isoformat()
        recording_id = "recording-{}".format(uuid.uuid4().hex)
        self.recording_root.mkdir(parents=True, exist_ok=True)
        os.chmod(str(self.recording_root), 0o700)
        storage_key = "{}.bin".format(recording_id)
        path = self.recording_root / storage_key
        with path.open("xb") as handle:
            handle.write(content)
        os.chmod(str(path), 0o600)
        try:
            with self.state.connect() as connection:
                connection.execute(
                    """INSERT INTO call_recordings(
                    company_id,recording_id,call_id,storage_key,content_sha256,content_type,
                    size_bytes,duration_ms,status,retention_until,created_at)
                    VALUES(?,?,?,?,?,?,?,?, 'stored',?,?)""",
                    (
                        self.company_id, recording_id, call_id, storage_key, digest,
                        verified_type, len(content), max(0, int(duration_ms)), retention_until, now_iso(),
                    ),
                )
                connection.execute(
                    """UPDATE call_sessions SET recording_state='stored',revision=revision+1,updated_at=?
                    WHERE company_id=? AND call_id=?""", (now_iso(), self.company_id, call_id),
                )
        except Exception as exc:
            try:
                os.unlink(str(path))
            except OSError:
                pass
            if isinstance(exc, sqlite3.IntegrityError):
                duplicate = self.state.rows(
                    """SELECT recording_id,content_type,size_bytes,duration_ms,retention_until,status
                    FROM call_recordings WHERE company_id=? AND call_id=? AND content_sha256=?""",
                    (self.company_id, call_id, digest),
                )
                if duplicate:
                    return {"call_id": call_id, **duplicate[0], "reused": True, "local_only": True}
                raise ValueError("Call recording was already ingested") from exc
            raise
        self.state.record_audit(
            "call.recording.ingest", "call_recording", recording_id, {},
            {"call_id": call_id, "content_type": verified_type, "size_bytes": len(content), "retention_until": retention_until},
            actor="voice-commander", company_id=self.company_id,
        )
        return {
            "call_id": call_id, "recording_id": recording_id, "content_type": verified_type,
            "size_bytes": len(content), "duration_ms": max(0, int(duration_ms)),
            "retention_until": retention_until, "status": "stored", "reused": False, "local_only": True,
        }

    def complete_session(self, call_id: str, expected_revision: int) -> Dict[str, Any]:
        session = self._session(call_id)
        if int(session["revision"]) != int(expected_revision):
            if session["status"] == "completed":
                return self.context(call_id)
            raise ValueError("Call revision changed; refresh before completing it")
        if session["status"] not in {"media_ready", "ringing", "active"}:
            raise ValueError("Call is not active")
        timestamp = now_iso()
        with self.state.connect() as connection:
            updated = connection.execute(
                """UPDATE call_sessions SET status='completed',revision=revision+1,ended_at=?,updated_at=?
                WHERE company_id=? AND call_id=? AND revision=?""",
                (timestamp, timestamp, self.company_id, call_id, int(expected_revision)),
            ).rowcount
        if not updated:
            current = self._session(call_id)
            raise ValueError("Call completion failed; session is now {} at revision {}".format(current["status"], current["revision"]))
        return self.context(call_id)

    def cancel_session(self, call_id: str, reason: str = "", failure: bool = False) -> Dict[str, Any]:
        session = self._session(call_id)
        if session["status"] not in {"proposed", "approved", "media_ready", "ringing", "active"}:
            raise ValueError("Call session is {} and cannot be cancelled".format(session["status"]))
        status = "failed" if failure else "cancelled"
        timestamp = now_iso()
        with self.state.connect() as connection:
            updated = connection.execute(
                """UPDATE call_sessions SET status=?,revision=revision+1,ended_at=COALESCE(ended_at,?),updated_at=?
                WHERE company_id=? AND call_id=? AND status IN ('proposed','approved','media_ready','ringing','active')""",
                (status, timestamp, timestamp, self.company_id, call_id),
            ).rowcount
        if not updated:
            current = self._session(call_id)
            raise ValueError("Call session is {} and cannot be cancelled".format(current["status"]))
        self.state.record_audit(
            "call.session.cancel", "call", call_id, {"status": session["status"]},
            {"status": status, "reason": redact(str(reason or ""))[:500]},
            actor="voice-commander", company_id=self.company_id,
        )
        return self.context(call_id)

    def resolve_identities(self, call_id: str) -> Dict[str, Any]:
        self._session(call_id)
        participants = self.state.rows(
            "SELECT * FROM call_participants WHERE company_id=? AND call_id=? ORDER BY participant_id",
            (self.company_id, call_id),
        )
        transcript = " ".join(
            row["cleaned_text"] for row in self.state.rows(
                """SELECT cleaned_text FROM call_transcript_segments
                WHERE company_id=? AND call_id=? AND is_final=1 ORDER BY sequence_number""",
                (self.company_id, call_id),
            )
        )
        transcript_emails = sorted(set(re.findall(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", transcript, re.I)))
        results: List[Dict[str, Any]] = []
        for participant in participants:
            candidates: List[Dict[str, Any]] = []
            channel = str(participant["channel_value"] or "")
            if channel:
                try:
                    normalized = normalize_channel(str(participant["channel_type"]), channel)
                except ValueError:
                    normalized = ""
                if normalized:
                    for row in self.state.rows(
                        """SELECT c.person_id,p.display_name,c.channel_type,c.normalized_value
                        FROM sales_person_channels c JOIN sales_people p
                          ON p.company_id=c.company_id AND p.person_id=c.person_id
                        WHERE c.company_id=? AND c.normalized_value=? AND p.deleted_at IS NULL""",
                        (self.company_id, normalized),
                    ):
                        candidates.append({"person_id": row["person_id"], "display_name": row["display_name"], "confidence": 1.0, "evidence": "exact_{}_channel".format(row["channel_type"])})
            if str(participant["role"]) in {"customer", "prospect"}:
                for email in transcript_emails:
                    for row in self.state.rows(
                        """SELECT c.person_id,p.display_name FROM sales_person_channels c JOIN sales_people p
                          ON p.company_id=c.company_id AND p.person_id=c.person_id
                        WHERE c.company_id=? AND c.channel_type='email' AND c.normalized_value=? AND p.deleted_at IS NULL""",
                        (self.company_id, email.lower()),
                    ):
                        # An address merely spoken during a call is a lead, not proof of
                        # identity: the speaker may be naming a third party. Kept below
                        # the auto-resolve threshold so a human confirms it.
                        candidates.append({"person_id": row["person_id"], "display_name": row["display_name"], "confidence": 0.6, "evidence": "email_spoken_in_call"})
            unique = {item["person_id"]: item for item in sorted(candidates, key=lambda item: item["confidence"])}
            ranked = sorted(unique.values(), key=lambda item: (-item["confidence"], item["display_name"]))
            if len(ranked) == 1 and ranked[0]["confidence"] >= 0.95:
                selected = ranked[0]
                with self.state.connect() as connection:
                    connection.execute(
                        """UPDATE call_participants SET person_id=?,display_name=?,resolution_confidence=?,
                        resolution_evidence_json=?,updated_at=? WHERE company_id=? AND call_id=? AND participant_id=?""",
                        (
                            selected["person_id"], redact(selected["display_name"]), selected["confidence"],
                            canonical_json([selected["evidence"]]), now_iso(), self.company_id, call_id, participant["participant_id"],
                        ),
                    )
            results.append({"participant_id": participant["participant_id"], "candidates": ranked, "auto_resolved": len(ranked) == 1 and ranked[0]["confidence"] >= 0.95})
        return {"company_id": self.company_id, "call_id": call_id, "participants": results, "uncertain_matches_require_review": True}

    def propose_outcome(self, arguments: Mapping[str, Any]) -> Dict[str, Any]:
        operation_id = stable_id("call-outcome", str(arguments.get("operation_id") or ""))
        call_id = str(arguments.get("call_id") or "")
        session = self._session(call_id)
        if session["status"] != "completed":
            raise ValueError("Call outcome can be proposed only after the call is completed")
        expected_call_revision = int(arguments.get("call_revision") or 0)
        if expected_call_revision != int(session["revision"]):
            raise ValueError("Call revision changed; refresh before proposing outcomes")
        current_transcript = self._transcript_revision(call_id)
        expected_transcript = int(arguments.get("transcript_revision") or 0)
        if expected_transcript != current_transcript:
            raise ValueError("Transcript revision changed; refresh before proposing outcomes")
        summary = redact(str(arguments.get("summary") or "").strip())[:4000]
        if not summary:
            raise ValueError("Reviewed call summary is required")
        tasks = list(arguments.get("tasks") or [])
        crm_operations = list(arguments.get("crm_operations") or [])
        evidence_ids = [str(value) for value in arguments.get("evidence_segment_ids") or []]
        if not all(isinstance(item, Mapping) for item in tasks + crm_operations):
            raise ValueError("Call tasks and CRM operations must be object lists")
        for task in tasks:
            try:
                self._due_at(str(task.get("due_at") or ""))
            except ValueError as exc:
                raise ValueError("Call task due_at must be an ISO 8601 timestamp") from exc
            try:
                int(task.get("priority", 2))
            except (TypeError, ValueError) as exc:
                raise ValueError("Call task priority must be an integer") from exc
            labels = task.get("labels") or []
            if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
                raise ValueError("Call task labels must be a list of strings")
        available_ids = {
            row["segment_id"] for row in self.state.rows(
                """SELECT segment_id FROM call_transcript_segments
                WHERE company_id=? AND call_id=? AND is_final=1""", (self.company_id, call_id),
            )
        }
        if not evidence_ids or not set(evidence_ids).issubset(available_ids):
            raise ValueError("Call outcomes require final transcript evidence from this call")
        for operation in crm_operations:
            if operation.get("operation") != "activity.create":
                raise ValueError("CallOps currently supports reviewed CRM activity.create outcomes")
            try:
                SalesActivityInput(**dict(operation.get("input") or {}))
            except TypeError as exc:
                raise ValueError("Invalid CRM activity input: {}".format(exc)) from exc
        exact = {
            "operation_id": operation_id, "call_id": call_id,
            "call_revision": expected_call_revision, "transcript_revision": expected_transcript,
            "summary": summary, "person_id": str(arguments.get("person_id") or session["person_id"] or ""),
            "deal_id": str(arguments.get("deal_id") or session["deal_id"] or ""),
            "extracted": dict(arguments.get("extracted") or {}), "tasks": tasks,
            "crm_operations": crm_operations, "evidence_segment_ids": evidence_ids,
        }
        previous = self.state.rows(
            "SELECT * FROM call_outcome_proposals WHERE company_id=? AND operation_id=?",
            (self.company_id, operation_id),
        )
        if previous:
            prior_exact = self._outcome_exact(previous[0])
            if canonical_json(prior_exact) != canonical_json(exact):
                raise ValueError("Call outcome operation id is already bound to different arguments")
            return {"status": previous[0]["status"], "proposal_id": previous[0]["proposal_id"], "approval_id": previous[0]["approval_id"], "arguments": exact, "reused": True}
        evidence = [{"type": "call_transcript_segment", "call_id": call_id, "segment_id": value, "transcript_revision": expected_transcript} for value in evidence_ids]
        approval_id = self.supervisor.request_approval(
            "operations-manager", "call.outcome.commit", exact, evidence,
            str(arguments.get("reason") or "Commit reviewed call outcomes to CRM and Beads."), "high",
        )
        proposal_id = "call-outcome-{}".format(uuid.uuid4().hex)
        timestamp = now_iso()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO call_outcome_proposals(
                company_id,proposal_id,operation_id,call_id,call_revision,transcript_revision,
                summary,person_id,deal_id,extracted_json,tasks_json,crm_operations_json,
                evidence_segment_ids_json,approval_id,status,result_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending','{}',?,?)""",
                (
                    self.company_id, proposal_id, operation_id, call_id, expected_call_revision,
                    expected_transcript, summary, exact["person_id"], exact["deal_id"],
                    canonical_json(exact["extracted"]), canonical_json(tasks), canonical_json(crm_operations),
                    canonical_json(evidence_ids), approval_id, timestamp, timestamp,
                ),
            )
        return {"status": "pending", "proposal_id": proposal_id, "approval_id": approval_id, "arguments": exact, "approval_required": True}

    def execute_outcome(self, approval_id: str) -> Dict[str, Any]:
        request = self._approved_request(approval_id, "call.outcome.commit")
        exact = json.loads(request["arguments_json"])
        proposal_rows = self.state.rows(
            """SELECT * FROM call_outcome_proposals
            WHERE company_id=? AND approval_id=?""", (self.company_id, approval_id),
        )
        if not proposal_rows:
            raise ValueError("Approved call outcome proposal is missing")
        proposal = proposal_rows[0]
        if proposal["status"] == "executed":
            return {**_parse_json(proposal["result_json"], {}), "replayed": True}
        session = self._session(exact["call_id"])
        if int(session["revision"]) != int(exact["call_revision"]) or self._transcript_revision(exact["call_id"]) != int(exact["transcript_revision"]):
            raise ValueError("Call or transcript revision changed after approval; create a new proposal")
        self.supervisor.consume_company_os_grant(request)
        bead_results: List[Dict[str, Any]] = []
        for index, task in enumerate(exact["tasks"]):
            due_at = self._due_at(str(task.get("due_at") or ""))
            candidate = TaskCandidate(
                dedupe_key="call:{}:{}".format(exact["call_id"], task.get("key") or index),
                title=redact(str(task.get("title") or "Call follow-up")),
                description=redact(str(task.get("description") or exact["summary"])),
                priority=max(0, min(4, int(task.get("priority", 2)))),
                due_at=due_at,
                labels=["call", "crm", "follow-up"] + [redact(str(label)) for label in task.get("labels") or []],
                external_ref="call:{}".format(exact["call_id"]),
                message_id=exact["call_id"],
            )
            if self.task_store:
                bead_results.append({"bead_id": self.task_store.upsert(candidate), "status": "created_or_reused", "dedupe_key": candidate.dedupe_key})
            else:
                bead_results.append({"bead_id": "", "status": "beads_store_not_configured", "dedupe_key": candidate.dedupe_key})
        activities: List[Dict[str, Any]] = []
        for op_index, operation in enumerate(exact["crm_operations"]):
            value = dict(operation["input"])
            if not value.get("activity_id"):
                value["activity_id"] = "call-activity-{}".format(
                    hashlib.sha256("{}:{}".format(exact["operation_id"], op_index).encode("utf-8")).hexdigest()[:24]
                )
            if bead_results and not value.get("bead_id"):
                value["bead_id"] = bead_results[0]["bead_id"]
            try:
                activities.append(self.sales.create_activity(SalesActivityInput(**value)))
            except sqlite3.IntegrityError:
                activities.append(self.sales.get("activity", value["activity_id"]))
        result = {
            "status": "executed", "proposal_id": proposal["proposal_id"], "approval_id": approval_id,
            "call_id": exact["call_id"], "beads": bead_results, "crm_activities": activities,
            "outlook_writes": False, "emails_sent": False, "replayed": False,
        }
        with self.state.connect() as connection:
            connection.execute(
                """UPDATE call_outcome_proposals SET status='executed',result_json=?,updated_at=?
                WHERE company_id=? AND proposal_id=?""",
                (canonical_json(result), now_iso(), self.company_id, proposal["proposal_id"]),
            )
            connection.execute(
                """UPDATE call_sessions SET summary=?,updated_at=? WHERE company_id=? AND call_id=?""",
                (exact["summary"], now_iso(), self.company_id, exact["call_id"]),
            )
        self._record_execution(exact["operation_id"], approval_id, request, "call.outcome.commit", result)
        return result

    def sessions(self, limit: int = 50) -> Dict[str, Any]:
        values = self.state.rows(
            """SELECT company_id,call_id,direction,status,revision,playbook_id,voice_profile_id,
            person_id,deal_id,case_key,consent_status,recording_state,language,summary,
            started_at,ended_at,created_at,updated_at FROM call_sessions
            WHERE company_id=? ORDER BY updated_at DESC LIMIT ?""", (self.company_id, max(1, min(100, int(limit)))),
        )
        return {"company_id": self.company_id, "calls": values}

    def context(self, call_id: str) -> Dict[str, Any]:
        session = self._session(call_id)
        safe_session = {key: value for key, value in session.items() if key not in {"from_address", "to_address"}}
        safe_session["from"] = self._masked_address(session["from_address"])
        safe_session["to"] = self._masked_address(session["to_address"])
        segments = self.state.rows(
            """SELECT segment_id,sequence_number,transcript_revision,speaker_label,speaker_role,
            start_ms,end_ms,cleaned_text,language,confidence,is_final,created_at
            FROM call_transcript_segments WHERE company_id=? AND call_id=?
            ORDER BY sequence_number,transcript_revision""", (self.company_id, call_id),
        )
        participants = self.state.rows(
            """SELECT participant_id,role,display_name,channel_type,person_id,
            resolution_confidence,resolution_evidence_json FROM call_participants
            WHERE company_id=? AND call_id=? ORDER BY participant_id""", (self.company_id, call_id),
        )
        for participant in participants:
            participant["resolution_evidence"] = _parse_json(participant.pop("resolution_evidence_json"), [])
        recordings = self.state.rows(
            """SELECT recording_id,content_type,size_bytes,duration_ms,status,retention_until,created_at,deleted_at
            FROM call_recordings WHERE company_id=? AND call_id=? ORDER BY created_at""", (self.company_id, call_id),
        )
        outcomes = self.state.rows(
            """SELECT proposal_id,call_revision,transcript_revision,summary,person_id,deal_id,
            approval_id,status,created_at,updated_at FROM call_outcome_proposals
            WHERE company_id=? AND call_id=? ORDER BY created_at""", (self.company_id, call_id),
        )
        return {
            "company_id": self.company_id, "call": safe_session, "participants": participants,
            "transcript": {"revision": self._transcript_revision(call_id), "segments": segments},
            "recordings": recordings, "outcomes": outcomes,
            "safety": {"provider_addresses_masked": True, "storage_keys_hidden": True, "approval_required": True},
        }

    def _approved_request(self, approval_id: str, action: str) -> Dict[str, Any]:
        rows = self.state.rows(
            "SELECT * FROM approval_requests WHERE company_id=? AND approval_id=?",
            (self.company_id, approval_id),
        )
        if not rows or rows[0]["action"] != action or rows[0]["status"] not in AgentSupervisor.EXECUTABLE_STATUSES:
            raise ValueError("A live {} proposal is required".format(action))
        require_live_approval(rows[0])
        return rows[0]

    def _prior_execution(self, operation_id: str, approval_id: str) -> Optional[Dict[str, Any]]:
        rows = self.state.rows(
            "SELECT * FROM mcp_operation_executions WHERE company_id=? AND operation_id=?",
            (self.company_id, operation_id),
        )
        if not rows:
            return None
        if rows[0]["approval_id"] != approval_id:
            raise ValueError("Operation idempotency conflict")
        return rows[0]

    def _record_execution(self, operation_id: str, approval_id: str, request: Mapping[str, Any], action: str, result: Dict[str, Any]) -> None:
        existing = self.state.rows(
            "SELECT operation_id FROM mcp_operation_executions WHERE company_id=? AND operation_id=?",
            (self.company_id, operation_id),
        )
        if existing:
            return
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO mcp_operation_executions(
                company_id,operation_id,approval_id,action,arguments_hash,result_json,executed_at)
                VALUES(?,?,?,?,?,?,?)""",
                (self.company_id, operation_id, approval_id, action, request["arguments_hash"], canonical_json(result), now_iso()),
            )

    def _session(self, call_id: str) -> Dict[str, Any]:
        rows = self.state.rows(
            "SELECT * FROM call_sessions WHERE company_id=? AND call_id=?", (self.company_id, call_id),
        )
        if not rows:
            raise ValueError("Call session not found")
        return rows[0]

    def _session_exact(self, row: Mapping[str, Any]) -> Dict[str, Any]:
        playbook = self.state.rows(
            "SELECT purpose FROM call_playbooks WHERE company_id=? AND playbook_id=?",
            (self.company_id, row["playbook_id"]),
        )[0]
        approvals = self.state.rows(
            """SELECT arguments_json FROM approval_requests WHERE company_id=?
            AND action='call.session.start' AND arguments_json LIKE ? ORDER BY requested_at DESC LIMIT 1""",
            (self.company_id, '%"call_id":"{}"%'.format(row["call_id"])),
        )
        if approvals:
            return json.loads(approvals[0]["arguments_json"])
        return {
            "operation_id": row["operation_id"], "call_id": row["call_id"], "direction": row["direction"],
            "from": row["from_address"], "to": row["to_address"], "playbook_id": row["playbook_id"],
            "voice_profile_id": row["voice_profile_id"], "recording": row["recording_state"] != "off",
            "person_id": row["person_id"], "deal_id": row["deal_id"], "case_key": row["case_key"],
            "purpose": playbook["purpose"],
            "outbound_control": "",
        }

    @staticmethod
    def _outcome_exact(row: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "operation_id": row["operation_id"], "call_id": row["call_id"],
            "call_revision": row["call_revision"], "transcript_revision": row["transcript_revision"],
            "summary": row["summary"], "person_id": row["person_id"], "deal_id": row["deal_id"],
            "extracted": _parse_json(row["extracted_json"], {}), "tasks": _parse_json(row["tasks_json"], []),
            "crm_operations": _parse_json(row["crm_operations_json"], []),
            "evidence_segment_ids": _parse_json(row["evidence_segment_ids_json"], []),
        }

    def _profile_locale(self, voice_profile_id: str) -> str:
        return self.state.rows(
            "SELECT locale FROM call_voice_profiles WHERE company_id=? AND voice_profile_id=?",
            (self.company_id, voice_profile_id),
        )[0]["locale"]

    def _transcript_revision(self, call_id: str) -> int:
        return int(self.state.rows(
            """SELECT COALESCE(MAX(transcript_revision),0) AS revision
            FROM call_transcript_segments WHERE company_id=? AND call_id=?""",
            (self.company_id, call_id),
        )[0]["revision"])

    @staticmethod
    def _due_at(value: str) -> datetime:
        if not value:
            return datetime.now(timezone.utc) + timedelta(days=1)
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    @staticmethod
    def _masked_address(value: str) -> str:
        digits = re.sub(r"\D", "", str(value or ""))
        return "••••{}".format(digits[-4:]) if digits else "configured endpoint"
