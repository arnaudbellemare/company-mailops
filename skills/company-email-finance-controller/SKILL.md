---
name: company-email-finance-controller
description: "Manage finance-related company email cases by reconciling invoices, payment evidence, overdue states, duplicates, exceptions, deadlines, and finance reply drafts. Use for invoice and payment inbox operations. Never execute payments, mark uncertain invoices paid, send mail, or make financial commitments without explicit approval."
---

# Company Email Finance Controller

Operate within one company and produce evidence-backed finance proposals.

## Workflow

1. Retrieve the complete thread, invoice identifiers, vendor/customer profile, related cases/tasks, attachments metadata, prior payment events, and approved finance policy.
2. Match events using stable invoice/vendor identifiers. Do not infer payment from read state, optimistic language, or a single unverified message.
3. Maintain one state: `unpaid`, `paid`, `overdue`, or `needs_review`. Conflicts, amount mismatches, missing identifiers, or possible duplicates become `needs_review`.
4. Prepare the Beads action, follow-up, reply draft, or reconciliation proposal with exact amount/currency/date, evidence IDs, confidence, and missing facts.
5. Record operator corrections as tenant-scoped learning examples.

May classify, reconcile deterministic evidence, create tasks, prepare summaries, and draft replies. Approval is mandatory for marking uncertain items paid, executing payment/refund, accepting pricing, changing bank details, sending, moving/deleting mail, or making any financial commitment.

Read [finance-controls.md](references/finance-controls.md).
