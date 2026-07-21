import hashlib
import re
from typing import Any, Dict


#: Countries that issue IBANs. A shape-only IBAN rule matched ordinary business
#: identifiers — purchase orders like ``PO2024ABCDEF123456`` and file numbers like
#: ``QC2025000123456`` were stored as ``[REDACTED_IBAN]``. Because message bodies
#: are redacted before they are persisted, that erased the very references the
#: mailbox is searched by, from the stored preview, the FTS index, and the
#: embeddings alike. Pairing the country code with the ISO 7064 check makes a
#: false positive a ~1-in-9700 event instead of a routine one.
IBAN_COUNTRIES = frozenset("""
AD AE AL AT AZ BA BE BG BH BR BY CH CR CY CZ DE DK DO EE EG ES FI FO FR GB GE GI
GL GR GT HR HU IE IL IQ IS IT JO KW KZ LB LC LI LT LU LV LY MC MD ME MK MR MT MU
NL NO PK PL PS PT QA RO RS SA SC SD SE SI SK SM ST SV TL TN TR UA VA VG XK
""".split())

_IBAN_CANDIDATE = re.compile(r"\b([A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]){11,30})\b")


def _iban_mod97(compact: str) -> int:
    rotated = compact[4:] + compact[:4]
    digits = "".join(
        str(ord(character) - 55) if character.isalpha() else character
        for character in rotated
    )
    return int(digits) % 97


def _redact_iban(match: "re.Match") -> str:
    """Replace only strings that are actually IBANs, not merely IBAN-shaped."""
    compact = match.group(1).replace(" ", "")
    if compact[:2] not in IBAN_COUNTRIES or not 15 <= len(compact) <= 34:
        return match.group(0)
    return "[REDACTED_IBAN]" if _iban_mod97(compact) == 1 else match.group(0)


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
    # IBAN: issuing country, check digits, and a body that satisfies ISO 7064.
    # The optional separator sits *before* each character so the match always ends
    # on an alphanumeric — the old rule swallowed the trailing space and welded
    # the redaction onto the next word.
    (_IBAN_CANDIDATE, _redact_iban),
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
        # Deliberately specific: a bare "key" would redact field_key, task_key,
        # case_key, and dedupe_key — the identifiers the audit trail is read by —
        # and a bare "auth" would redact "author".
        if any(token in lower for token in (
            "token", "secret", "password", "passphrase", "bank", "account_number",
            "api_key", "apikey", "credential", "authorization", "private_key",
        )):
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

