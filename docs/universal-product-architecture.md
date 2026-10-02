# Universal Company Email Operating System

## Product thesis

MailOps is a company partner for email work, not a generic auto-replier. It turns Inbox and Sent correspondence into tenant-scoped company memory, cases, Beads work, reviewable agent proposals, and measurable routines. Gestion Velora is the first company profile; property-management behavior belongs in its playbooks and configuration rather than in the platform core.

## Six planes

1. **Connectors** — Outlook first; Gmail and standards-based connectors can implement the same message/thread contract.
2. **Company memory** — a Loci-compatible evidence graph containing people, organizations, assets/projects, policies, approved playbooks, prior cases, and Sent voice/style precedents.
3. **Case and task operations** — Linear-style triage (`accept`, `merge`, `duplicate`, `snooze`, `decline`, `review`) and one Beads case task per real-world request.
4. **Agent skills** — reusable Operations Manager, Finance Controller, and Maintenance Dispatcher contracts. Vertical-specific behavior is installed as company playbooks.
5. **Governance** — company/role scope, budgets, confidence gates, revision-bound approvals, audit history, and performance measurement.
6. **Voice** — Parakeet transcription, Commander-1 cleanup, deterministic MailOps intents, and review cards. Clacky handles ambiguous research; protected actions remain confirmed.
7. **Client operations** — MCP CRM adapters, step-by-step sales/service journeys, Beads callbacks and visits, appointment proposals, due reminders, and local spoken briefs.

## Learning ladder

1. Retrieve the right company evidence from Inbox, Sent, policies, directory, and resolved cases.
2. Record explicit approvals and corrections as structured examples.
3. Promote repeated corrections into visible rule or playbook candidates.
4. Learn a company-specific writing profile separately from facts and policy.
5. Offer optional tenant-only fine-tuning after sufficient approved examples and explicit consent.

There is no cross-company model training or evidence retrieval. Companies can export and delete their messages, memory, rules, learning signals, and derived profiles.

## Protected actions

Sending, moving/archive/deletion, payments, bank-detail changes, prices, schedules promised externally, legal/financial commitments, and sensitive assignments require human approval. Approvals bind to a revision and hash of exact arguments; changed arguments require a new approval. Every proposal and outcome carries evidence provenance.

## Commercial shape

- **Core**: connectors, case inbox, Beads/other task adapters, dashboard, approvals, audit, and analytics.
- **CRM interoperability**: explicit MCP stdio registrations with Keychain/environment secret references and revision-bound writes; no CRM vendor is part of the platform core.
- **Company setup**: directory, role map, policies, retention, language, voice/style profile, and initial playbooks.
- **Agent packs**: reusable horizontal roles plus industry packs such as property operations, professional services, trades, or customer operations.
- **Deployment**: isolated company database and encrypted memory by default; self-hosted or managed single-tenant options for regulated customers.
- **Value metrics**: response time, missed actions, overdue follow-ups, duplicate tasks, classification accuracy, draft approval/edit rate, and protected-action exceptions.

## Product stages

1. Read-only evidence and shadow classification.
2. Categories and Beads tasks at validated confidence thresholds.
3. Review-only drafts grounded in company evidence.
4. Approved routines and role routing.
5. Selective higher autonomy for reversible actions only; protected actions never become silent.

Implementation and research rationale are documented in [research-foundations.md](research-foundations.md).
