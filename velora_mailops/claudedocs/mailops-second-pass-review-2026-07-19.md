# MailOps Second-Pass Review — 2026-07-19

> **STATUS UPDATE (same day):** all HIGH findings from both passes are **fixed** —
> N1–N4, the adjacent finance defect N6, and the two web/privacy HIGHs (W1, W2) plus
> W5. 24 regression tests added in `tests/test_second_pass_regressions.py`; full suite
> **166 passing** (was 142). Each fix was verified to fail against the pre-fix code
> before being applied.
>
> | Finding | Fix |
> |---|---|
> | N1 amount parsing | `models.py` — new `_normalize_separators`: a separator followed by exactly three digits is a thousands group; with both separators the right-most is the decimal point (handles US and European forms) |
> | N2 budget `0` = unlimited | `agents.py` — dropped the truthiness guard so a zero cap is compared and blocks |
> | N3 hard-coded tenant | `intelligence.py` — `BusinessMemory` takes `company_id`, parameterized the settings query, passes it to the retriever; threaded through `engine.py` and the `cli.py` callers |
> | N4 lost update | `sales_sync.py` — `_has_conflict` now checks local divergence even when the remote is unchanged |
> | N6 string amount compare | `database.py` — new `amounts_differ` compares by `Decimal` value |
> | W1 dashboard origin | `kanban.py` — new `allowed_hosts` + `_guard` on every GET/POST pins the `Host` header and refuses cross-site fetches; token compared with `compare_digest` |
> | W2 redaction gaps | `privacy.py` — added IBAN, separated payment-card, government-id, and API-token/bearer patterns, ordered before the bare-digit rule |
> | W5 audit lists | `privacy.py` — new `_sanitize_item` recurses into lists and nested lists |
>
> **FINAL PASS:** the remaining medium/low findings and the `pipedrive_mcp.py` section
> were then fixed as well. **176 tests passing** (34 regression tests). Fixed in the
> final batch: N5, N7, N8, N9, N10, N12, N13, N14, N15, W3, W4, W6, W7, W8, W9, the
> callops LOW set (allowed-hours enforcement, `"false"` attestation, transcript/session
> lifecycle, null confidence), the kanban LOW set (alert-status allow-list, null
> priority), the embedding-cache staleness, the atomic follow-up claim, and the
> pipedrive adapter (write tools now refused, SSRF guard on the download redirect,
> descriptions corrected).
>
> **Deliberately NOT changed, with reasons:**
>
> | Finding | Why it was left alone |
> |---|---|
> | `redact()` does not redact **email addresses** | For an email-operations tool this would destroy the operator's ability to see who is involved; senders are stored structurally, not only in free text. |
> | N11 attachment revision (`documents.py`) | The only available signal is name/type/size. Forcing a changed revision would make every sync look changed and re-wipe reviewed extractions — reintroducing the already-fixed H7. A real fix needs a content hash captured at download time. |
| Replacing tesseract with a vision model | A VLM reads scans better but returns no coordinates, and `_facts` maps span offsets onto `WordBox` geometry to prove where a value came from. Losing that breaks the citation chain the approval model depends on, so the vision model is a second lane, not a replacement. |
> | LOW pagination freeze (`sales_sync.py:400-405`) | The field-sales contract explicitly says "Do not change or decode cursor semantics." Re-fetching a page is idempotent (operation-id dedupe), so this is wasted work, not data loss. |
> | LOW audit-in-separate-transaction (`database.py`, pervasive) | A genuine durability gap, but making every state write and its audit row one transaction is an architectural change across dozens of methods — too broad to land safely in this pass. |
> | W11 missing `receivedDateTime` (`models.py:74-75`) | No stable timestamp exists to substitute; raising would drop the message entirely. `utc_now()` is the least-bad option for a malformed provider payload. |
> | LOW probability normalization (`sales_sync.py:948-952`) | "1" is genuinely ambiguous between 1% and 100% without a provider-specific contract; guessing either way can misstate a forecast. |
>
> > **Vision-OCR second lane (added after the review; LIVE):** `documents.py` gained an
> optional `OllamaOCRAdapter` — Baidu Unlimited-OCR (3B, `frob/unlimited-ocr:Q8_0`,
> 4.0 GB) served by the loopback Ollama daemon. It sits *after* the coordinate
> extractors in the fallback chain, is configured via the new audited
> `document-ocr-configure` CLI command, and is **enabled** in the live DB.
>
> **Correction to the earlier design note:** the initial claim that the model
> "returns prose, no coordinates" was wrong for this build. Under the bare `ocr`
> task prompt it returns **grounded lines** — `text [x1, y1, x2, y2]CONTENT` in a
> 0–1000 space — verified empirically (~1.3 s/image on the M4). Facts parsed from
> grounded output therefore carry a real line-level bbox and are **citable**; only
> the degraded no-boxes output (`unlimited-ocr-ollama-text`) remains in
> `UNCITABLE_EXTRACTORS`. No new Python dependency, no CUDA, no cloud upload; the
> endpoint is loopback-restricted exactly like `OllamaEmbeddingClient`.
>
> **Two more amount bugs found while building it (both fixed, both pre-existing):**
> `documents.py`'s OCR amount pattern required a trailing cents group, so it truncated
> `12,000` → `12,00` and `2,000,000` → `2,000,00`, and missed a whole-dollar `500`
> entirely. The same flaw sat in `amount_from_text`'s **trailing-dollar** branch — the
> local `1 234,50 $` convention — so `12 000 $` and `500 $` parsed as *no amount*.
> This is the same root cause as N1 in two further places.

