# Inbox Automation Specification

## 1. Category model

Retain the existing topic categories:

- `Tenants / Leasing`
- `Contractors / Maintenance`
- `Finance / Payments`
- `Invoices`
- `Business / Partnerships`
- `Reports`
- `Social`

Add workflow categories:

- `Action Needed` — a person or trusted system requires an operator decision/action.
- `Waiting on Reply` — Gestion Velora replied or delegated and is waiting on someone else.
- `Draft Ready` — a draft exists and awaits review.
- `Task Created` — linked Beads work item exists.
- `Needs Review` — classification, responsibility, or context is uncertain.
- `Unpaid` — invoice issued and no trusted paid event has arrived.
- `Paid` — trusted payment confirmation reconciled to the invoice.
- `Overdue` — due date passed while invoice remains unpaid.
- `Done` — no remaining action after verification.

Topic and workflow state are independent. A message can be `Invoices + Unpaid + Task Created`.

Read state and reply responsibility are also independent. `isRead` is retained as
a message-level Outlook signal only. Each conversation case has one `reply_state`:

- `needs_reply` — the latest actionable inbound message requires a company reply;
- `internal_action` — an acknowledgement/reply was sent, but internal work remains;
- `waiting_external` — the company explicitly requested a response from somebody else;
- `no_reply_needed` — informational correspondence with no detected obligation;
- `resolved` — resolution evidence was recorded;
- `needs_review` — responsibility is ambiguous or classification confidence is below 0.70.

Every transition records its triggering message, reason, last inbound/outbound timestamps,
expected response, responsible party, reply due date, and follow-up date. A non-actionable
acknowledgement does not clear an existing obligation. An outbound FYI, thank-you, or message
that explicitly says no reply is required must not create a waiting case.

## 2. Deterministic sender rules

| Match | Topic | Workflow behavior |
|---|---|---|
| LinkedIn, Instagram, Facebook, event platforms | Social | No task by default; summarize weekly |
| Connecteam daily reports, Microsoft digests, system codes/bounces | Reports | No task unless severity/action language is present |
| UpperBee `actions required` | Reports | Parse each request; create/update one task per request ID |
| UpperBee deposit/collection error | Finance / Payments | `Action Needed + Task Created`; deduplicate by deposit ID |
| Expedibox collection/reminder | Reports | No task unless a human reports access/pickup failure |
| Square invoice created | Invoices | `Unpaid + Task Created`; key by invoice number |
| Square invoice paid | Invoices | Replace `Unpaid/Overdue` with `Paid + Done`; close linked task after reconciliation |
| Square reminder/failed payment | Invoices | Keep `Unpaid`; add `Action Needed`, and `Overdue` when past due |
| Banks, Interac, Hydro-Québec, Stripe | Finance / Payments | Task only for expiry, failure, mismatch, responsibility, or manual acceptance |

Rules must be ordered from most specific to least specific. A payment confirmation must run
before generic Square/finance rules.

## 3. Human-request detection

Create a task when a human message contains one or more of:

- direct question or request;
- promised action, missing document, access change, payment, quote, or scheduling need;
- deadline, expiry, safety concern, service interruption, legal/notary request, or board vote;
- unresolved follow-up (`any update`, `suivi`, `follow-up`, `still needed`).

Do not create tasks for acknowledgements, reactions, meeting acceptance notices, marketing,
or a thread already represented by an open task. Deduplicate using, in order:

1. external request/invoice/deposit identifier;
2. Outlook conversation ID when available;
3. normalized property + unit + request type + correspondent.

## 4. Beads issue contract

Every email-derived issue must contain:

- action-oriented title;
- property/building and unit when known;
- requester and stakeholder role;
- source message date, subject, sender, message ID, and Outlook link;
- concise request summary and requested outcome;
- category and severity;
- due date from explicit text, otherwise policy-based SLA;
- next action and owner;
- draft/reply status;
- dependencies (board approval, quote, payment, document, contractor);
- resolution evidence required before closure.

Suggested SLA defaults:

| Request | First review | Follow-up |
|---|---:|---:|
| Safety, access lockout, service interruption | 1 hour | Same day |
| Payment expiry/failure or legal deadline | 4 hours | Daily |
| Tenant/co-owner request | 1 business day | 2 business days |
| Contractor quote/schedule | 1 business day | 3 business days |
| Board/non-budgeted decision | 1 business day | At agreed board checkpoint |
| Automated report | No task unless exception | Weekly digest |

## 5. Draft-generation workflow

1. Retrieve the full thread only when the preview is insufficient.
2. Load the linked Beads issue and known property/unit facts.
3. Select the closest approved template.
4. Fill only facts supported by the thread or task.
5. Detect language and match it.
6. Produce a short draft plus a separate reviewer note listing assumptions and missing data.
7. Save as Outlook draft and apply `Draft Ready`; never auto-send.
8. After approved send, set `Waiting on Reply` or `Done` and update the Beads issue.

## 6. Invoice lifecycle

```text
Invoice created -> Unpaid -> Paid -> Done
                         \\-> Overdue -> Paid -> Done
                         \\-> Disputed / Needs Review
```

- Invoice identity: issuer + invoice number; amount and customer are reconciliation checks.
- `Paid` requires a trusted payment event or explicit operator confirmation.
- A paid event closes the collection task only when invoice number and amount reconcile.
- Partial payments, refunds, chargebacks, duplicate invoice numbers, or mismatches become
  `Needs Review` and remain open.
- `Paid`, `Unpaid`, and `Overdue` are mutually exclusive.
- Read/unread status must never represent payment state.

## 7. Folder policy

Prefer categories and Outlook search folders/views over moving active messages.

Recommended views:

- Action — `Action Needed`
- Waiting — `Waiting on Reply`
- Drafts to review — `Draft Ready`
- Unpaid invoices — `Invoices + Unpaid`
- Overdue invoices — `Invoices + Overdue`
- Review queue — `Needs Review`

Physical folders are reserved for low-risk reference mail:

- `Reference/Reports`
- `Reference/Social`
- `Archive/Closed`

Start folder movement in shadow mode: propose moves for seven days, audit false positives,
then enable only approved rules. Never auto-delete.

## 8. Summaries and follow-up automation

Daily briefing:

- unread messages as a separate, non-operational count;
- cases needing a company reply;
- cases with internal work after an acknowledgement;
- new human requests;
- overdue tasks and waiting threads past SLA;
- invoice changes (issued, paid, overdue, mismatch);
- safety/service/payment exceptions;
- drafts awaiting review;
- tasks closed since the last briefing.

Weekly review:

- aging by category and workflow state;
- recurring request volumes;
- templates with high edit distance or poor acceptance;
- senders/rules with misclassification;
- open invoices reconciled against payment events;
- completed items eligible for approved archive.

## 9. Safety, privacy, and audit

- Store message IDs and Outlook links in Beads; avoid copying full private bodies unless
  necessary for the task.
- Redact bank numbers, access codes, identity documents, and personal data from summaries.
- Log rule, model/template version, classification confidence, proposed action, approval,
  and final outcome.
- Unknown or low-confidence cases receive `Needs Review` and no external action.
- Make every mutation idempotent and reversible except permanent deletion, which is disabled.
