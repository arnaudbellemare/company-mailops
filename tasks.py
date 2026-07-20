import re
from datetime import datetime, timedelta, timezone
from typing import Dict

from .models import Classification, EmailMessage, RequestType, TaskCandidate
from .privacy import redact


SLA_HOURS: Dict[RequestType, int] = {
    RequestType.SAFETY: 1,
    RequestType.PAYMENT: 4,
    RequestType.LEGAL: 4,
    RequestType.TENANT: 8,
    RequestType.CONTRACTOR: 8,
    RequestType.BOARD: 8,
    RequestType.REPORT: 24,
    RequestType.GENERAL: 8,
}


def due_date(message: EmailMessage, classification: Classification) -> datetime:
    text = message.searchable_text
    fallback = message.received_at + timedelta(hours=SLA_HOURS[classification.request_type])
    iso = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", text)
    if iso:
        try:
            parsed = datetime.fromisoformat(iso.group(1)).replace(tzinfo=timezone.utc)
        except ValueError:
            return fallback
        if message.received_at.date() <= parsed.date() <= (message.received_at + timedelta(days=730)).date():
            # A bare date parses to midnight, which for a same-day deadline is already
            # in the past — the task would be created overdue and remind immediately.
            # Read a bare date as the end of that day, never earlier than receipt.
            return max(parsed + timedelta(hours=23, minutes=59), message.received_at)
    return fallback


def priority(classification: Classification) -> int:
    if classification.request_type == RequestType.SAFETY:
        return 0
    if classification.request_type in (RequestType.PAYMENT, RequestType.LEGAL):
        return 1
    return 2


def build_task_candidate(message: EmailMessage, classification: Classification) -> TaskCandidate:
    subject = re.sub(r"^(re|fw|fwd)\s*:\s*", "", message.subject, flags=re.I).strip()
    description = (
        "Source email: {subject}\n"
        "Sender: {sender}\n"
        "Received: {received}\n"
        "Topic: {topic}\n"
        "Rule: {rule} ({confidence:.0%})\n\n"
        "Request summary: {preview}\n\n"
        "Next action: Review the source thread, verify missing facts, and prepare the approved response or operational action.\n\n"
        "## Acceptance Criteria\n\n"
        "- Resolution evidence is recorded and the email/task workflow states agree."
    ).format(
        subject=redact(subject),
        sender=message.sender.address,
        received=message.received_at.isoformat(),
        topic=classification.topic.value,
        rule=classification.rule_id,
        confidence=classification.confidence,
        preview=redact(message.body_preview[:600]),
    )
    return TaskCandidate(
        dedupe_key=classification.task_key,
        title=redact(subject or "Review email request"),
        description=description,
        priority=priority(classification),
        due_at=due_date(message, classification),
        labels=["email", classification.topic.name.lower(), classification.request_type.value],
        external_ref="outlook:{}".format(message.id),
        message_id=message.id,
    )

