# MailOps Fresh-Eyes Review — 2026-07-19

> **STATUS UPDATE (same day):** All findings below have been fixed on branch
> `fix/review-findings` (commits `b9f4df1` wave 1, `5e8cf1a` wave 2, plus the outbound
> relation-ID translation follow-up). Full test suite (142 tests) passing after each wave.
> One deliberate deferral: `sales.py` `ENTITY_TABLES["stage"]` generic lookup remains
> keyed by stage_id alone (read-only usage; composite-key scoping was applied where it
> mattered, in sales_sync's record/update/lookup paths).

Full-codebase review of `velora_mailops` (37 Python modules + web UI), performed by 8 parallel
deep-review agents with orchestrator spot-verification. Target runtime: Python 3.9.
Every finding below was verified against source; several were reproduced empirically on 3.9.6.

**Overall:** the mechanical foundations are solid — all modules compile and import on 3.9,
every INSERT column/placeholder count matches the schema, SQL is fully parameterized (no
injection), datetimes are uniformly tz-aware, static file serving is whitelist-based, and the
approval gating for protected operations has no bypass in the sales/callops MCP surfaces.
The defects concentrate in: **CRM sync correctness**, **one destructive migration**, **regex
classification**, and **idempotency/retry paths**. No test suite and no git repo — both worth
fixing before touching anything below.

Severity counts: **11 high / ~24 medium / ~30 low**.

---

## HIGH severity

### H1. database.py:1109 — Migration 4 bricks legacy DBs permanently
`DOCUMENT_WORKSPACE_SCHEMA_MIGRATION_4` uses a bare `ALTER TABLE messages ADD COLUMN
has_attachments` (not idempotent) and creates an index on `source_folder` — but it runs
*before* the legacy-column shims at database.py:1445-1457. On a pre-`source_folder` DB the
ALTER commits, the CREATE INDEX fails, version 4 is never recorded, and every subsequent
startup dies with "duplicate column name: has_attachments". Permanent startup failure until
manual DB surgery. Fix: make the ALTER conditional (check `PRAGMA table_info`) and/or run the
shims before migrations.

### H2. sales_sync.py:231-247 — Outbound CRM writes never store the remote ID
`execute_outbound` discards the provider's returned ID and never calls `set_external_ref`.
Consequences: (a) the next inbound delta can't match the remote record to its local twin →
**duplicate local record**; (b) re-enqueueing the same record issues another provider
`create` → **duplicate remote record**; (c) `payload_hash` baselines are never refreshed, so
when the provider echoes our own edit back, `_has_conflict` sees "both changed" → **spurious
conflict on every locally-originated edit**.

### H3. sales_sync.py:512-538 — Inbound deals/leads/activities use raw provider IDs
Relation fields (`pipeline_id`, `stage_id`, `person_id`, `organization_id`, `deal_id`,
`lead_id`) are passed through without `sales_external_refs` translation (unlike the `stage`
and `document` branches, which do translate). Remote deal creation fails with "Unknown
pipeline stage" (or `KeyError` if unmapped); updates write external stage IDs into local FK
columns. Inbound deal/lead/activity sync is effectively broken.

### H4. sales_sync.py:143-176 — Non-transactional inbound apply corrupts records
Multi-step apply (update record → channels → `set_external_ref` → provenance) runs as
separate autocommits. Two remote persons sharing an email: person B resolves by email onto
person A's local record, `_update_local` overwrites A's fields with B's data, *then*
`set_external_ref` raises "already mapped" — the op is marked failed but A permanently holds
B's data, with no conflict record.

### H5. intelligence.py:188 — "unpaid"/"impayé" select the *payment-confirmed* playbook
`re.search(r"paid|payé|...", text)` has no word boundaries: "un**paid**"/"im**payé**e" match,
so overdue-invoice emails — the core use case — get the `payment-confirmed` playbook, wrong
recommendation, and wrong missing-fact list. Mirrored in autoresearch.py:416, so the offline
eval reproduces rather than detects it. Fix: `\b(?<!un)paid\b` / word-boundary + negative
lookbehind patterns.

### H6. tasks.py:23-25 — Calendar-invalid date in any email stalls the whole sync
`\b(20\d{2}-\d{2}-\d{2})\b` matches tokens like `2025-13-01` (reference numbers), and
`datetime.fromisoformat` raises uncaught → `engine.run()` aborts. The message stays in the
inbox, so **every subsequent graph-sync fails at the same message** — a deterministic,
recurring pipeline stall. Reproduced on 3.9.6. Fix: try/except around the parse, fall back to
SLA-based due date.

### H7. documents.py:297-355 — Every sync run wipes reviewed extractions
`reconcile_message` compares stored `document_revision` against `provider:<etag>`, but
`mark_inspected` rewrites the revision to `sha256:<digest>` — the namespaces can never match
again, so `changed` is always True and each engine run marks all extractions and
human-**approved** facts `superseded`. Operator reviews an invoice; the next hourly sync
silently reverts it to "review". Fix: compare against the stored `provider_revision` column
(which the SELECT doesn't even fetch).

### H8. callops.py:657-696 — Approved outcome execution is not exactly-once
Side effects (Beads upserts, CRM `create_activity` with a random `activity_id`, no dedupe)
run before the proposal is marked executed. If the 2nd of two operations fails, the proposal
stays `pending` and a retry re-creates the 1st activity → duplicate CRM activities under a
flow whose contract is exactly-once.

### H9. web/app.js:858,877 — Edit drawer shifts due dates by the local UTC offset
`openEditor` fills the `datetime-local` input with a UTC string; `saveEdit` re-parses it as
local time. In Montreal (UTC-4), opening Edit and clicking Save without touching the date
pushes the due date 4 hours later — every cycle, silently, also changing the server's
triage/today column computation.

### H10. pipedrive_mcp.py:107-116,230 — Auth cannot succeed against the default host
Only `Authorization: Bearer` is sent, against default `https://api.pipedrive.com`. Pipedrive
API tokens require `x-api-token`/query param; OAuth tokens require the company-domain host.
With the default config every call 401s regardless of credential type.

### H11. pipedrive_mcp.py:125-136 — Access token leaks across the download redirect
`GET /files/{id}/download` 302s to a presigned storage URL; urllib re-sends the
`Authorization` header to the redirect target. The CRM token is leaked to third-party
storage, and S3 rejects the mixed-auth request (400) so downloads also fail.

---

## MEDIUM severity (by subsystem)

### Sales sync (sales_sync.py, sales.py, sales_mcp.py)
- **:617-619** Pop-then-get bug in stage probability normalization → divide-by-1 miss →
  `CHECK(probability <= 1.0)` violation → every stage create fails when the provider field
  isn't literally named `deal_probability`.
- **:526 + updates** Percent→fraction normalization absent for deal create and all update
  paths → 0-100-scale providers fail the CHECK constraint.
- **sales.py:17** `ENTITY_TABLES["stage"]` keys by `(company_id, stage_id)` but the real PK is
  composite with `pipeline_id` → generic update/tombstone mutates the same-named stage in
  *every* pipeline.
- **:705-713** Conflict detection silently disabled when `metadata.local_hash` is absent
  (any ref not created by `apply_remote` itself) → concurrent local edits silently overwritten.
- **:627-668** `_update_local` drops non-column canonical fields (address, custom fields) and
  never updates person email channels → remote email changes never land, while the op reports
  "succeeded".
- **:274-286** `resolve_conflict` marks the conflict resolved but only enqueues (never
  executes) the outbound push; baselines aren't updated → decision silently lost, identical
  conflict reopens.
- **:119-131** Replay guard raises before the try block → same-version/different-content
  redelivery wedges the sync cursor permanently on that record.
- **sales_mcp.py:623-630** Pre-check returns a pre-existing record without comparing it to the
  approved input → an approved create can silently not happen while the audit log records
  success.

### Callops (callops.py, voice.py)
- **:585-601 vs :658-679** Validation asymmetry: `due_at: "next Tuesday"` or
  `priority: "high"` passes proposal+approval, then every execution raises — approved op stuck
  forever (no failed/superseded path). Bonus: string `labels` iterated per-character.
- **:342-389** Transcript replay comparator uses original-cased `speaker_role` while insert
  stored lower-cased → legitimate idempotent retries rejected as "different segments".
- **:21,502** `ringing`/`failed`/`cancelled` states are declared but unreachable — a rejected
  session approval leaves a permanent `proposed` zombie; no abort path exists.
- **:545-566** Transcript-spoken emails are offered as identity candidates to *every*
  participant — the agent can be auto-resolved to the customer's person record (confidence
  0.95, single candidate → auto-apply).
- **:453-480** Recording file written before the DB insert with a racy dedupe check → orphan
  audio files invisible to the retention purge.
- **voice.py:113** Python 3.9: `except TimeoutError` doesn't catch `socket.timeout` (alias
  only from 3.10) → read-phase timeouts escape the intended error wrapper. Same bug in
  **retrieval.py:87-89**.

