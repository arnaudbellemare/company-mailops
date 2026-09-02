# Obligations ledger and daily at-risk brief

The ledger is the control spine of Company OS: one place per company for every dated
commitment, who owns it, who it is with, what proves it was met, and what happens if it
is not. The daily brief turns the ledger and the rest of MailOps into the list the
operator chases today.

## What goes in

| Kind | Examples |
|---|---|
| `payment` | vendor invoices, insurance instalments, condo-fee remittances |
| `document` | corrected inspection report owed to the insurer, certificate of insurance, notary attestation |
| `deadline` | contractor return date, unit preparation before an install |
| `renewal` | insurance policy, service contracts, licences |
| `decision` | board approval of a quote, invoices waiting in the UpperBee queue |
| `follow_up` | a promise made to a resident or board |
| `application` | funding-radar opportunities marked interested/applied |
| `statutory` | AGM notice, financial statements, tax filings |

Every row carries `owner`, `counterparty`, `due_at`, optional `amount`, `consequence`,
`evidence` (list of `{type, ref, label}`), `waiting_on` + `promised_at` when a third party
must act first, optional `recurrence`, and a full event trail (`obligation_events`) plus
audit entries. **Satisfied needs evidence**; the API refuses to close without it.

## Where rows come from

- **Operator**: CLI `obligations-add`, MCP `obligations_upsert`, or the dashboard form.
- **Import**: `obligations-import --file` (idempotent by `external_ref`);
  `config/obligations/sdc-enticy-2026-09-01.json` seeds SDC Enticy with the commitments
  verified from the mailbox on 2026-09-01.
- **Sync** (`obligations-sync`, daily): overdue/unpaid/needs-review invoices become
  `payment` obligations and close when the invoice turns paid; funding opportunities
  marked interested/applied become `application` obligations; anything past due is
  marked `breached`.
- **Sync, structured evidence**: contractor, board, and report cases with an explicit
  deadline in the last 30 days that resolve to a building become `deadline`, `decision`,
  or `document` rows (source `case`/`board`); signed documents with an expiry become
  `renewal` rows; approved document facts of type due/expiry/renewal date become dated rows.
- **Not imported**: payment and legal case deadlines (mostly UpperBee receipts and notices)
  and any case without a resolvable building. They stay *signals* in the brief.

## Risk

`assess()` computes risk from status and dates: `breached` (past due), `critical`
(≤2 days), `high` (≤7 days), `waiting_overdue` (waiting and the promised date passed),
`watch` (≤30 days), `later`. Payment and document obligations without evidence are
flagged "no evidence yet".

## Daily brief

`obligations-brief --format text` (or `obligations_brief`, or the Obligations view):
counts, payments breached or due within 7 days, one section per risk level with
consequences, then signals from MailOps (invoice exceptions, waiting cases in the last
30 days, funding radar items closing within 14 days), then what was satisfied this week.
The daily mail brief (`daily-summary`) opens with the same at-risk list.

## Schedule and alerts

- `com.gestionvelora.mailops.obligations` (07:45): sync, then brief to `var/log/obligations.log`.
- `obligations-at-risk` autopilot (finance controller, daily): review-only alerts for
  breached (critical), due in 2 days (high), due this week and waiting past promise
  (medium). One alert per obligation and risk level.

## Boundaries

The ledger records and reminds. Paying, sending a reminder, or promising a date stays a
human action through the existing approval flows.
