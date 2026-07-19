import hashlib
import re
from typing import Any, Dict


SENSITIVE_PATTERNS = [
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


def sanitize_audit_payload(value: Dict[str, Any]) -> Dict[str, Any]:
    sanitized: Dict[str, Any] = {}
    for key, item in value.items():
        lower = key.lower()
        if any(token in lower for token in ("token", "secret", "password", "bank", "account_number")):
            sanitized[key] = "[REDACTED]"
        elif isinstance(item, str):
            sanitized[key] = redact(item)
        elif isinstance(item, dict):
            sanitized[key] = sanitize_audit_payload(item)
        else:
            sanitized[key] = item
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

