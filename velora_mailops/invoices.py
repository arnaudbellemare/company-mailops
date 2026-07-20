import re
from typing import Optional

from .database import StateStore
from .models import Classification, EmailMessage, InvoiceEvent, InvoiceState
from .rules import extract_invoice_number, fold


def extract_customer(value: str) -> str:
    patterns = [
        r"(?:pour|for|par|by)\s+([A-Za-zÀ-ÿ' -]{2,80})(?:\s*\(|!|$)",
        r"customer\s*[:#-]?\s*([A-Za-zÀ-ÿ' -]{2,80})",
    ]
    for pattern in patterns:
        match = re.search(pattern, value or "", re.I)
        if match:
            return re.sub(r"\s+", " ", match.group(1)).strip()
    return ""


def sender_domain(message: EmailMessage) -> str:
    address = str(getattr(message.sender, "address", "") or "")
    return address.split("@", 1)[1].strip().lower() if "@" in address else ""


def invoice_event(message: EmailMessage, classification: Classification) -> Optional[InvoiceEvent]:
    number = classification.extracted.get("invoice_number") or extract_invoice_number(message.subject)
    if not number or classification.invoice_state == InvoiceState.NONE:
        return None
    text = " ".join((message.subject, message.body_preview))
    state = classification.invoice_state
    lowered = fold(text)
    if state == InvoiceState.UNPAID and re.search(r"overdue|past due|en retard|echue|impayee", lowered):
        state = InvoiceState.OVERDUE
    # Invoice numbers are only unique per vendor, so two vendors can both send "1001".
    # When no customer can be extracted the sender domain stands in, which lets the
    # existing customer-mismatch guard flag the collision for review instead of letting
    # one vendor's "paid" silently overwrite another's overdue invoice.
    customer = extract_customer(message.subject) or sender_domain(message)
    return InvoiceEvent(
        key="square:{}".format(number),
        invoice_number=number,
        customer=customer,
        amount=InvoiceEvent.amount_from_text(message.body_preview),
        state=state,
        message_id=message.id,
        occurred_at=message.received_at,
    )


class InvoiceReconciler:
    def __init__(self, state: StateStore) -> None:
        self.state = state

    def process(self, message: EmailMessage, classification: Classification) -> InvoiceState:
        event = invoice_event(message, classification)
        if not event:
            return InvoiceState.NONE
        return self.state.upsert_invoice(event)