### CRM layer (crm.py, crm_mcp.py, crm_capabilities.py, pipedrive_mcp.py)
- **crm.py:147-159** MCP `isError: true` tool results recorded as successful executions →
  approval permanently consumed, retries replay the cached failure forever.
- **crm_mcp.py:156-172** Subprocess leaked when the MCP handshake fails (`__exit__` skipped).
- **crm_mcp.py:167,196-224** stderr pipe never drained during requests → chatty servers
  deadlock into timeouts.
- **pipedrive_mcp.py:100-104** `urlencode` serializes Python `True`/`None` literally →
  boolean/null query filters rejected by the API.
- **pipedrive_mcp.py** No 429/rate-limit handling anywhere → bulk sync fails hard mid-run.
- **crm_capabilities.py:162-183** Name-heuristic fallback classifies `find_and_purge_contacts`
  as read-only (write-verb list omits purge/archive/merge/revoke) → destructive tool runs with
  zero approval.

### Retrieval / documents (retrieval.py, documents.py)
- **retrieval.py:246-262** numpy semantic path lacks the dimension filter the fallback has →
  mixed-dimension vectors crash the whole `retrieve()` instead of degrading.
- **retrieval.py:127-131** `index(limit=N)` orders ascending and limits in SQL → re-scans the
  same oldest-N window forever; new mail never gets embeddings.

