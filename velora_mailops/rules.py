import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    Classification,
    EmailMessage,
    InvoiceState,
    Language,
    RequestType,
    Topic,
    WorkflowState,
)


TOPICS = {x.value: x for x in Topic}
WORKFLOW = {x.value: x for x in WorkflowState}
INVOICE_STATES = {x.value: x for x in InvoiceState}


def fold(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", (value or "").lower())
    return "".join(character for character in normalized if not unicodedata.combining(character))


def detect_language(value: str) -> Language:
    text = fold(value)
    french = sum(text.count(x) for x in ("bonjour", "merci", "veuillez", "facture", "locataire", "copropriete", "suivi"))
    english = sum(text.count(x) for x in ("hello", "thanks", "please", "invoice", "tenant", "follow-up", "received"))
    return Language.FRENCH if french > english else Language.ENGLISH


def extract_invoice_number(value: str) -> str:
    patterns = [
        r"(?:facture|invoice)\s*(?:n[º°o.]*)?\s*#?\s*([0-9]{2,12})",
        r"(?:facture|invoice)[^0-9]{0,40}\bn(?:[º°]|o)?[.]?\s*#?\s*([0-9]{2,12})",
    ]
    for pattern in patterns:
        match = re.search(pattern, fold(value), re.I)
        if match:
            return match.group(1)
    return ""


def extract_deposit_id(value: str) -> str:
    match = re.search(r"(?:identifiant|deposit|depot)\s*[:#-]?\s*([0-9]{3,16})", fold(value), re.I)
    return match.group(1) if match else ""


def extract_unit(value: str) -> str:
    patterns = [r"(?:unit|unite|apt|appartement)\s*#?\s*([0-9]{2,5})", r"#([0-9]{2,5})"]
    for pattern in patterns:
        match = re.search(pattern, fold(value), re.I)
        if match:
            return match.group(1)
    return ""


def infer_request_type(text: str) -> RequestType:
    value = fold(text)
    if re.search(r"safety|securite|danger|urgent|lockout|sans acces|fuite majeure", value):
        return RequestType.SAFETY
    if re.search(r"payment|paiement|facture|invoice|depot|deposit|interac|bank|banque", value):
        return RequestType.PAYMENT
    if re.search(r"notaire|notary|legal|avocat|attestation|vente", value):
        return RequestType.LEGAL
    if re.search(r"\b(?:tenant|locataire|lease|bail|fob|intercom|expedibox|colis|package)\b", value):
        return RequestType.TENANT
    if re.search(r"contractor|entrepreneur|soumission|quote|repair|reparation|technician|technicien", value):
        return RequestType.CONTRACTOR
    if re.search(r"board|conseil|budget|approval|approbation", value):
        return RequestType.BOARD
    if re.search(r"report|rapport|digest|recap", value):
        return RequestType.REPORT
    return RequestType.GENERAL


class RuleEngine:
    def __init__(self, config_path: str = "config/inbox-rules.json") -> None:
        self.config_path = Path(config_path)
        self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.rules = sorted(self.config.get("rules", []), key=lambda item: item.get("priority", 1000))

    def _matches(self, rule: Dict[str, Any], message: EmailMessage) -> Tuple[bool, List[str]]:
        sender = fold(message.sender.address)
        subject = fold(message.subject)
        reasons: List[str] = []
        from_values = [fold(x) for x in rule.get("from_contains", [])]
        if from_values:
            if not any(value in sender for value in from_values):
                return False, []
            reasons.append("sender matched")
        subject_values = [fold(x) for x in rule.get("subject_contains", [])]
        if subject_values:
            if not any(value in subject for value in subject_values):
                return False, []
            reasons.append("subject keyword matched")
        pattern = rule.get("subject_regex")
        if pattern:
            if not re.search(pattern, subject, re.I):
                return False, []
            reasons.append("subject pattern matched")
        return True, reasons

    def classify(self, message: EmailMessage) -> Classification:
        for rule in self.rules:
            matched, reasons = self._matches(rule, message)
            if not matched:
                continue
            topic = TOPICS[rule["topic"]]
            states = {WORKFLOW[x] for x in rule.get("workflow", [])}
            actionable = bool(rule.get("actionable", False))
            extracted = self.extract(message)
            invoice_state = INVOICE_STATES.get(rule.get("invoice_state", "none"), InvoiceState.NONE)
            key = self.task_key(
                rule["id"], message, extracted, str(rule.get("dedupe_key") or "")
            ) if actionable or invoice_state != InvoiceState.NONE else ""
            return Classification(
                topic=topic,
                workflow=states,
                request_type=infer_request_type(message.searchable_text),
                language=detect_language(message.searchable_text),
                confidence=0.99,
                rule_id=rule["id"],
                reasons=reasons,
                actionable=actionable,
                task_key=key,
                invoice_state=invoice_state,
                extracted=extracted,
            )
        return self._classify_human_or_unknown(message)

    def extract(self, message: EmailMessage) -> Dict[str, str]:
        text = " ".join((message.subject, message.body_preview))
        return {
            "invoice_number": extract_invoice_number(text),
            "deposit_id": extract_deposit_id(text),
            "unit": extract_unit(text),
        }

    def task_key(
        self, rule_id: str, message: EmailMessage, extracted: Dict[str, str],
        dedupe_key: str = "",
    ) -> str:
        if extracted.get("invoice_number"):
            return "square:{}".format(extracted["invoice_number"])
        if extracted.get("deposit_id"):
            return "upperbee-deposit:{}".format(extracted["deposit_id"])
        if dedupe_key:
            return "rule:{}".format(fold(dedupe_key))
        if message.conversation_id:
            return "outlook-conversation:{}".format(message.conversation_id)
        unit = extracted.get("unit") or "unknown"
        normalized_subject = re.sub(r"^(re|fw|fwd)\s*:\s*", "", fold(message.subject))[:80]
        return "mail:{}:{}:{}".format(unit, message.sender.address, normalized_subject)

    def _classify_human_or_unknown(self, message: EmailMessage) -> Classification:
        text = fold(message.searchable_text)
        sender = fold(message.sender.address)
        automated = bool(re.search(r"no-?reply|notification|postmaster|mailer-daemon|automated|system", sender))
        question = "?" in message.subject or "?" in message.body_preview
        request_signal = question or bool(re.search(
            r"please|svp|s'il vous plait|could you|pouvez-vous|need|besoin|follow-up|suivi|any update|confirmer|confirm|request|demande",
            text,
        ))
        request_type = infer_request_type(text)
        topic = self._topic_from_keywords(text, request_type)
        actionable = request_signal and not automated
        confidence = 0.82 if actionable else 0.62
        states = {WorkflowState.ACTION_NEEDED} if actionable else set()
        if confidence < 0.7:
            states.add(WorkflowState.NEEDS_REVIEW)
        extracted = self.extract(message)
        return Classification(
            topic=topic,
            workflow=states,
            request_type=request_type,
            language=detect_language(text),
            confidence=confidence,
            rule_id="human-request" if actionable else "fallback-review",
            reasons=["human request signal" if actionable else "no deterministic rule"],
            actionable=actionable,
            task_key=self.task_key("human-request", message, extracted) if actionable else "",
            extracted=extracted,
        )

    @staticmethod
    def _topic_from_keywords(text: str, request_type: RequestType) -> Topic:
        if request_type == RequestType.PAYMENT:
            return Topic.INVOICES if re.search(r"invoice|facture|receipt|recu", text) else Topic.FINANCE
        if request_type == RequestType.TENANT:
            return Topic.TENANTS
        if request_type == RequestType.CONTRACTOR or request_type == RequestType.SAFETY:
            return Topic.CONTRACTORS
        if request_type == RequestType.REPORT:
            return Topic.REPORTS
        if request_type == RequestType.LEGAL or request_type == RequestType.BOARD:
            return Topic.BUSINESS
        return Topic.BUSINESS
