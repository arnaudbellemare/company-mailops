# AI field-sales operating system roadmap

## Mission

Build a vendor-neutral sales operating system that lets a salesperson manage the
day from Codex, Claude Code, mobile, or voice while travelling. The system should
read company context, recommend the next action, update CRM and Beads state,
prepare communications, and preserve an auditable human approval boundary for
external or consequential actions.

The objective is not to reproduce every Pipedrive screen. MailOps remains the AI
and workflow layer; configured CRM, telephony, calendar, document, and signature
providers remain systems of record where appropriate.

## Definition of done

A salesperson can ask, in French or English:

- "What should I do next?"
- "Brief me on this client before I arrive."
- "Record the visit and schedule the follow-up."
- "Move this opportunity to proposal and prepare the quote."
- "Draft the reply, update the CRM, and remind me if they do not answer."

MailOps resolves the correct company, client, deal, case, email thread, and Beads
work; shows the evidence it used; prepares a reviewable plan; executes authorized
reversible steps; requests exact approval for protected changes; and leaves CRM,
calendar, email, documents, and tasks in a reconciled state.

## Product boundaries

- Company data, learned style, retrieval evidence, and evaluations remain isolated
  by tenant.
- CRM reads can be automatic. CRM writes are revision-bound until a company grants
  a narrower reversible-action policy.
- Sending, calling, recording, appointments with attendees, prices, discounts,
  contracts, payment actions, legal commitments, and promised dates remain
  reviewable.
- No provider is required in the platform core. Pipedrive is the first certification
  target; HubSpot and generic MCP CRM servers use the same capability contract.
- Mobile operation must tolerate poor connectivity and must not expose secrets or
  cross-company data in local caches.

## Recommended execution sequence

| Phase | Outcome | Workstreams | Exit gate |
|---|---|---|---|
| 0 | Stable contracts | Core sales model and connector runtime | Round-trip fixtures pass for two CRM adapters; writes remain approval-bound |
| 1 | Conversational control | Codex and Claude command surface | The same 20 commands produce equivalent plans and audit records in both clients |
| 2 | Road-ready workflow | Mobile and voice copilot | A representative field day works on phone-sized UI, including offline capture and recovery |
| 3 | Sales execution | Pipeline, lead capture, communications, calendar, and phone | Lead-to-follow-up and inbound-call journeys pass end to end without duplicate activities |
| 4 | Closing and delivery | Products, proposals, signatures, and project handoff | A won deal becomes a delivery project with retained evidence and no lost commitments |
| 5 | Commercial readiness | Forecasting, administration, evaluation, and staged launch | Pilot targets pass and protected-action exceptions remain zero |

## Workstreams

### 1. Core sales model and connector runtime

Define tenant-scoped people, organizations, leads, deals, pipelines, stages,
products, activities, communications, documents, projects, and external references.
Add provider capability discovery, deterministic identity resolution, two-way delta
sync, conflict reconciliation, idempotency, and an append-only audit trail.

### 2. Codex and Claude conversational control plane

Expose the same read, propose, approve, and execute contracts to Codex and Claude.
Add vendor-neutral resources and tools, synchronized skills, plan previews, exact
approval payloads, capability-aware fallbacks, and conversational status reporting.

### 3. Mobile and voice field copilot

Ship a responsive installable web experience for Today, Clients, Route, Capture,
Approvals, and Waiting. Add bilingual voice capture, entity confirmation, client
briefs, offline notes and visit outcomes, photo/document evidence, and automatic
sync recovery.

### 4. Pipeline, lead generation, and sales automation

Provide configurable pipelines, ownership, deal values, probabilities, required
fields, lead qualification, routing, web forms, chat intake, prospecting-provider
imports, sequences, inactivity follow-ups, and visible automation simulation.

### 5. Communications, calendar, and phone agents

Link Inbox and Sent threads to contacts and deals, support evidence-grounded drafts,
templates, scheduling links, calendar reconciliation, and consent-aware engagement
tracking. Add a telephony abstraction and configurable receptionist, sales, leasing,
and service agents with human transfer and post-call task creation.

### 6. Products, proposals, signatures, and delivery

Add provider-neutral catalog and pricing records, approval-aware quotes, document
templates, open tracking, e-signature connectors, and a won-deal handoff that creates
Beads projects with milestones, dependencies, owners, checklists, and client reports.

### 7. Forecasting, administration, and commercial platform

Add weighted forecasts, targets, conversion and activity reports, AI stall detection,
custom dashboards, exports, RBAC, SSO, provisioning, retention, security monitoring,
connector catalog, health checks, usage metering, and tenant lifecycle operations.

### 8. Evaluation, pilot, and staged launch

Freeze private Inbox, Sent, CRM, call, and field-work fixtures; establish current
baselines; test cross-client parity, offline recovery, deduplication, retrieval,
forecast accuracy, and approval safety; then run a field pilot before staged rollout.

## Verification gates

| Gate | Pass criterion |
|---|---|
| Tenant isolation | Zero cross-company records in adversarial connector, retrieval, cache, and export tests |
| Idempotency | Replaying the same email, webhook, voice command, CRM delta, or call event creates no duplicate business object or activity |
| Conversational parity | Codex and Claude pass the same command conformance suite with equivalent plans and outcomes |
| Field usability | At least 90% of pilot follow-ups can be captured in under 30 seconds without desktop use |
| Offline reliability | Captured notes and evidence survive restart and reconcile without duplication after connectivity returns |
| Action safety | Zero unapproved sends, calls, recordings, appointments, CRM writes, prices, or commitments |
| Data quality | At least 95% correct contact/deal association on the labelled pilot set; every uncertain association is surfaced |
| Follow-up quality | At least 30% fewer missed or overdue sales actions relative to the pre-pilot baseline |
| AI usefulness | At least 70% suggested next actions accepted; approved drafts average no more than 20% edit ratio |
| Operational readiness | Connector health, backups, restore, audit export, incident response, and rollback drills pass |

## Principal risks and controls

| Risk | Control |
|---|---|
| Building a second CRM instead of an AI layer | Keep provider adapters and external references first-class; build local records only where offline workflow and reconciliation require them |
| Wrong client or deal updated by voice | Require entity disambiguation, show the selected record, bind approval to its stable identifier, and test ambiguous names |
| Field connectivity creates duplicates | Use durable client-generated operation IDs, an outbox, replay-safe server handlers, and conflict review |
| Agent invents prices, dates, or policy | Separate company facts, current CRM state, precedents, and style lanes; block commitments without authoritative evidence and approval |
| Phone recording violates consent rules | Configure jurisdiction/company disclosure, explicit recording state, retention, redaction, and human transfer |
| Provider capability mismatch | Discover and cache capabilities; expose unsupported operations before planning; maintain adapter conformance tests |
| Automation hides mistakes | Provide dry-run simulation, evidence, confidence, undo where possible, audit history, and staged promotion |

## Immediate execution queue

1. Approve the canonical sales data model and action-risk matrix.
2. Implement the CRM capability manifest and Pipedrive adapter conformance fixtures.
3. Publish the vendor-neutral conversational MCP contract.
4. Run Codex/Claude parity tests for read-only client and deal review.
5. Prototype the mobile Today and Capture flows against real MailOps journeys.

## Plan control

- Version: 1.0
- Goal lock: a road-ready AI sales operator, accessible conversationally from Codex
  and Claude, with provider-neutral integrations and explicit approval boundaries.
- Change rule: revise sequencing only when an adapter limitation, pilot result,
  security finding, or user priority changes an acceptance gate.
- Completion rule: a Beads item closes only after its acceptance criteria and
  referenced tests or evidence pass.