**Corrected review claim:** the earlier finding that `sales_mcp` execution has "no DB
> uniqueness constraint" is **wrong** — `mcp_operation_executions` already declares
> `PRIMARY KEY(company_id,operation_id)` and `UNIQUE(company_id,approval_id)`
> (`database.py:1010-1022`), so duplicate ledger rows are already impossible. Only the
> binding check on the `already_executed` path needed fixing.

Second independent fresh-eyes pass over `velora_mailops`, run *after* the wave-1/wave-2 fixes
on `fix/review-findings` (`b9f4df1`, `5e8cf1a`, `6a1c0f8`). Baseline: 142 tests passing.

Method: 6 parallel deep-review agents across the core data layer, sales sync/CRM, MCP tool
surfaces, callops, documents/retrieval/intelligence, and agents/autopilots/kanban, with
orchestrator verification of every high-severity claim. Findings below were cross-checked
against `mailops-fresh-eyes-review-2026-07-19.md` — **all items here are new**; none is a
restatement of an already-fixed finding.

**Coverage:** complete. The CLI/connector/web surface was reviewed in a follow-up pass and
its findings are in the "CLI, web, and privacy surface" section below.

---

## Deployment model (frames several findings)

Two reviewers independently confirmed: the mail core (`messages`, `cases`, `task_links`,
`invoices`, `autopilot_alerts`, `relationships`) has **no `company_id` column**, while the
sales/agent/call layer is company-tagged. The intended model is therefore
**one database per company** — isolation is *physical*, and the docs confirm it ("other
companies must supply their own configured database and `--company` value").

Consequence: the missing-`company_id` findings below are **latent**, not active leaks. They
matter because the sales schema is explicitly written for multi-tenancy
(`company_id NOT NULL`, `UNIQUE(company_id,...)`), which invites a shared DB that these
queries would not survive — and because they are inconsistent with sibling queries that *do*
scope correctly.

---

## HIGH

### N1. `models.py:224-238` — `amount_from_text` divides thousands-grouped amounts by ~1000
The comma/dot normalization treats "comma present, dot absent" as a decimal separator.
**Reproduced empirically:**

| input | parsed |
|---|---|
| `$12,000` | **12** |
| `$1,234` | **1.234** |
| `$2,000,000` | **None** |
| `$1,234.50` | 1234.50 ✓ |
| `$100.00` | 100.00 ✓ |

A $12,000 invoice is recorded as $12. Only amounts that also contain a dot normalize
correctly, and any amount with two separators fails to parse entirely. This is the
highest-impact defect found: it silently corrupts amounts in a finance/invoice system and
feeds the invoice reconciliation state (see N6).

### N2. `agents.py:207-212` — a budget of `0` means *unlimited*, not *blocked*
Each cap is checked as `if current["max_runs"] and current["used_runs"] + 1 > ...`. With a
limit of `0` the `and` short-circuits on the falsy `0` and the cap is never enforced.
`set_budget` rejects only negatives (`agents.py:243`).

Failure: an operator calls `set_budget(role, 0, 0, 0)` intending to **halt** a misbehaving
agent. All three caps are instead disabled and the role runs and spends without limit — the
exact inverse of the operator's intent, and a silent rate-limit bypass.

### N3. `intelligence.py:217,230` — the tenant is hard-coded to `gestion-velora`
Line 217 queries settings with a literal `WHERE company_id='gestion-velora'`; line 230 builds
`HybridCorrespondenceRetriever` with the default `company_id="gestion-velora"`.

For any other tenant: the settings lookup misses → `settings={}` → hybrid/semantic retrieval
is **silently disabled** (degrades to the weakest lane with no error), and
`retrieval_queries`/`retrieval_feedback`/audit rows are written under the wrong company. In a
shared-DB deployment the feedback subquery at `retrieval.py:360` would pull another tenant's
approve/reject counts into ranking.

### N4. `sales_sync.py:895` — unchanged-remote redelivery silently overwrites local edits
`_has_conflict` returns `False` immediately when `remote_hash == reference["payload_hash"]`,
*before* comparing local against its baseline `local_hash`. `apply_remote` then falls through
to `_upsert_local`, overwriting the local row.

The inbound idempotency guard only short-circuits on a repeated `operation_id`, and webhook
redeliveries mint a fresh `event_id` per delivery, so a redelivery is not deduped.

Failure: deal syncs in → operator edits `owner_id` locally → provider redelivers the
*identical* payload under a new event id → remote unchanged → `_has_conflict` False →
local edit is overwritten with the stale remote value, **with no conflict raised**. The
`base_local_hash` branch shows local-divergence detection is intended; the early return
defeats it precisely when remote is unchanged.

---

## MEDIUM

### N5. `sales_sync.py:104-108` — the cursor advances past records that were never applied
Only `failed` results block cursor advance. Records raising "already bound to different
arguments" are marked `skipped` and do **not** block it, so the cursor moves past them and
they are never re-fetched. Silent, permanent skip.

### N6. `database.py:1910` — invoice amounts are compared as strings
`row["amount"] != str(event.amount)` compares stringified decimals. `Decimal("100")` and
`Decimal("100.00")` are numerically equal but stringify differently, so a follow-up email
quoting `$100.00` against a stored `$100` forces `NEEDS_REVIEW`/`ACTION_NEEDED` — a
false-positive finance exception. Compare `Decimal(row["amount"]) != event.amount`.

### N7. `sales_sync.py:961-964` — an external ID can be written into a local relation column
`_relation_local_id` falls back to returning the raw external id when the related entity has
no mapping yet; `_update_local` writes that straight into the column with no existence check.

Failure: a `deal` delta arrives before its `person` is synced → `person_id="99"` (an external
id) is written into `sales_deals`, referencing no local person. Outbound sync of that deal
later calls `_relation_external_id`, finds no ref, and raises. The *create* path fails loudly
via `_check_optional_links`; the *update* path corrupts silently.

### N8. Latent tenant-scoping omissions on company-tagged tables
`client_followups`/`client_journeys` are multi-tenant (`database.py:544-583`), but these
queries join on `journey_id` only, with no `company_id`:
- `autopilots.py:160-167` (`_client_followups`) — and `AutopilotService` never accepts a company at all
- `dashboard.py:86-98` (list + both count queries)
- `kanban.py:174-179` (`_context_maps`)

Also `sales_sync.py:350` (`resolve_conflict` final read, unscoped unlike its sibling at 296),
and `sales_sync_conflicts.conflict_id` is a **global** `TEXT PRIMARY KEY`
(`database.py:1068`) derived from a hash that mixes in no `company_id` — two tenants
diverging on the same provider record id would collide on insert.

Latent under one-DB-per-company (see above); inconsistent with every sibling sales query,
which does scope.

### N9. `retrieval.py:576,582-583` — leakage counters are hard-coded to `0`
Every `retrieval_queries` insert stores `future_leakage=0, cross_company_leakage=0`, and the
audit event records the same literals — nothing is computed on the live path. The system's own
isolation monitoring always reports "clean" regardless of reality, so a real leak would leave
no trace. (The eval harness does compute it at `retrieval.py:687-689`; production never does.)

### N10. `callops.py:463-466` — recordings can be ingested on a cancelled session
`ingest_recording` guards only on `consent_status`/`recording_state`; `cancel_session` (553)
touches neither. `append_transcript` (335) *does* block after cancel — so the weaker guard sits
on the more sensitive operation. A cancelled call can still have audio stored with a retention
row. Neither `record_consent` nor `ingest_recording` asserts an approved/active session, so the
boundary here rests entirely on transitive gating through the transcript check.

### N11. `documents.py:300-308,347-358` — replaced attachment keeps stale extracted facts
When the provider supplies no etag and no `lastModifiedDateTime`, `provider_revision` falls
back to `sha256(name, type, size)`. Replacing a PDF with a different document of identical
filename/type/byte-size yields an identical revision → `changed=False` → superseding is
skipped → operators keep seeing the **old** invoice number/amount/due date.

### N12. `intelligence.py:266-271` — required-fact check uses unbounded substring match
`if simple not in text` marks a required fact satisfied whenever its label appears as a
substring of any word: `"unit"` is satisfied by "community", `"access"` by "accessible".
Since missing facts drive `approval_reasons` (279-280), this **weakens the approval-first
guarantee** by concluding a fact is known when it is not.

### N13. `autopilots.py:108-110` — the Monday board summary never fires unless its first run is a Monday
Weekly cadence gives `_effective_hours = 168`, and `_due` requires `now - last_run_at >= 168h`.
A first run on a Thursday returns `[]` (weekday guard) but still records `last_run_at=Thursday`,
so every subsequent due-evaluation also lands on a Thursday. The weekly docket is never
generated unless the very first execution happens to fall on a Monday.

### N14. `crm_capabilities.py:25-35,176-187` — name-only read-only heuristic omits money verbs
For adapters with no declared `operations`, a tool is deemed read-only if its name contains a
read verb and no write verb — but the write-verb list omits `charge`, `pay`, `refund`, `issue`,
`confirm`, `quote`, `promise`. An undeclared adapter exposing `get_invoice_and_charge` is
classified `read_only=True, approval_required=False` and becomes executable without approval.
Bounded to adapters lacking a capability contract.

### N15. `callops.py:607-629` — identity auto-resolves from an email merely spoken in the transcript
Any email in the transcript matching a CRM person yields a 0.95 candidate; if it is the sole
candidate it is auto-resolved and **persisted** onto the participant. A caller saying "email my
colleague at bob@acme.com" can silently and permanently identify the caller as Bob, with no
human review.

---

## LOW

- `callops.py:208-230` — `allowed_hours` is seeded into policy but **never enforced** anywhere;
  the implied outbound calling-window control does not exist.
- `callops.py:227` — `bool(arguments.get("do_not_call_checked"))` treats the string `"false"`
  as checked, satisfying the DNC attestation without a real check.
- `callops.py:335,404-409` — `append_transcript` is permitted on `completed` sessions and bumps
  revisions, invalidating any in-flight outcome proposal.
- `callops.py:320-323` — `execute_session` reports `media_ready` for an already-`completed`
  session instead of rejecting.
- `callops.py:399` — `float(raw.get("confidence", 1.0))` raises `TypeError` on explicit `null`
  (uncaught; surrounding `try` catches only `IntegrityError`).
- `kanban.py:860-862` — `alert_status` accepts an arbitrary status string from the request body
  with no allow-list, corrupting the open/resolved state the board depends on.
- `kanban.py:206,238` — `int(issue.get("priority", 4))` raises on an explicit `null` priority;
  one malformed Beads issue fails the entire board render instead of degrading one card.
- `retrieval.py:247-251,268` — the embedding cache key `(model, dim, row_count, max_rowid)` is
  unchanged by in-place re-embedding, so a persistent retriever scores against stale vectors.
  Limited today because `intelligence.recommend` builds a fresh retriever per call.
- `retrieval.py:609-621` — `record_feedback` silently drops decisions for candidates shown only
  in non-message lanes; the caller believes it was recorded.
- `documents.py:843-844` — `_image_words` runs `int()` outside the per-row `try`, so one
  malformed tesseract geometry field aborts the whole extraction.
- `database.py:1878-1898` — `claim_due_followups` is not an atomic claim (no `BEGIN IMMEDIATE`);
  two overlapping processes can both claim the same follow-up and double-remind.
- `database.py` (pervasive) — state mutation and its audit record run in **separate**
  transactions, so a crash between them leaves a committed state change with no audit row.
- `sales_sync.py:400-405` — `next_cursor` falls back to the current cursor, so a provider that
  signals end-of-page by *omitting* the cursor freezes it and re-fetches the same page forever.
- `sales_sync.py:680-683` — a document whose linked deal is unsynced is inserted unlinked with
  no warning.
- `sales_mcp.py:546-552` — the `already_executed` early return precedes the argument-binding
  guard, so reusing an executed `operation_id` with *different* input returns the stale prior
  result instead of rejecting.
- `sales_mcp.py:620-630` — once-only execution relies on a prior `SELECT` with no uniqueness
  constraint on `(company_id, operation_id)`; concurrent executes are a TOCTOU on the ledger.
- `sales_mcp.py:302-401` — `inputSchema` constraints are never enforced server-side; e.g.
  `call_session_complete` substitutes `0` for a `minimum:1` revision.

---

## `pipedrive_mcp.py` — loaded gun, currently unwired

`PipedriveMCPServer.dispatch` (269-296) passes every `tools/call` straight to
`PipedriveClient.call` with **no proposal, approval, or hash check** — including
`pipedrive_create_deal`, `pipedrive_update_deal`, `pipedrive_delete_webhook`. Its tool
descriptions (261) nonetheless advertise that they run "through the approval-aware MailOps
adapter", which is **materially false**. It additionally exposes:

- `_download` (174-203): writes attacker-influenced bytes to any `destination_path` whose
  parent exists, and follows an API-supplied `Location` via `urlopen` with no host allow-listing
  (SSRF, and further redirects unchecked).
- `_upload` (205-237): reads any local `file_path` and ships it to Pipedrive.
- `operation_id` is accepted in every schema but stripped by `public_arguments` and never used —
  no idempotency, so a retried create makes duplicate CRM records.

**Current exposure:** nothing imports this module outside tests, and
`config/crm-integrations.json` contains zero integrations — so it is not reachable today.
But `scripts/pipedrive-mcp-server.sh` exists to launch it as a standalone stdio server, so a
single registration turns it into an unapproved CRM-write plus arbitrary file read/write
primitive. Either gate it through `crm.py`'s approval path or delete the launcher; at minimum,
correct the descriptions.

---

## Verified sound (checked, no defect)

**The approval boundary holds on the mail side, structurally:**
- `outlook.py` has **no send method at all** — the runtime cannot send email; drafts only.
- `move_message` is defined on the connector interface but **has no callers anywhere**.
- `provision_rule` is reached only via `engine.RuleProvisioner.apply`, which returns `[]`
  unless `approved=True` (`engine.py:275-277`).
- Draft creation and category writes are gated behind `EngineOptions` that both default to
  `False`; folder changes are only ever emitted as `MutationProposal`s.

**The approval core is correct:** `agents.py:288-342` — `request_approval`/`decide` are
tenant-scoped, reject non-pending requests, and enforce `argument_hash(arguments) == stored`,
so any edit invalidates the approval. Executors (`sales_mcp.execute`, `callops.execute_outcome`)
act on the **stored** `arguments_json`, not a caller-supplied payload — an executor cannot act
on something other than what was approved. `crm.py:107-162` requires an approved,
revision-bound approval matching integration + tool + argument hash for every non-read tool.

**Autopilots are genuinely review-only:** every check yields alert dicts; none calls
send/move/delete/pay; `run()` reports `outlook_writes: False`.

**Autoresearch is properly sandboxed:** read-only DB handle (`mode=ro` + `PRAGMA query_only`),
no network, `0o600` local outputs, every candidate `awaiting_operator_approval` with
`production_applied=False`; the manifest refuses evaluation if any write/promotion flag is set.

**No SQL injection anywhere.** Independently confirmed by scan and by two reviewers: all values
parameterized; the only `.format()`-built SQL uses generated `?` placeholders, an allow-listed
column set, static fragments, or an internal `PRAGMA user_version` with a hard-coded int.

**Auth:** secret read from env or macOS Keychain, token cached in memory with a 300s expiry
skew, never logged.

**Docs match code:** every command referenced in the `company-mailops` skill docs resolves to a
real `cli.py` subcommand, and the documented board columns exactly match `kanban.COLUMNS`.

---

## CLI, web, and privacy surface

### W1. HIGH — `kanban.py` — the dashboard accepted rebound and cross-site requests *(FIXED)*
`GET /api/session` vended the mutation token to any unauthenticated request, and `_body()`
validated no `Host`/`Origin`/`Sec-Fetch-Site`. A page the operator visits could rebind its
hostname to the loopback socket, become same-origin, read `/api/board`, `/api/documents`,
`/api/field-sales` (every case, sender, invoice number, attachment title), then fetch
`/api/session` for the token and `POST /api/tasks/{id}/move` to close every open case. The
CSP headers do not defend against this — they constrain the served page, not who may call
the API. Fixed by pinning `Host` to the bound address (loopback names interchangeable) and
refusing `Sec-Fetch-Site: cross-site`/`same-site`; verified with a live server.

### W2. HIGH — `privacy.py` — `redact()` missed most real sensitive values *(FIXED)*
`\b\d{8,19}\b` requires a word boundary immediately before the digit run, so it matched only
bare digit strings. Empirically leaked before the fix: `IBAN FR7630006000011234567890189`
(preceded by a letter), `4111-1111-1111-1111` (longest run is 4), `123 456 789`
(space-separated), and `ghp_…`/`Bearer …` tokens. This matters because `redact()` is the
redactor applied to stored previews, case activity, task titles, and audit payloads
(`database.py:1651,1807,2107`; `tasks.py:56-62`), and those flow back out through
`GET /api/board` → the drawer preview.

### W3. MEDIUM-HIGH — `web/app.js:838` — the assignment form hardcodes `approved: true`
`kanban.py:845-858` honours `changes.get("approved")` and `database.py:1764` flips
`routing_status` to `approved`. An operator opening the Activity tab to fix a typo in the
watchers field and submitting records a **sensitive assignment as operator-approved** with
`routing_confidence 1.0`. The CLI equivalent (`cli.py:834 --approved`) is opt-in; the web
surface is not. This is the one open finding that touches the approval boundary directly.

### W4. MEDIUM — `invoices.py:31` — invoice keys omit the vendor
The key is `square:{number}` and the customer-mismatch guard (`database.py:1926`) only fires
when both customers are non-empty, but `extract_customer` returns `""` for most real
subjects. Vendor A's `Facture no 1001 — impayée` and unrelated vendor B's `Invoice #1001
paid` collide on `square:1001`; the `ON CONFLICT` update overwrites state to `paid` and
vendor A's genuinely overdue invoice silently leaves the finance queue.

### W5. MEDIUM — `privacy.py` — `sanitize_audit_payload` skipped lists *(FIXED)*
Lists fell through to the raw `else`, so `{"evidence": [{"token": "ghp_live…"}]}` was stored
verbatim in `audit_events.after_json` while the identical structure under a dict key was
redacted. The `audit` CLI command then printed it.

### W6. MEDIUM — `kanban.py:901,907` — raw request bodies reach the audit trail unredacted
`database.py:1807-1808` redacts `title`, `detail`, and `actor` but stores `json.dumps(metadata)`
untouched, and `saveEdit` POSTs the whole change set. Bank details typed into the task-title
field are persisted unredacted and re-served by `GET /api/tasks/{id}`.

### W7. MEDIUM — `tasks.py:24-32` — a bare date becomes midnight UTC, so tasks are born overdue
`fromisoformat("2026-07-19")` yields `00:00Z` while the guard compares *dates*, so a mail
received at `15:00Z` saying "confirm by 2026-07-19" gets a `due_at` 15 hours in the past —
immediately listed as overdue and reminded on the first run, defeating the `SLA_HOURS`
fallback. The regex also takes the *first* ISO date in `searchable_text`, which in a quoted
reply chain is usually the older message's date.

### W8. MEDIUM-LOW — `beads.py:62` — argv (not shell) injection from the email subject
No `shell=True` anywhere, so this is option injection: a subject of `--dry-run: roof leak`
survives `redact()` and becomes `br create --dry-run: roof leak …`, so `br` parses the
leading token as a flag and the task is mis-created or the sync aborts for that message.
Inserting `--` before the title fixes it.

### W9/W10/W11. LOW
- `kanban.py:97-101` — an empty `due_at` skips validation but still appends `--due ""`.
- `kanban.py` — mutation token compared with `!=` rather than `compare_digest` *(FIXED)*.
- `models.py:74-75` — a message with no `receivedDateTime` silently gets `utc_now()`, so its
  SLA clock restarts every sync and `folders.py:18`'s 14-day archive test can never pass.

### Verified clean in this surface
`speech.py` (argv list, text via stdin, length-capped; no credential material reaches it —
`crm.py:455-465` builds spoken text only from redacted `display_name`/`title`), `voice.py`
(loopback enforced, intents allowlisted, proposals only), `drafts.py` (formats the trusted
template, not user text; all enum members covered), `memory.py` (parameterized LIKE, loopback,
`redact()` on query and excerpts), `folders.py`/`summaries.py` (UTC-normalized comparisons),
`kanban.py:_static` (six hardcoded filenames — no traversal), the document preview path
(content type sniffed and allowlisted, 90s use-capped tickets bound to document + client IP),
and `web/app.js` XSS (`escapeHtml` on every `innerHTML` sink, `safeUrl` https-only on `href`;
the three unescaped interpolations are integer columns). `web/service-worker.js` refuses to
cache `/api/*`.

---

## Dismissed after verification (recorded so they are not re-raised)

- **`callops.py:754` `operation["input"]` KeyError** — *not reachable*. `propose_outcome`
  validates via `SalesActivityInput(**(operation.get("input") or {}))`, and that dataclass
  requires `activity_type` and `subject`, so an operation without `input` is rejected at
  propose time. The propose/execute asymmetry is a robustness nit, not a live crash.
- **`retrieval.py:399` `_rerank` future-leakage string compare** — sound, because
  `received_at` is uniformly stored as normalized `+00:00` isoformat.
- **Unscoped queries over `cases`/`messages`/`task_links`/`invoices`/`autopilot_alerts`** — not
  tenant bugs; those tables have no `company_id` by design (one DB per company).
- **`kanban.py:82` vs `:887` differing column→status maps** — intentional: two different
  backends (Beads CLI vs internal DB board); the `board_column` override preserves `waiting`.
