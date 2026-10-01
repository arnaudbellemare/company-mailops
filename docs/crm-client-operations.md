# CRM client operations

MailOps can now group email, CRM context, client stages, appointments, visits,
callbacks, reminders, and Beads tasks into one auditable client journey.

## Architecture

- `scripts/crm/integrations.sh` registers and inspects MCP CRM servers.
- `scripts/crm/executor.sh` calls one MCP tool with JSON read from standard input.
- `client_journeys` stores the current step and next action without copying the
  complete CRM contact record.
- `client_followups` stores callbacks, appointments, visits, emails, documents,
  and tasks. Each discrete action can create one deduplicated Beads task.
- The hourly MailOps autopilot flags due and overdue client follow-ups. It does
  not contact the client.
- Voice Commander uses Commander-1 to clean dictation. Callback reminders and
  calendar appointments become native review cards. Commander-1 does not plan,
  execute, or synthesize speech.
- `client-brief --speak` uses macOS local text-to-speech separately. The brief is
  passed on stdin so client text is not exposed in the process list.

## Register an MCP CRM

The manifest stores a command, arguments, and secret references. It rejects raw
secret values. Store credentials in the environment or macOS Keychain first.

```bash
security add-generic-password -U \
  -s "MailOps CRM" -a "hubspot" -w

scripts/crm/integrations.sh register \
  --id hubspot \
  --name "HubSpot" \
  --command /opt/homebrew/bin/npx \
  --arg -y \
  --arg @example/hubspot-mcp \
  --secret-env 'HUBSPOT_ACCESS_TOKEN=keychain:MailOps CRM/hubspot'

scripts/crm/integrations.sh list --json
scripts/crm/integrations.sh tools --id hubspot
scripts/crm/integrations.sh capabilities --id hubspot
scripts/crm/integrations.sh capabilities --id hubspot --live
```

Use the real MCP package and environment variable documented by the selected
CRM provider. The example package name above is intentionally a placeholder.

Add `--capabilities-file /absolute/path/to/profile.json` during registration to
declare canonical resources, operations, field mappings, pagination, deltas,
webhooks, limits, risks, and explicitly unsupported operations. See
[crm-capability-contract.md](crm-capability-contract.md). Capability discovery
describes support before a plan is proposed; it never authorizes a CRM write.

## Read and write tools

Read-looking tools such as `search_contacts`, `get_contact`, and
`list_opportunities` can execute immediately:

```bash
printf '%s' '{"query":"Client name"}' |
  scripts/crm/executor.sh hubspot search_contacts
```

Unknown or mutating tools are protected by default. The first call returns a
revision-bound approval request and performs no CRM write. Approve the exact
integration, tool name, and arguments in the Company OS Console approvals inbox
(see [Company OS approvals](company-os-approvals.md)), then repeat the same call
with the approval ID: it consumes that one-shot human grant and runs. Until a
person approves it answers `approval_required` and nothing runs. Changed fields
require a new approval, and a proposal expires 24 hours after it was requested.

An approved write runs at most once. When the CRM answers with an error, the
approval is closed as `failed`; propose again to retry. When the call times out
or the connection drops, nobody knows whether the CRM applied it, so the approval
is held as `reconcile_required` and is never retried. Check the CRM, then record
what you found. Settling is itself a protected action (`crm.reconcile`): the
first run answers `approval_required`, a person approves it in the Company OS
Console, and the second run records the outcome under that human's name.

```bash
python3 -m velora_mailops --db var/mailops.db crm-reconcile \
  --approval-id approval-... --applied \
  --note "Deal 42 shows the new stage"
```

Use `--not-applied` when the change is absent; then propose it again.

## Client journey

Start one sales or service journey. Repeating this command for the same CRM
client and pipeline returns the existing journey.

```bash
python3 -m velora_mailops --db var/mailops.db client-start \
  --workspace . --beads-parent gvmail-p0x \
  --integration hubspot --client-ref CONTACT_ID \
  --name "Client name" --pipeline sales
```

Sales stages:

```text
new_lead -> qualified -> contacted -> visit_scheduled -> visit_completed
         -> proposal_sent -> waiting_client -> won | lost
```

Service stages:

```text
new_request -> contacted -> appointment_scheduled -> work_in_progress
            -> waiting_client -> completed | cancelled
```

Stages normally advance one step at a time:

```bash
python3 -m velora_mailops --db var/mailops.db client-advance \
  --workspace . --journey JOURNEY_ID --stage qualified \
  --note "Need and budget confirmed"
```

## Beads follow-ups

Create a callback, appointment, visit, email, document request, or task:

```bash
python3 -m velora_mailops --db var/mailops.db client-followup \
  --workspace . --beads-parent gvmail-p0x \
  --journey JOURNEY_ID --type call \
  --title "Rappeler le client" \
  --due "2026-07-20T14:00:00-04:00" \
  --notes "Confirmer ses disponibilités pour la visite"
```

The same journey, action, title, and due time are deduplicated. Closing requires
outcome evidence:

```bash
python3 -m velora_mailops --db var/mailops.db client-followup-complete \
  --workspace . --id FOLLOWUP_ID \
  --outcome "Client joint; visite confirmée pour mardi"
```

## Voice Commander

Commander-1 cleans spoken wording before the reviewed action is created.

```bash
python3 -m velora_mailops --db var/mailops.db voice-propose \
  --intent schedule_callback \
  --text "Rappelle-moi d'appeler le client mardi à deux heures" \
  --arguments '{"title":"Rappeler le client","dueAt":"2026-07-21T14:00:00-04:00","notes":"Journey JOURNEY_ID"}' \
  --import-proposal

python3 -m velora_mailops --db var/mailops.db voice-propose \
  --intent schedule_appointment \
  --text "Planifie la visite mardi à quatorze heures" \
  --arguments '{"title":"Visite client","startAt":"2026-07-21T14:00:00-04:00","endAt":"2026-07-21T15:00:00-04:00","location":"Building"}' \
  --import-proposal
```

The Voice Commander app still shows the exact reminder or calendar event for
approval. It cannot silently approve or execute it.

Prepare and optionally speak a concise local brief:

```bash
python3 -m velora_mailops --db var/mailops.db client-brief \
  --workspace . --journey JOURNEY_ID --language fr --speak
```

## Safety boundaries

- CRM reads are company-scoped and audited.
- Unrecognized CRM tools are treated as writes.
- CRM writes require an exact approved revision.
- Appointments, reminders, client messages, external commitments, and Outlook
  sending remain reviewable.
- A completed Beads card is not resolution evidence by itself.
- Raw CRM credentials are never accepted in the integration manifest.
