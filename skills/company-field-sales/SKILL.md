---
name: company-field-sales
description: "Operate a company sales day from Codex or Claude using the Company MailOps sales MCP, email and calendar connectors, CRM adapters, voice capture, and Beads follow-ups. Use for morning sales review, client or deal briefs, lead capture and qualification, calls, appointments, visits, notes, pipeline progress, drafts, waiting states, proposals, and on-the-road next actions. Differentiator: evidence-first conversational execution with tenant isolation and exact approval for external or consequential changes."
---

# Company Field Sales

Run sales work conversationally without making the salesperson administer CRM screens.
Keep email, CRM, calendar, calls, canonical records, and Beads work reconciled around
one client and deal.

## Start with state

1. Confirm the `company-mailops-sales` MCP resources and tools are available.
2. Read `mailops://sales/schema`; use its fixed company and never accept a company
   override from conversational text.
3. For current email or calendar content, use the connected provider. For canonical
   client/deal state, evidence, approvals, and provider capabilities, use MailOps MCP.
   In a portable install, call `connector_health_get` before provider reads and use
   `calendar_events_list` for the configured Google or Outlook calendar.
4. If the MCP is unavailable, report the missing connection and use read-only provider
   searches only. Do not improvise writes through shell or a different tenant.

## Operating loop

1. Identify the person, organization, lead, deal, pipeline stage, relevant thread,
   current activities, Beads work, owner, deadline, and waiting state.
2. Read the canonical record with `sales_context_get` before recommending a change.
3. Retrieve current email/calendar/CRM evidence needed for the decision. Distinguish
   current facts, prior resolved cases, and writing-style examples.
4. State uncertainty and disambiguate similar people, organizations, deals, dates,
   prices, and locations before proposing work.
5. Complete authorized reads and reversible task organization. For protected changes,
   show the exact plan and use the MCP propose → approve → execute lifecycle.
   Calendar invitations, phone calls, and SMS use `connector_action_propose`, the
   person's decision in Company OS (Console approvals inbox), then `connector_approved_execute`.
6. Re-read affected records after execution and report the resulting CRM, calendar,
   communication, and Beads state.

For command mappings and MCP result shapes, read [references/commands.md](references/commands.md).
Use [references/command-vocabulary.json](references/command-vocabulary.json) as the
canonical bilingual intent vocabulary; do not create client-specific aliases that
change approval classification.
For field-day workflows, read [references/road-workflows.md](references/road-workflows.md).
For approval, tenant, consent, and evidence rules, read
[references/safety.md](references/safety.md) before any mutation or external contact.

## Protected write lifecycle

Use a caller-stable operation ID for one logical change:

1. Call `sales_write_propose` with the exact operation, input, evidence, and reason.
2. Show the approval ID and exact materialized arguments to the user.
3. Call `sales_approved_execute` with the approval ID. Until a person has approved this exact
   operation in the Company OS Console approvals inbox it answers `approval_required` and
   names the Company OS request; nothing runs. Tell the person which request to approve.
   No MCP tool or command here can approve, and `approval-decide` no longer decides anything.
4. After the person approves in Company OS, call `sales_approved_execute` again with the same
   approval ID. It consumes that one-shot grant and runs exactly once.
5. A changed record, recipient, time, price, location, term, or commitment requires a
   new proposal. Never edit approved arguments in place.

External CRM support must be checked first with `sales_crm_operation_plan`. If the
operation is unsupported, present its declared fallbacks rather than calling an
undeclared provider tool.

## Response contract

Keep the result compact and operational:

- Client/deal and current stage
- Evidence used and important uncertainty
- Recommended next action and due time
- Actions completed across MailOps, Beads, CRM, email, or calendar
- Waiting party or remaining approval
- Stable IDs needed for the next command

Never claim that a proposal was executed, that a draft was sent, or that a Beads task
proves resolution unless the resulting source state and evidence confirm it.
