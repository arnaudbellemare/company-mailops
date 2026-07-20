# Gestion Velora Mail Operations Architecture

```text
Microsoft Graph / fixture mailbox
             |
             v
  chronological ingestion
             |
             v
 ordered deterministic rules ---> low confidence -> Needs Review
             |
             +----> SQLite state + redacted audit log
             +----> invoice reconciler
             +----> Beads task upsert/dedupe
             +----> context-aware reply draft proposal
             +----> category and folder mutation proposals
             |
             v
       operator approval gates
             |
             +----> Outlook categories / drafts / approved rules
             +----> Beads status and follow-up synchronization
```

## Runtime choices

- Python 3.9+ standard library only; no dependency download is required.
- SQLite provides idempotency, reconciliation state, audit history, and reporting.
- Microsoft Graph is the live adapter; a fixture adapter exercises identical behavior locally.
- `br` is called as a subprocess only when task creation is explicitly enabled.
- Rule provisioning produces disabled rules by default. Applying rules requires an explicit
  approval argument and a Graph token with the appropriate delegated permissions.

## Safety contract

- Default CLI execution is shadow/read/propose mode.
- Categories, Beads tasks, and Outlook drafts each require separate flags.
- There is no send-email method in the automation engine.
- Folder moves are proposals only in the initial release.
- Permanent deletion is not implemented.

