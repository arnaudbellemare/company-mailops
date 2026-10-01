# Company OS records (system of record)

Company OS Postgres is the system of record for four kinds of MailOps company records:
**obligations**, **invoices**, **cases** and **deals**. The local SQLite file is a cache
that keeps working offline. Every create, update and delete of one of those records is
also written through to Company OS by a durable outbox, so a change is never lost and the
user's local operation never waits on the network.

## How it works

- **Same transaction.** Migration 17 (`company-os-record-outbox`) installs SQLite
  triggers on `obligations`, `invoices`, `cases` and `sales_deals` (and on
  `case_assignments`, `case_watchers`, `case_participants`, which are part of a case's
  record). A trigger upserts one `company_os_records` row for the record in the SAME
  transaction as the mutation: a rolled-back change leaves nothing behind, and no code
  path (dashboard edit, MCP tool, CRM sync, mail sync) can forget to enqueue.
- **Versions.** `source_version` is a per-record counter bumped by every change. It is not
  wall clock, so it only goes up, however many changes are coalesced.
- **Coalescing.** Undelivered changes to one record share its single pending row. The
  sender builds the payload from the latest local row, so only the newest state is sent.
  A payload identical to the one Company OS already holds is not sent again.
- **Never blocking.** Nothing on the write path touches the network. A separate drain
  sends records; if Company OS is unreachable or not configured the queue just grows and
  drains later.

## Contract

```
PUT {COMPANY_OS_URL}/api/company/companies/{COMPANY_OS_COMPANY_ID}/external-records/{kind}/{external_ref}
x-hsm-principal-token: <MailOps service principal token>
x-hsm-principal-company-id: <company uuid>
{"source_system":"mailops","source_version":<int>,"payload":{...full record...},"deleted":<bool>}
```

`kind` is `obligation`, `invoice`, `case` or `deal`; `external_ref` is the MailOps key
(`obligation_id`, `invoice_key`, `case_key`, `deal_id`), URL-encoded. The payload is the
whole current row with `*_json` columns decoded; a case also carries `assignment`,
`watchers` and `participants`, a deal carries `stage_name`. A soft-deleted deal is sent
with `deleted: true`.

| Company OS answer | Result |
| --- | --- |
| 200/201 with `status` created, updated or unchanged | delivered |
| 409 | superseded: Company OS holds a newer version. Logged and audited (`company_os.record.superseded`), never retried. A later local change is a new version and is sent. |
| 400, 422 | dead letter: parked with the error, listed by `company-os-sync --status` |
| 401, 403, 5xx, network error, timeout, any other status, a 2xx that is not the contract answer | retried with exponential backoff: 1, 2, 4 ... minutes, capped at one hour |

A drain that sees three failures in a row stops early (an outage), leaving the rest of
the queue untouched.

## Connect

The connection is shared with the approval gate (see `company-os-approvals.md`):

```bash
python -m velora_mailops company-os-connect --url https://company-os.example --company-id <company-uuid>
```

Until that has run, changes are still queued. Nothing is attempted and nothing fails.

## Commands

```bash
python -m velora_mailops company-os-sync                  # send up to 50 due records
python -m velora_mailops company-os-sync --limit 200
python -m velora_mailops company-os-sync --status         # counts, retrying records, dead letters, superseded
python -m velora_mailops company-os-sync --backfill       # first connection: queue every existing record, then drain
python -m velora_mailops company-os-sync --requeue-dead   # after Company OS fixed what it rejected
```

`--backfill` is idempotent. It queues a record only when its current payload hash differs
from the hash of the last payload Company OS settled (delivered, superseded or
dead-lettered) and it is not already queued, so re-running creates no version churn.
Records that predate migration 17 reach Company OS only through backfill.

### Reading `--status`

- `configured` / `configuration_problem`: whether the Company OS connection resolves.
- `counts`: `pending` (waiting, including retries), `delivered`, `superseded`, `dead`.
- `retrying`: pending records that have failed at least once, with `attempts`,
  `retry_in_seconds`, `last_http_status` and `last_error`.
- `dead_letters`: records Company OS rejected permanently, with the error. They stay
  parked until the record changes locally (which queues a new version) or you run
  `--requeue-dead`.
- `oldest_pending_since`: how long the queue has been waiting.

## Scheduled draining

`scripts/run_mailops.sh sync` (launchd job `com.gestionvelora.mailops.sync`, every 15
minutes) runs `company-os-sync` after the mail sync, whether or not the mail sync
succeeded, and a failed drain never fails the job. The daily `obligations` job drains
after `obligations-sync`. Portable installs drain after each background provider sync
(`portable_sync.sync_once`); a portable install with no email provider runs
`company-os-sync` itself. No launchd plist changed.

## Limits

- Cases, deals, invoices and obligations are keyed by their MailOps id alone in Company OS;
  the payload carries `company_id` where MailOps has one.
- Nothing in MailOps hard-deletes these records today. The delete triggers are a safety net
  and send a tombstone payload (the record's key fields) with `deleted: true`.
- Board column placement (`task_board_state`) belongs to Beads tasks, not to a case row,
  and is not written through.
- A 409 means Company OS edited the record after the MailOps version; the MailOps edit is
  not forced over it. Restoring an old MailOps database resets its counters, so its first
  changes may be superseded until Company OS and MailOps versions line up.