### Autopilots / agents (agents.py, autopilots.py)
- **agents.py:123-132** `seed()` runs on every process start and `ON CONFLICT DO UPDATE`s
  role/cadence → operator routine changes silently reverted by the very next CLI command.
- **autopilots.py:71-116** Follow-up/contractor/safety checks join
  `task_links.dedupe_key = cases.case_key`, but rule-derived keys (`square:{invoice}`) differ
  from conversation case keys → 48-h follow-ups and "critical" safety escalations silently
  never fire for those cases.

### Autoresearch (autoresearch.py)
- **:393-438** The "production-baseline" candidate doesn't reproduce production routing or
  playbook logic → baseline scored artificially low, champion/keep decisions corrupted.
- **:274-279** Invoice-state pseudo-labels derived from the classifier under evaluation but
  marked `trusted_invoice_event` → circular labels; invoice-vocabulary improvements can never
  pass the no-regression gate.

### Web UI (kanban.py, web/app.js)
- **kanban.py:963** Token-less CSP `sandbox` directive blocks the browser's script-driven PDF
  viewer → secure PDF preview renders blank.
- **app.js:939** 60-s auto-refresh re-renders the open detail drawer → mid-keystroke loss of
  unsaved assignment-form input.
- **app.js:641-642** Mobile Docs search re-renders and drops focus every keystroke (focus
  restore only covers the other search field).
- **app.js:62-68** Mutation token cached for page lifetime; server restart → every mutation
  403s until hard reload while auto-refresh keeps the board looking live.

### Engine / rules (rules.py, drafts.py)
- **rules.py:38** Fallback invoice pattern matches "No 12 Main Street" → task_key `square:12`
  collides across unrelated emails; tasks overwritten, bogus invoices recorded, possible
  collision with a real Square invoice #12.
