import hashlib
import re
from typing import Any, Dict


# Order matters: the separated payment-card and government-id forms must be tried
# before the phone and bare-digit-run patterns, which would otherwise consume part
# of them and leave the remainder in cleartext.
SENSITIVE_PATTERNS = [
    # Secrets first — they are the only values that must never survive anywhere.
    (
        re.compile(
            r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|sk-[A-Za-z0-9_\-]{16,}"
            r"|xox[baprs]-[A-Za-z0-9\-]{10,}|eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-.]+)"
        ),
        "[REDACTED_SECRET]",
    ),
    (re.compile(r"\bBearer\s+[A-Za-z0-9_\-.=]{16,}", re.I), "[REDACTED_SECRET]"),
    # IBAN: two letters, two check digits, then the country-specific body.
    (re.compile(r"\b[A-Z]{2}\d{2}[ ]?(?:[A-Z0-9][ ]?){10,30}\b"), "[REDACTED_IBAN]"),
    # Payment cards written in separated groups (13-19 digits total).
    (re.compile(r"\b\d{4}(?:[ -]\d{4}){2,4}\b"), "[REDACTED_ACCOUNT]"),
    # Government ids written as separated triplets (e.g. Canadian SIN) or a US SSN.
    (re.compile(r"\b\d{3}[ -]\d{3}[ -]\d{3}\b"), "[REDACTED_ID]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[REDACTED_ID]"),
    (re.compile(r"\b\d{8,19}\b"), "[REDACTED_ACCOUNT]"),
    (re.compile(r"\b(?:code|otp|nip|pin)\s*[:#-]?\s*[A-Z0-9]{4,10}\b", re.I), "[REDACTED_CODE]"),
    (re.compile(r"\b\d{3}-\d{3}-\d{4}\b"), "[REDACTED_PHONE]"),
    (re.compile(r"\b[A-Z]\d[A-Z][ -]?\d[A-Z]\d\b", re.I), "[REDACTED_POSTAL]"),
]


def redact(value: str) -> str:
    result = value or ""
    for pattern, replacement in SENSITIVE_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def sensitive_fingerprint(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def _sanitize_item(item: Any) -> Any:
    """Redact a value of any shape, including inside lists and nested lists."""
    if isinstance(item, str):
        return redact(item)
    if isinstance(item, dict):
        return sanitize_audit_payload(item)
    if isinstance(item, (list, tuple)):
        return [_sanitize_item(entry) for entry in item]
    return item


def sanitize_audit_payload(value: Dict[str, Any]) -> Dict[str, Any]:
    sanitized: Dict[str, Any] = {}
    for key, item in value.items():
        lower = key.lower()
        if any(token in lower for token in ("token", "secret", "password", "bank", "account_number")):
            sanitized[key] = "[REDACTED]"
        else:
            # Lists previously fell through unredacted, so a secret nested in a list
            # value was stored verbatim while the same value under a dict key was not.
            sanitized[key] = _sanitize_item(item)
    return sanitized


def contains_prohibited_template_fact(value: str) -> bool:
    text = value or ""
    return any(
        pattern.search(text)
        for pattern in (
            re.compile(r"\b\d{8,19}\b"),
            re.compile(r"\b(?:code|otp|nip|pin)\s*[:#-]", re.I),
            re.compile(r"\b\d+(?:[.,]\d{2})?\s*\$"),
            re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
        )
    )

