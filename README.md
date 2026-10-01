# Company MailOps

This workspace defines a universal, approval-first operating system for company email.
Gestion Velora and `info@gestionvelora.com` are the first tenant profile, not the product boundary.
It combines Outlook categories, deterministic rules, context-aware draft generation,
follow-up detection, invoice state tracking, and Beads (`br`) task management.

## Operating principle

Every operational email has two independent dimensions:

1. **Topic** — what the message concerns (`Tenants / Leasing`, `Invoices`, etc.).
2. **Workflow state** — what must happen next (`Action Needed`, `Waiting on Reply`,
   `Paid`, `Done`, etc.).

The system may classify, summarize, create tasks, and prepare drafts automatically.
Sending replies, deleting mail, accepting payments, and making legal/financial
commitments always require human approval.

## Documents

- `docs/enterprise-context.md` — company, role, buildings, voice, and decision boundaries.
- `docs/inbox-automation-spec.md` — rules, task lifecycle, invoice lifecycle, and folder policy.
- `docs/intelligence-layer.md` — relationships, cases, memory, feedback, playbooks, dashboard, and autonomy gates.
- `velora_mailops/autoresearch.py` — private read-only evaluation snapshots, paired experiments, and approval-gated candidate retention.
- `docs/universal-product-architecture.md` — multi-company product, agent, memory, governance, voice, and commercialization architecture.
- `docs/research-foundations.md` — Linear, open-source, published research, Loci, and Voice Commander design rationale.
- `docs/callops-voice-provider.md` — Voice Commander/Commander-1 CallOps, consented recordings, shared MCP, CRM and Beads outcomes.
- `docs/crm-client-operations.md` — universal MCP CRM connections, client stages, Beads follow-ups, appointments, voice commands, and local speech.
- `docs/crm-capability-contract.md` — provider-neutral CRM resources, tool risk, field mappings, pagination, deltas, webhooks, limits, unsupported operations, and live MCP discovery.
- `docs/company-os-approvals.md` — protected operations run only after Company OS reports a consumed human grant; `company-os-connect` setup; `approval-decide` no longer decides.
- `docs/company-os-records.md` — Company OS is the system of record for obligations, invoices, cases and deals: durable write-through outbox, `company-os-sync` (`--status`, `--backfill`).
- `docs/conversational-sales-mcp.md` — shared Codex/Claude sales resources and read/propose/approve/execute tools with exact approvals, pagination, evidence, fallbacks, and idempotency.
- `docs/ai-field-sales-roadmap.md` — Pipedrive-class sales capabilities redesigned for mobile, voice, Codex, Claude, approval-bound automation, and Beads delivery.
- `docs/sales-data-model.md` — canonical tenant-scoped people, organizations, pipelines, leads, deals, activities, communications, products, documents, projects, provider identities, migrations, and rollback.
- `docs/document-evidence-workspace.md` — Outlook/CRM document identity, secure previews, local cited extraction, exact review, and Extend UI adaptation.
- `docs/funding-radar.md` — daily read-only radar over Québec/Canada/Montréal public funding, tenders (SEAO, CanadaBuys), programs, tax credits, and events, scored against the company profile; `funding-ask` answers "what can we apply for today?".
- `docs/obligations-ledger.md` — the obligations ledger (payments, documents owed, renewals, decisions, applications, statutory dates) with owner, evidence, and consequence, and the daily at-risk brief that drives what the operator chases.
- `docs/verification-pack.md` — monthly board verification pack (deposits, condo fees, UpperBee, insurance/claims, maintenance, budget) with a numbered evidence index, receipts, and the AGA annual roll-up.
- `skills/` — reusable Operations Manager, Finance Controller, Maintenance Dispatcher, Field Sales, Funding Radar, and Obligations Ledger agent contracts.
- `templates/reply-playbook.md` — reusable French and English response patterns.
- `.beads/` — executable implementation and operations backlog managed with `br`.

## Daily target state

- Inbox contains newly arrived mail and active human requests.
- Automated reports and social notifications are categorized without becoming tasks.
- Every actionable request has a Beads issue with an Outlook source link.
- Every drafted reply is grounded in the thread, enterprise context, and template library.
- Every recommendation exposes its source precedents, missing facts, approval reasons, and confidence gate.
- Invoice messages carry an explicit payment state; paid and unpaid are never inferred
  solely from read/unread status.
- Completed items are archived only under an approved retention rule; nothing is
  permanently deleted automatically.

## Runtime

The repository now includes a dependency-free Python 3.9+ implementation in
`velora_mailops/`. Its default mode reads fixtures or Microsoft Graph and emits proposals;
each reversible write capability requires an explicit CLI flag. Email sending and permanent
deletion are intentionally absent.

Quick verification:

```bash
PYTHONPATH=. python3 -m unittest discover -s tests -v
PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db evaluate
PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db shadow-rules
```

See `docs/operator-runbook.md` for staged production activation.

For a new company, use the cross-platform one-command installer and onboarding
workflow in [`docs/portable-installation.md`](docs/portable-installation.md). It
creates a per-tenant runtime, registers the same MCP server and skills in Codex and
Claude, supports Gmail/Google Calendar and Outlook/Outlook Calendar delegated OAuth,
connects Twilio behind exact approvals, and includes health, backup, upgrade, and safe
uninstall commands.

The local Kanban dashboard for email Beads tasks is available at
`http://127.0.0.1:8765` when `com.gestionvelora.mailops.kanban` is running.

For continuous macOS shadow operation, `scripts/run_mailops.sh` supplies the non-secret
tenant/client configuration, retrieves the client secret from Keychain through the runtime,
and is invoked by the read-only `config/launchd/` jobs. No scheduled job enables mailbox
writes. Review seven days with `shadow-review` before activating capabilities individually.
