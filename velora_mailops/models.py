from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Set


class Topic(str, Enum):
    TENANTS = "Tenants / Leasing"
    CONTRACTORS = "Contractors / Maintenance"
    FINANCE = "Finance / Payments"
    INVOICES = "Invoices"
    BUSINESS = "Business / Partnerships"
    REPORTS = "Reports"
    SOCIAL = "Social"


class WorkflowState(str, Enum):
    ACTION_NEEDED = "Action Needed"
    WAITING = "Waiting on Reply"
    DRAFT_READY = "Draft Ready"
    TASK_CREATED = "Task Created"
    NEEDS_REVIEW = "Needs Review"
    UNPAID = "Unpaid"
    PAID = "Paid"
    OVERDUE = "Overdue"
    DONE = "Done"


class ReplyState(str, Enum):
    """Conversation responsibility, independent from Outlook read/unread state."""

    NEEDS_REPLY = "needs_reply"
    INTERNAL_ACTION = "internal_action"
    WAITING_EXTERNAL = "waiting_external"
    NO_REPLY_NEEDED = "no_reply_needed"
    RESOLVED = "resolved"
    NEEDS_REVIEW = "needs_review"


class InvoiceState(str, Enum):
    NONE = "none"
    UNPAID = "unpaid"
    PAID = "paid"
    OVERDUE = "overdue"
    NEEDS_REVIEW = "needs_review"


class Language(str, Enum):
    FRENCH = "fr"
    ENGLISH = "en"


class RequestType(str, Enum):
    SAFETY = "safety"
    PAYMENT = "payment"
    LEGAL = "legal"
    TENANT = "tenant"
    CONTRACTOR = "contractor"
    BOARD = "board"
    REPORT = "report"
    GENERAL = "general"


PAYMENT_STATES: Set[WorkflowState] = {
    WorkflowState.UNPAID,
    WorkflowState.PAID,
    WorkflowState.OVERDUE,
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    if not value:
        return utc_now()
    text = str(value).replace("Z", "+00:00")
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalized_text(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().lower())


@dataclass(frozen=True)
class EmailAddress:
    address: str
    name: str = ""

    @classmethod
    def from_graph(cls, value: Any) -> "EmailAddress":
        if isinstance(value, str):
            return cls(value.lower())
        if not isinstance(value, dict):
            return cls("")
        item = value.get("emailAddress", value)
        return cls(str(item.get("address", "")).lower(), str(item.get("name", "")))


@dataclass
class EmailMessage:
    id: str
    subject: str
    sender: EmailAddress
    received_at: datetime
    body_preview: str = ""
    body_text: str = ""
    conversation_id: str = ""
    internet_message_id: str = ""
    categories: List[str] = field(default_factory=list)
    web_link: str = ""
    recipients: List[EmailAddress] = field(default_factory=list)
    is_read: bool = False
    has_attachments: bool = False
    source_folder: str = "inbox"

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("Email message id is required")
        if self.received_at.tzinfo is None:
            self.received_at = self.received_at.replace(tzinfo=timezone.utc)
        self.categories = list(dict.fromkeys(self.categories))

    @classmethod
    def from_graph(cls, value: Dict[str, Any]) -> "EmailMessage":
        body = value.get("body") or {}
        content = body.get("content", "") if isinstance(body, dict) else ""
        sender = value.get("sender") or value.get("from") or {}
        return cls(
            id=str(value.get("id", "")),
            subject=str(value.get("subject", "")),
            sender=EmailAddress.from_graph(sender),
            received_at=parse_datetime(value.get("receivedDateTime") or value.get("sentDateTime")),
            body_preview=str(value.get("bodyPreview", "")),
            body_text=str(content),
            conversation_id=str(value.get("conversationId", "")),
            internet_message_id=str(value.get("internetMessageId", "")),
            categories=list(value.get("categories") or []),
            web_link=str(value.get("webLink") or value.get("display_url") or ""),
            recipients=[EmailAddress.from_graph(x) for x in value.get("toRecipients", [])],
            is_read=bool(value.get("isRead", False)),
            has_attachments=bool(value.get("hasAttachments", False)),
            source_folder=str(value.get("_mailops_folder") or "inbox").lower(),
        )

    @property
    def is_outbound(self) -> bool:
        return self.source_folder in ("sentitems", "sent items", "sent")

    @property
    def searchable_text(self) -> str:
        return normalized_text(" ".join((self.subject, self.body_preview, self.body_text[:4000])))

    @property
    def body_hash(self) -> str:
        value = normalized_text(self.body_text or self.body_preview)
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @property
    def stable_identity(self) -> str:
        return self.internet_message_id or self.id


@dataclass
class MessageSyncPage:
    """One provider synchronization page.

    ``next_cursor`` is deliberately opaque to MailOps.  Outlook returns a
    delta URL while Gmail returns a history id; the sync service stores and
    replays either value without trying to interpret it.  Removed messages
    are tombstones, not instructions to erase local evidence.
    """

    messages: List[EmailMessage] = field(default_factory=list)
    removed_ids: List[str] = field(default_factory=list)
    next_cursor: str = ""
    has_more: bool = False
    folder: str = ""
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "messages": len(self.messages),
            "removed_ids": list(self.removed_ids),
            "next_cursor_fingerprint": hashlib.sha256(self.next_cursor.encode("utf-8")).hexdigest()[:16] if self.next_cursor else "",
            "has_more": self.has_more,
            "folder": self.folder,
            "warnings": list(self.warnings),
        }


