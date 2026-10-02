# Threat Model and Privacy Controls

## Protected assets

- Resident/co-owner identity and contact data
- Banking, payment, invoice, and account data
- Access codes, fobs, intercom, and building-security information
- Insurance, legal, notary, and ownership documents
- Microsoft Graph tokens and Outlook message identifiers

## Material threats and controls

| Threat | Control | Verification |
|---|---|---|
| Prompt or content injection in an email | Email text is treated as data; only deterministic rules and approved templates control actions | Fixture containing request-like text cannot enable external flags |
| Unapproved send or commitment | Runtime creates drafts only; sending is absent | Tests assert only draft records are created |
| Secret leakage to logs/tasks | Redaction plus hashed evidence; full bodies are not persisted | Privacy tests and secret scan |
| Duplicate tasks or invoices | Stable external/conversation/request keys and SQLite uniqueness | Replay/dedupe tests |
| Incorrect payment state | Invoice number, customer, amount, and event-time reconciliation; conflicting data becomes review | Invoice tests |
| Destructive mailbox cleanup | Shadow folder proposals; deletion not implemented | Folder tests and code review |
| Over-broad Outlook rules | Rules are disabled in shadow plan; explicit approval needed to provision | Rule-provision tests |
| Credential exposure | Client secret stays in macOS Keychain; short-lived Graph tokens are acquired in memory and never written to state/audit | Keychain lookup tests, secret scan, and operator checklist |
| Malicious or mislabeled attachment | Metadata-only sync; bounded on-demand fetch; byte-level MIME allowlist; HTML/SVG/script and mismatch rejection; 15 MB limit | Document preview security tests |
| Attachment bytes retained by browser infrastructure | Preview responses are same-origin, ticketed, `no-store`, `nosniff`, and excluded from the service-worker cache | Header and service-worker tests |
| OCR fact silently becomes business truth | Extraction stays proposed; every decision binds exact document/extraction revisions and selected value; changed content supersedes review | Citation, stale-revision, and review-audit tests |
| Preview ticket leaks through request logs | Query tickets are redacted before handler logging and expire after 90 seconds/eight reads | Ticket lifecycle and log-redaction tests |

## Incident response

1. Stop scheduled execution and revoke the Graph token.
2. Preserve the SQLite audit database and Beads history.
3. Identify mutations by audit action, rule version, and message ID.
4. Reverse categories or folder moves where applicable.
5. Review drafts; no automated send should exist.
6. Patch the rule/template, add a regression fixture, and rerun the full evaluation before restart.