- **drafts.py:51** Whitespace-only sender display name → `" ".split()[0]` IndexError aborts
  the whole sync run (reproduced).
- **tasks.py:23-26** First ISO date found anywhere (incl. quoted history) becomes the due
  date with no future check → instantly-overdue tasks and false follow-up pressure.

---

## LOW severity (abridged — see agent transcripts for full detail)

- database.py: rebuild drops `messages_attachment_source` index without recreating it;
  `DROP TABLE messages` under `foreign_keys=ON` would cascade-wipe attachment evidence on the
  legacy-index rebuild path; lexicographic ISO comparisons unsafe under mixed UTC offsets
  (latent — all current sources emit Z); check-then-insert race in `upsert_autopilot_alert`.
- models.py:70: Python 3.9 `fromisoformat` rejects 7-digit fractional seconds that Graph can
  emit in some fields (latent).
- summaries.py / dashboard cutoffs: same mixed-offset lexicographic comparison issue.
- engine.py:155 + FixtureOutlookClient: `--apply-categories` KeyErrors on message IDs from a
  previous fixture load.
- `__main__.py`: module-level `raise SystemExit(main())` without an import guard — importing
  it (pytest collection) executes the CLI and kills the process.
- callops.py: revision/sequence computed outside the write txn (IntegrityError under
  concurrency); approval created before session INSERT (orphan approvals); unconditional
  success reports ignoring rowcount; consent revocation orphans stored recordings
  (compliance gap); deleted-person filter missing on spoken-email identity query;
  `TypeError` from `SalesActivityInput` surfaces as opaque -32603; MCP requires evidence for
  consent *denial* though the domain layer allows none.
- voice.py:48: loopback guard bypassable via URL userinfo (`http://127.0.0.1:@evil.com/`).
- crm.py:130-159: TOCTOU race allows double execution of one approved write; crm_mcp.py:
  `tools/list` pagination ignored; EOF busy-spin; pipedrive download/upload lack HTTPError
  detail handling.
- retrieval.py: embedding cache never invalidated + full vector table re-read per query
  (O(corpus) per call); redacted query vs unredacted index (long identifiers can't match);
  feedback lane bookkeeping collides / mis-keys non-message candidates.
- documents.py: `subprocess.TimeoutExpired` uncaught (no OCR fallback); transient sync failure
  downgrades `verified` attachments; `task_links` LEFT JOIN fan-out duplicates document cards.
- sales_sync.py: replayed conflict returns empty `conflict_id`; `:invalid:` operations can
  never be retried; sales_mcp.py: protocol errors respond with `id: null`.
- autopilots.py:189: `next_run_at` computed from definition hours, not effective cadence
  (display-only); dashboard.py:137: duplicate cases in "Highest-priority" list.
- kanban.py:938: `.webmanifest` served as `application/octet-stream` on 3.9 + nosniff →
  Safari PWA install may break; app.js: failed move leaves drawer select stale; filter-count
  span click flashes the popover open/closed.

---

## Verified sound (worth knowing)

- All INSERT column/placeholder counts across database.py, sales.py, callops.py, voice.py
  match schemas (checked column-by-column).
- No SQL injection anywhere: dynamic SQL uses whitelisted keys, `?` placeholders, and
  `PRAGMA table_info`-validated column names.
- No connection/cursor leaks; `schema_migrate.py` backs up *before* migrations run.
- Approval gating: `sales.record.write`, `crm.tool.call`, `call.session.start`,
  `call.outcome.commit` are all in `ALWAYS_APPROVAL_ACTIONS`; hash-bound approvals verified
  on execute; no bypass found in MCP surfaces.
- All 22 sales MCP tools and all 10 kanban web API endpoints match their handlers/consumers.
- Kanban static serving is whitelist-exact (no traversal); service-worker precache list
  matches actual files; ThreadingHTTPServer + per-call SQLite connections is safe.
- CLI argparse wiring mechanically verified: no missing-attribute or wrong-signature bugs.
- No Python 3.10+ syntax; `Z`-suffix `fromisoformat` workarounds correctly applied
  (except the two `socket.timeout` catches noted above).
