"""Deterministic conversation-level reply responsibility.

Outlook read state answers whether somebody opened one physical message. It is
never evidence that the company replied, that an external party owes a reply,
or that the underlying work is complete. This module reduces a case timeline
to that separate operational state.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Mapping, Optional

from .models import Classification, EmailMessage, ReplyState, RequestType


_NO_REPLY_PATTERNS = (
    r"\bno (?:reply|response) (?:is )?(?:needed|required|necessary)\b",
    r"\baucune r[ée]ponse (?:n['’]est )?(?:n[ée]cessaire|requise|attendue)\b",
    r"\bpas besoin de r[ée]pondre\b",
)
_FYI_PATTERNS = (
    r"\bfyi\b",
    r"\bfor (?:your )?information\b",
    r"\bpour (?:votre )?information\b",
    r"\b[àa] titre informatif\b",
)
_EXPECTATION_PATTERNS = (
    r"\?",
    r"\b(?:please|kindly) (?:confirm|send|provide|reply|respond|advise|share|update)\b",
    r"\b(?:can|could|would|will) you\b",
    r"\b(?:confirm|send|provide|reply|respond|let me know|keep me posted|please advise|update me)\b",
    r"\b(?:merci de|veuillez) (?:confirmer|envoyer|transmettre|r[ée]pondre|indiquer|pr[ée]ciser|fournir)\b",
    r"\b(?:pouvez|pourriez|voudriez)-vous\b",
    r"\b(?:confirmez|envoyez|transmettez|r[ée]pondez|tenez-moi au courant)\b",
    r"\bdans l['’]attente de\b",
)
_ACK_ONLY = re.compile(
    r"^(?:merci|merci beaucoup|thanks|thank you|re[çc]u|bien re[çc]u|received|"
    r"parfait|perfect|d['’]accord|ok|okay)[\s.!,-]*$",
    re.IGNORECASE,
)

_FOLLOW_UP_HOURS = {
    RequestType.SAFETY: 4,
    RequestType.PAYMENT: 24,
    RequestType.LEGAL: 24,
    RequestType.TENANT: 48,
    RequestType.CONTRACTOR: 72,
    RequestType.BOARD: 120,
    RequestType.REPORT: 168,
    RequestType.GENERAL: 48,
}


@dataclass(frozen=True)
class ReplyDecision:
    state: ReplyState
    legacy_status: str
    reason: str
    response_expected: bool = False
    expected_response: str = ""
    waiting_for: str = ""
    reply_due_at: str = ""
    follow_up_at: str = ""


def authored_text(message: EmailMessage) -> str:
    """Return only the newest authored portion, excluding quoted history."""

    value = message.body_text or message.body_preview or ""
    for marker in (
        r"<div[^>]+id=[\"']divRplyFwdMsg[\"']",
        r"<blockquote\b",
        r"<hr\b",
        r"-----\s*Original Message\s*-----",
        r"-----\s*Message d['’]origine\s*-----",
        r"(?:^|\n)\s*(?:From|De)\s*:\s*",
    ):
        match = re.search(marker, value, re.IGNORECASE)
        if match:
            value = value[:match.start()]
    value = re.sub(r"<br\s*/?>", "\n", value, flags=re.IGNORECASE)
    value = re.sub(r"<[^>]+>", " ", value)
    value = html.unescape(value)
    value = re.split(r"(?:^|\n)\s*--\s*(?:\n|$)", value, maxsplit=1)[0]
    return re.sub(r"\s+", " ", value).strip()


def response_expectation(message: EmailMessage) -> tuple[bool, str, str]:
    """Detect whether the newest outbound text asks for a real response."""

    text = authored_text(message)
    lowered = text.lower()
    if any(re.search(pattern, lowered, re.IGNORECASE) for pattern in _NO_REPLY_PATTERNS):
        return False, "", "The sender explicitly said that no reply is required."
    if _ACK_ONLY.fullmatch(text):
        return False, "", "The outbound message is an acknowledgement only."

    explicit = any(re.search(pattern, lowered, re.IGNORECASE) for pattern in _EXPECTATION_PATTERNS)
    fyi_only = any(re.search(pattern, lowered, re.IGNORECASE) for pattern in _FYI_PATTERNS)
    if not explicit or fyi_only and "?" not in text:
        reason = "The outbound message is informational." if fyi_only else "No explicit response request was detected."
        return False, "", reason

    sentences = re.split(r"(?<=[?.!])\s+|\n+", text)
    requested = next(
        (sentence.strip() for sentence in sentences if any(
            re.search(pattern, sentence, re.IGNORECASE) for pattern in _EXPECTATION_PATTERNS
        )),
        text,
    )
    return True, requested[:240], "The outbound message explicitly requests a response."


def _previous_state(previous: Optional[Mapping[str, Any]]) -> ReplyState:
    if not previous:
        return ReplyState.NO_REPLY_NEEDED
    raw = str(previous.get("reply_state") or "")
    try:
        return ReplyState(raw)
    except ValueError:
        return {
            "action_needed": ReplyState.NEEDS_REPLY,
            "waiting": ReplyState.WAITING_EXTERNAL,
            "done": ReplyState.RESOLVED,
        }.get(str(previous.get("status") or ""), ReplyState.NO_REPLY_NEEDED)


def _preserved(previous: Mapping[str, Any], state: ReplyState, reason: str) -> ReplyDecision:
    return ReplyDecision(
        state=state,
        legacy_status={
            ReplyState.NEEDS_REPLY: "action_needed",
            ReplyState.INTERNAL_ACTION: "action_needed",
            ReplyState.WAITING_EXTERNAL: "waiting",
            ReplyState.NEEDS_REVIEW: "action_needed",
            ReplyState.RESOLVED: "done",
        }.get(state, "reference"),
        reason=reason,
        response_expected=bool(previous.get("response_expected")),
        expected_response=str(previous.get("expected_response") or ""),
        waiting_for=str(previous.get("waiting_for") or ""),
        reply_due_at=str(previous.get("reply_due_at") or ""),
        follow_up_at=str(previous.get("follow_up_at") or ""),
    )


def decide_reply_state(
    message: EmailMessage,
    classification: Classification,
    previous: Optional[Mapping[str, Any]] = None,
    participant: str = "",
    reply_due_at: str = "",
) -> ReplyDecision:
    """Reduce one chronological event into a case reply state."""

    prior = _previous_state(previous)
    if prior == ReplyState.RESOLVED:
        return _preserved(previous or {}, prior, "A verified resolution remains authoritative.")

    if message.is_outbound:
        expected, requested, reason = response_expectation(message)
        if expected:
            follow_up = message.received_at + timedelta(
                hours=_FOLLOW_UP_HOURS.get(classification.request_type, 48)
            )
            return ReplyDecision(
                ReplyState.WAITING_EXTERNAL,
                "waiting",
                reason,
                response_expected=True,
                expected_response=requested,
                waiting_for=participant,
                follow_up_at=follow_up.isoformat(),
            )
        if prior in {ReplyState.NEEDS_REPLY, ReplyState.INTERNAL_ACTION, ReplyState.NEEDS_REVIEW}:
            return ReplyDecision(
                ReplyState.INTERNAL_ACTION,
                "action_needed",
                "A reply or acknowledgement was sent, but no resolution evidence exists.",
            )
        return ReplyDecision(ReplyState.NO_REPLY_NEEDED, "reference", reason)

    if classification.actionable:
        if classification.confidence < 0.70:
            return ReplyDecision(
                ReplyState.NEEDS_REVIEW,
                "action_needed",
                "The inbound message may require a reply, but classification confidence is below 70%.",
                reply_due_at=reply_due_at,
            )
        return ReplyDecision(
            ReplyState.NEEDS_REPLY,
            "action_needed",
            "The latest actionable inbound message requires company attention.",
            reply_due_at=reply_due_at,
        )

    if previous and prior in {
        ReplyState.WAITING_EXTERNAL,
        ReplyState.NEEDS_REPLY,
        ReplyState.INTERNAL_ACTION,
        ReplyState.NEEDS_REVIEW,
    }:
        return _preserved(
            previous,
            prior,
            "A non-actionable inbound acknowledgement does not change operational responsibility.",
        )
    return ReplyDecision(
        ReplyState.NO_REPLY_NEEDED,
        "reference",
        "The inbound message is informational and has no detected reply obligation.",
    )
