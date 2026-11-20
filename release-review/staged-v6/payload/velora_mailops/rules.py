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
    if re.search(r"safety|securite|danger|urgent|lockout|sans acces|fuite majeure|no heat|pas de chauffage|sans chauffage|no water|pas d.eau|sans eau", value):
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


def _addresses(value: Any) -> List[str]:
    """Flatten recipients (objects with .address, dicts, JSON text, or 'a@x, b@y') to lowercase addresses."""
    out: List[str] = []
    if value is None:
        return out
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in "[{":
            try:
                return _addresses(json.loads(text))
            except ValueError:
                pass
        return [m.lower() for m in re.findall(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+", text)]
    if isinstance(value, dict):
        inner = value.get("emailAddress") if isinstance(value.get("emailAddress"), dict) else value
        addr = inner.get("address") or inner.get("email") or ""
        return [str(addr).lower()] if addr else out
    if isinstance(value, (list, tuple, set)):
        for item in value:
            out.extend(_addresses(item))
        return out
    addr = getattr(value, "address", None)
    return [str(addr).lower()] if addr else out


class RuleEngine:
    def __init__(self, config_path: str = "config/inbox-rules.json") -> None:
        self.config_path = Path(config_path)
        self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        # v4: own mail is matched on who it went to (counterparty) instead of the sender.
        self.own_domains = [fold(d).lstrip("@") for d in self.config.get("own_domains", ["gestionvelora.com"])]
        self.rules = sorted(self.config.get("rules", []), key=lambda item: item.get("priority", 1000))

    def _is_own(self, address: str) -> bool:
        address = fold(address)
        return any(address.endswith("@" + d) or address.endswith("." + d) for d in self.own_domains)

    def counterparties(self, message: EmailMessage) -> Tuple[List[str], str]:
        """Sender for inbound mail; external To/Cc recipients for own mail (falls back to sender).
        Display names are included next to addresses so name-based terms (e.g. a vendor name) can match."""
        sender = fold(message.sender.address)
        if not self._is_own(sender):
            return self._sender_parties(message), "sender"
        raw: List[str] = []
        for attr in ("recipients", "to_recipients", "cc_recipients", "to", "cc", "recipients_json"):
            raw.extend(_addresses(getattr(message, attr, None)))
        external = [fold(a) for a in dict.fromkeys(raw) if not self._is_own(a)]
        if not external:
            return self._sender_parties(message), "sender"
        names: List[str] = []
        for attr in ("recipients", "to_recipients", "cc_recipients"):
            for item in getattr(message, attr, None) or []:
                name = getattr(item, "name", "") or ""
                if name and not self._is_own(getattr(item, "address", "") or ""):
                    names.append(fold(name))
        return external + names, "recipient"

    @staticmethod
    def _sender_parties(message: EmailMessage) -> List[str]:
        parties = [fold(message.sender.address)]
        name = getattr(message.sender, "name", "") or ""
        if name:
            parties.append(fold(name))
        return parties

    def _matches(self, rule: Dict[str, Any], message: EmailMessage, sender_only: bool = False) -> Tuple[bool, List[str]]:
        """match_mode "all" (default, same as live rules.py): the counterparty group AND the subject group must match.
        match_mode "any" (dry-run OR semantics): at least one listed criterion must match."""
        parties, via = (self._sender_parties(message), "sender") if sender_only else self.counterparties(message)
        subject = fold(message.subject)
        mode = str(rule.get("match_mode") or "all").lower()
        if mode not in ("all", "any"):
            raise ValueError("rule {!r}: unknown match_mode {!r}".format(rule.get("id"), mode))
        checks: List[Tuple[bool, str]] = []
        from_values = [fold(x) for x in rule.get("from_contains") or []]
        if from_values:
            checks.append((any(v in p for v in from_values for p in parties), "{} matched".format(via)))
        # subject_contains and subject_regex form ONE subject group (either may satisfy it);
        # live rules never set both, so live behaviour is unchanged.
        subject_hits: List[str] = []
        subject_values = [fold(x) for x in rule.get("subject_contains") or []]
        if subject_values and any(v in subject for v in subject_values):
            subject_hits.append("subject keyword matched")
        pattern = rule.get("subject_regex")
        if pattern and re.search(fold(pattern), subject, re.I):
            subject_hits.append("subject pattern matched")
        if subject_values or pattern:
            checks.append((bool(subject_hits), ",".join(subject_hits)))
        if not checks:
            return (mode == "all"), []
        if mode == "any":
            hits = [r for ok, reason in checks if ok for r in reason.split(",") if r]
            return (bool(hits), hits) if hits else (False, [])
        if not all(ok for ok, _ in checks):
            return False, []
        return True, [r for _, reason in checks for r in reason.split(",") if r]

    def classify(self, message: EmailMessage) -> Classification:
        # v4b: try recipients first for own mail; if no rule matches, retry on the sender (lands in own-mail).
        passes = [False]
        if self.counterparties(message)[1] == "recipient":
            passes.append(True)
        for sender_only in passes:
            for rule in self.rules:
                matched, reasons = self._matches(rule, message, sender_only)
                if matched:
                    return self._build(rule, message, reasons)
        return self._classify_human_or_unknown(message)

    def _build(self, rule: Dict[str, Any], message: EmailMessage, reasons: List[str]) -> Classification:
        if True:
            # Required fields fail loudly (KeyError) with the rule id; optional ones default.
            if "id" not in rule or "topic" not in rule:
                raise KeyError("rule {!r} is missing required field {!r}".format(
                    rule.get("id"), "id" if "id" not in rule else "topic"))
            topic = TOPICS[rule["topic"]]
            states = {WORKFLOW[x] for x in rule.get("workflow") or []}
            actionable = bool(rule.get("actionable", False))
            extracted = self.extract(message)
            invoice_state = INVOICE_STATES[rule.get("invoice_state") or "none"]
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
