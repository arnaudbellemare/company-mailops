---
name: company-obligations-ledger
description: "Company OS obligations ledger and daily at-risk brief: every dated commitment (payments, instalments, documents owed, renewals, insurance and certificate expiries, board decisions, contractor return dates, funding applications, statutory dates) with owner, counterparty, evidence, and consequence. Use when the user asks what is due, overdue, at risk, waiting on someone, or what to chase today; to record a commitment or promise; to close one with proof; or to import a list of obligations. Read-only against the outside world: it never pays, sends, or promises."
---

# Company Obligations Ledger

Be the chat interface to the company's obligations ledger. The user says what they
owe or are owed and when; you keep the ledger honest and tell them each day what is
breached, due, waiting, or unproven.

## Resolve the runtime

Use the active repository when it contains `velora_mailops`; otherwise use the
`company-mailops-sales` MCP installed by the portable onboarding flow.

## Source of truth

- The ledger (`obligations` table) holds real commitments entered by the operator,
  imported from a file, or derived by `obligations-sync` from MailOps invoice states
  and funding decisions. Case deadlines are triage SLAs, not promises: they appear only
  as **signals** in the brief and are never imported.
- Every obligation has an owner, a counterparty, a due date, a consequence, and evidence.
  **Satisfied requires evidence** (receipt, message, document, photo). Never close one on
  the user's word alone; ask what the proof is and record it.
- Risk is computed, not typed: breached (past due), critical (≤2 days), high (≤7 days),
  waiting past promise, watch (≤30 days), later.

## Default chat loop

1. "What's at risk / what do I chase today?" → `obligations_brief` (MCP) or
   `obligations-brief --format text` (CLI). Present breached first, then due in 2 days,
   due this week, waiting past promise; give amounts and consequences; then the signals.
2. "We owe X by Y" / "Vendor promised Z on Monday" → `obligations_upsert` with the
   user's name as `by`; capture kind, due date, counterparty, amount, consequence,
   `waiting_on` and `promised_at` when someone else must act first.
3. "That's paid / done" → ask for the evidence, then `obligations_upsert` with
   `status: satisfied` and `evidence: [...]`. If a recurrence exists, the next
   occurrence is created automatically; say so.
4. Never pay, send a reminder, or promise a date from this skill; hand the user the
   counterparty and the thread and stop. Reminders go through the email approval flow.

For commands and payloads, read [commands.md](references/commands.md).