@dataclass
class Classification:
    topic: Topic
    workflow: Set[WorkflowState]
    request_type: RequestType
    language: Language
    confidence: float
    rule_id: str
    reasons: List[str] = field(default_factory=list)
    actionable: bool = False
    task_key: str = ""
    invoice_state: InvoiceState = InvoiceState.NONE
    extracted: Dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        payment = self.workflow.intersection(PAYMENT_STATES)
        if len(payment) > 1:
            raise ValueError("Paid, Unpaid, and Overdue are mutually exclusive")
        if not 0 <= self.confidence <= 1:
            raise ValueError("Classification confidence must be between 0 and 1")
        if self.actionable and WorkflowState.ACTION_NEEDED not in self.workflow:
            self.workflow.add(WorkflowState.ACTION_NEEDED)

    @property
    def desired_categories(self) -> List[str]:
        ordered = [self.topic.value]
        ordered.extend(sorted(x.value for x in self.workflow))
        return list(dict.fromkeys(ordered))


@dataclass
class TaskCandidate:
    dedupe_key: str
    title: str
    description: str
    priority: int
    due_at: datetime
    labels: List[str]
    external_ref: str
    message_id: str
    status: str = "open"


@dataclass
class InvoiceEvent:
    key: str
    invoice_number: str
    customer: str
    amount: Optional[Decimal]
    state: InvoiceState
    message_id: str
    occurred_at: datetime

    @classmethod
    def amount_from_text(cls, text: str) -> Optional[Decimal]:
        value = text or ""
        # The trailing-dollar form is the local convention ("1 234,50 $"). Its cents
        # group must be optional and comma grouping allowed, or "12 000 $" and
        # "12,000$" are read as no amount at all.
        matches = re.findall(
            r"(?:\$\s*([0-9][0-9\s.,]*[0-9])"
            r"|((?:[0-9]{1,3}(?:[ .,][0-9]{3})+|[0-9]+)(?:[.,][0-9]{2})?)\s*\$)",
            value,
        )
        if not matches:
            return None
        before, after = matches[-1]
        raw = (before or after).replace(" ", "").replace("\u00a0", "")  # NBSP is common in mailed amounts
        try:
            return Decimal(cls._normalize_separators(raw))
        except InvalidOperation:
            return None

    @staticmethod
    def _normalize_separators(raw: str) -> str:
        """Resolve ',' and '.' groupings into a single decimal point.

        A separator followed by exactly three digits is a thousands grouping, so
        "$12,000" is twelve thousand rather than twelve. When both separators are
        present the right-most one is the decimal point, which covers both
        "1,234.56" and the European "1.234,56".
        """
        has_comma = "," in raw
        has_dot = "." in raw
        if has_comma and has_dot:
            decimal_sep = "," if raw.rfind(",") > raw.rfind(".") else "."
            thousands_sep = "." if decimal_sep == "," else ","
            return raw.replace(thousands_sep, "").replace(decimal_sep, ".")
        if not has_comma and not has_dot:
            return raw
        separator = "," if has_comma else "."
        if raw.count(separator) > 1:
            return raw.replace(separator, "")
        if len(raw.split(separator)[1]) == 3:
            return raw.replace(separator, "")
        return raw.replace(separator, ".")


@dataclass
class DraftProposal:
    message_id: str
    template_id: str
    language: Language
    body: str
    reviewer_note: str
    assumptions: List[str] = field(default_factory=list)


@dataclass
class MutationProposal:
    action: str
    message_id: str
    before: Dict[str, Any]
    after: Dict[str, Any]
    reason: str
    reversible: bool = True

    def to_json(self) -> str:
        return json.dumps(self.__dict__, sort_keys=True, default=str)


def merge_categories(existing: Iterable[str], desired: Iterable[str]) -> List[str]:
    topics = {x.value for x in Topic}
    workflow = {x.value for x in WorkflowState}
    result = [x for x in existing if x not in topics and x not in workflow]
    result.extend(desired)
    return list(dict.fromkeys(result))
