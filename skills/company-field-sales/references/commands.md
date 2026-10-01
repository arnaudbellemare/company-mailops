# Commands and result shapes

## Source selection

| Need | Source |
|---|---|
| Canonical person, deal, pipeline, activity, provider identity, provenance | Company MailOps sales MCP |
| Current Inbox or Sent message and attachments | Connected email provider |
| Current meeting and availability | Connected calendar provider |
| Provider support and risk | `sales_crm_capabilities_get` and `sales_crm_operation_plan` |
| Operational follow-up | Canonical activity plus linked Beads task |

If sources disagree, show the discrepancy and refresh the provider source before a
change. Do not silently choose the most convenient value.

## MCP reads

- List work: `sales_deals_list`; follow `next_cursor` until sufficient context is
  collected. Do not change or decode cursor semantics.
- Read context: `sales_context_get` with the exact canonical type and stable ID.
- Inspect adapter: `sales_crm_capabilities_get`; use live discovery only when provider
  access is necessary and authorized.
- Inspect CallOps: `call_capabilities_get`, `call_configuration_get`, and
  `call_context_get`; phone endpoints and recording storage keys remain hidden.
- Verify portable providers: `connector_health_get`. Use `live: false` for a
  configuration-only diagnostic and `live: true` for bounded provider probes.
- Read the configured calendar: `calendar_events_list` with a maximum of 100.
- Plan provider operation: `sales_crm_operation_plan`; a false `supported` value is a
  planning result, not a tool failure.

Resources provide the same starting points:

- `mailops://sales/schema`
- `mailops://sales/deals`
- `mailops://approvals/pending`
- `mailops://crm/integrations`
- `mailops://sales/{entity_type}/{entity_id}`

## Natural-language mappings

- “What should I do today?” → deals, due activities, waiting states, calendar, and
  high-value or at-risk opportunities; return a ranked brief.
- “Brief me before I arrive” → client/deal context, recent correspondence, current
  commitments, visit objective, missing facts, and next reviewed action.
- “I met Sam; they want a quote next week” → disambiguate Sam and the deal, propose a
  visit outcome activity, note the unapproved quote requirement, and create the next
  follow-up through the protected lifecycle.
- “Add this prospect” → search current email and canonical identities, deduplicate,
  then propose `person.create`; do not create a second person from spelling variation.
- “Move the deal forward” → read the pipeline and required facts, show the proposed
  stage and missing evidence, then check provider capability before any CRM write.
- “Book Tuesday at two” → resolve timezone, duration, attendees, location, and deal;
  prepare the exact provider event, call `connector_action_propose` with
  `calendar.event.create`, have the person approve the unchanged arguments with
  their decision in the Company OS Console approvals inbox, then call `connector_approved_execute`
  (it answers `approval_required` until a person has approved).
- “Draft and send the follow-up” → retrieve facts and style separately, create a draft,
  then treat sending as a separate exact approval.
- “They have not answered” → confirm last outbound contact and promised interval,
  create or deduplicate the Beads follow-up, and set a waiting party and due time.
- “Have the French sales agent call Jean” → resolve Jean and consent evidence, select
  an approved voice/playbook, then use `call_session_propose`; never execute before
  exact approval of direction, endpoints, recording choice and purpose.
- “Call this number” or “Text the client” → propose `phone.call.create` or
  `phone.sms.send` with exact destination and content/provider URL. Approval is
  required before `connector_approved_execute` contacts Twilio.
- “Turn that call into CRM follow-up work” → read the final transcript and identity
  matches, then use `call_outcome_propose`; only the approved executor may create the
  canonical CRM activity and deduplicated Beads work.

## Write operations

Current canonical MCP operations:

- `person.create`
- `deal.create`
- `activity.create`

Portable connector operations are separate and always protected:

- `calendar.event.create`
- `phone.call.create`
- `phone.sms.send`

Provide a durable `operation_id` that represents one logical event, not one retry.
The MCP materializes a deterministic local record ID before approval. Reusing an
operation ID with changed input is a conflict; generate a new operation only for a
genuinely different business action.

## Expected result shape

```text
Client/deal: <name> · <stable id>
State: <pipeline stage, owner, next action, due/waiting>
Evidence: <current sources and uncertainty>
Recommended: <one next action>
Completed: <verified local/provider changes>
Approval: <pending id and exact protected fields, or none>
Next: <remaining action and stable ids>
```
