# MailOps Business Intelligence Layer

## Purpose

MailOps maintains an auditable operational memory for Gestion Velora. It connects Inbox and
Sent messages to relationships, buildings/units/projects, conversation-level cases, Beads tasks,
invoice state, response playbooks, reply recommendations, and explicit operator feedback.

It does not silently retrain itself or convert guesses into policy. Repeated corrections become
review candidates; only an operator can approve a playbook or consequential workflow.

## Data contracts

- `relationships`: correspondent profile, role, organization, preferred language, communication
  notes, responsibilities, agreements, and special conditions.
- `business_entities`: buildings, units, and projects linked to source messages.
- `cases`: one operational record per Outlook conversation, invoice, or deposit. It stores owner,
  reply responsibility independently from message read state, the state reason and triggering
  message, last inbound/outbound timestamps, the exact response expected, and follow-up timing,
  deadline, current state, answer/waiting summary, and resolution evidence.
- `case_messages` and `case_participants`: case chronology and people involved.
- `messages.body_preview`: locally stored, redacted correspondence preview used for retrieval.
- `playbooks`: required facts, next action, template, SLA, escalation, approval, and version.
- `recommendations`: proposed reply plus source evidence, missing facts, approval reasons,
  confidence, and autonomy decision.
- `feedback`: operator approval or correction for category, task, draft, context, or missed action.
- `quality_events`: evaluation observations that support measurable quality reporting.

## Confidence contract

| Confidence | Behavior |
|---|---|
| Below 0.70 | Manual review; no automatic operational write |
| 0.70–0.89 | Suggest category, task, and draft |
| 0.90+ | Categories/tasks may be automated when separately enabled |
| 0.90+ and approved playbook | Complete draft workflow may be prepared; sending and commitments still require approval |

The operator's explicit activation of Beads task creation remains authoritative. Outlook sending,
moving, archiving, and deletion remain unavailable.

## Operator commands

```bash
python3 -m velora_mailops --db var/mailops.db relationships
python3 -m velora_mailops --db var/mailops.db cases
python3 -m velora_mailops --db var/mailops.db memory-search --query "window repair"
python3 -m velora_mailops --db var/mailops.db playbooks
python3 -m velora_mailops --db var/mailops.db executive-dashboard
python3 -m velora_mailops --db var/mailops.db learning-report
python3 -m velora_mailops --db var/mailops.db quality-report
```

## Kanban dashboard

The local business-owner dashboard runs continuously at
[`http://127.0.0.1:8765`](http://127.0.0.1:8765). It joins Beads tasks with Outlook source
context, cases, relationships, invoices, playbooks, missing facts, and prior-message evidence.

- Drag a case between `New / Triage`, `Action today`, `In progress`, `Waiting`, and `Done`.
- A status move updates Beads and the local MailOps workflow state; related duplicate Beads for
  one case remain synchronized.
- Open a card for the case-network map, readiness bars, context treemap, signal distribution,
  source email, prior correspondence, and editable Beads details.
- The server binds only to `127.0.0.1`, requires an unguessable per-process mutation token, and
  exposes no Outlook send, move, archive, or delete operation.

The persistent macOS job is `com.gestionvelora.mailops.kanban`.

Approved context is added deliberately:

```bash
python3 -m velora_mailops --db var/mailops.db relationship-update \
  --email person@example.com --type contractor --language fr \
  --responsibilities "Building envelope inspections"

python3 -m velora_mailops --db var/mailops.db feedback-record \
  --message-id MESSAGE_ID --type category \
  --proposed '{"topic":"Reports"}' --corrected '{"topic":"Invoices"}' --approved
```

## Learning boundary

The personal communication profile may learn language, length, greeting, closing, formality, and
repeated safe edits. It must not learn access codes, banking data, identity documents, fixed prices,
dates, promises, responsibility conclusions, or legal conclusions as reusable facts.
