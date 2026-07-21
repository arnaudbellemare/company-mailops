# MailOps Third-Pass Review — 2026-07-20

> **STATUS: all findings below are fixed** on `fix/review-findings`. Regression
> coverage lives in `tests/test_third_pass_regressions.py` (21 tests); the full
> suite is **224 passing** (was 203). Each fix was reproduced against the pre-fix
> code before being applied — the reproductions are quoted inline below.

Third fresh-eyes pass, run after the wave-1/wave-2 fixes and the three commits
that followed them (`271361b` tiles, `bae2a0b` semantic tags, `8b164cf`/`6c34c95`
DB locks). Reviewed against the prior two passes: **every item here is new.**

The pass deliberately weighted the newest code, on the theory that it had the
least review behind it. That turned out to be exactly where the defects were:
four of the eight non-trivial findings are in `semantic_tags.py`, which had never
been reviewed at all.

---

## HIGH

### H1. `tagging-apply` was undone by the next sync, and split the case from its message
`semantic_tags.apply_suggestions` wrote `topic` + `rule_id='semantic-assist'`,
but `upsert_message`'s `ON CONFLICT(id) DO UPDATE` re-applied the classifier's
verdict, and `engine.process_message` re-classifies unconditionally on every
pass. The launchd `sync` job runs every 900 s over the newest 100 messages, so a
retag reverted inside a quarter hour; `backfill` reverted all of them.

```
1. after first sync   : {'topic': 'Business / Partnerships', 'rule_id': 'fallback-review'}
2. after tagging-apply: {'topic': 'Invoices', 'rule_id': 'semantic-assist'}
3. after next sync    : {'topic': 'Business / Partnerships', 'rule_id': 'fallback-review'}
```

Worse than a no-op: the `cases` topic that `apply_suggestions` also wrote was
*not* reverted, so message and case disagreed permanently, and the audit trail
described a change that no longer existed.

**Fix:** new `message_topic_overrides` table (schema migration 7) written in the
same transaction as the retag, and `StateStore._effective_topic` consulted by
`upsert_message`. The override survives re-classification but retires itself when
the body changes or when a rule outside `ASSIST_OVERRIDABLE_RULE_IDS` starts
claiming the message — a guess never outranks a rule that has learned to place it.
`ASSIST_RULE_IDS` now aliases the store's constant so the write path and the
survival rule cannot drift apart.

### H2. Mixed embedding widths crashed every `tagging-*` command
`retrieval.py` filters `row["dimensions"] == len(query_vector)` on both its numpy
and pure-Python paths — that filter was itself a fix from the first pass.
`semantic_tags.py` reintroduced the defect with no filter at all:

```
CRASH: ValueError all the input array dimensions except for the concatenation axis
must match exactly, but along dimension 1, the array at index 0 has size 4 and the
array at index 2 has size 3
```

Reachable because `EmbeddingIndexer.index` only re-embeds rows whose *content*
changed: re-pulling an Ollama model under the same tag leaves the corpus split
across two widths. Without numpy it was worse — `_cosine` zips mismatched vectors
and returns a silently truncated similarity rather than failing.

**Fix:** `_load_pool` keeps the width the bulk of the corpus agrees on and counts
what it dropped (`_skipped_dimensions`); `_similarities` abstains when the query
width disagrees.

### H3. `redact()` erased business identifiers from the searchable corpus
The IBAN rule was shape-only, and `upsert_message` stores `redact(body_preview)`
— the text that feeds `messages_fts` *and* the embedding index:

```
'Bon de commande PO2024ABCDEF123456 pour le chantier' -> 'Bon de commande [REDACTED_IBAN]pour le chantier'
'Numero de dossier QC2025000123456'                   -> 'Numero de dossier [REDACTED_IBAN]'
```

Purchase orders and file numbers are the tokens this mailbox is searched by, and
they were gone from storage. The rule also swallowed the trailing space, welding
the marker onto the next word and corrupting tokenisation.

**Fix:** the candidate must carry an IBAN-issuing country code and satisfy the
ISO 7064 mod-97 check, making a false positive a ~1-in-9700 event instead of a
routine one. The optional separator now sits *before* each character so a match
always ends on an alphanumeric. Classification was never affected — rules run on
the live message, before redaction.

---

## MEDIUM

- **M4 `deploy-mailops.sh`** copied edited plists over already-loaded labels and
  skipped `bootstrap`, so schedule and environment changes deployed silently and
  took effect only at next logout. Now compares first and re-bootstraps what
  changed.
- **M5 `connect(immediate=True)`** bounded the write-lock wait at **478 s** — 40
  attempts each waiting out a 10 s `busy_timeout`, plus 82 s of backoff. Since
  `AgentSupervisor.seed()` runs at kanban startup, that is indistinguishable to an
  operator from a hung dashboard. Now 4 attempts, ~41 s worst case, with the
  budget asserted in a test.
- **M6** the module docstring described a `tagging-configure` gate that **does not
  exist**; `tagging-apply` writes immediately. Misstating the approval posture of
  a write path is the one documentation error this codebase cannot afford.
  Rewritten to describe what the three commands actually do.
- **M7 `attachment_topic_signals`** let superseded extractions keep voting, and
  treated a lone `due_date` as an invoice signal strong enough to carry a message
  on its own — insurance certificates, permits, and contracts all carry one. Now
  filters `status <> 'superseded'` and requires an invoice number or amount.
- **M8 `pyproject.toml`** declared no package data, so a wheel install shipped no
  `web/` and the dashboard served 404 for `/`, `/app.js`, `/styles.css`. Latent
  (production deploys by rsync) but the project advertises a console script.

## LOW

- **L9** `sanitize_audit_payload` missed `api_key`/`credential`/`authorization`.
  Added — deliberately *not* a bare `key` (would redact `field_key`, `task_key`,
  `case_key`) or bare `auth` (would redact `author`), both now asserted.
- **L10** `cli.py` `tagging_shared = dict(default=None)` was dead. Removed.
- **L11** `run_mailops.sh` PATH omitted `/opt/homebrew/bin` while the dashboard
  plist included it. Harmless only because `documents.py` hardcodes a fallback for
  exactly three binaries; `focr` has none. Now matched, and the parity is asserted.
- **L12** `autopilots.plist` invoked its script directly while the other seven
  used `/bin/zsh` — one `chmod` away from the launchd exit 2 the system review
  already saw once. Now uniform, and asserted across all plists.
- **L13** `apply_suggestions` audited the suggestion's `current_topic` rather than
  the topic actually replaced. Now re-reads inside the transaction.
- **L14** a scan longer than the 10-page rasterization cap reported the cap as its
  page count, so a truncated sweep looked complete. `pdftotext -bbox` emits a
  `<page>` element per page even with no text layer (verified: 14 pages, 0 words
  on a textless PDF), so the real length was already available and discarded —
  now threaded into `_vision_pdf`.
- **L15** the dashboard's network-error retry replayed POSTs. A rejected `fetch`
  cannot distinguish "never arrived" from "arrived, then the server died", so
  `/extract` — the one non-idempotent route, it creates an extraction revision —
  is no longer replayed.

---

## Checked and sound — verified, not assumed

Several of these looked like defects until tested:

- **pdftoppm page ordering.** `sorted()` over `page-1…page-10` would mis-order
  pages and corrupt the citation chain. Tested at the boundary: padding tracks the
  *document's* page count, and the 10-page cap means the unpadded case never
  exceeds 9 files. Correct in both directions.
- **Unread request body on a failed token check** cannot desync the connection:
  `protocol_version` stays HTTP/1.0, so connections close per response.
- **Partially-applied migrations** are safe to re-run — all but #4 are
  `IF NOT EXISTS`, and #4 is special-cased in Python behind `PRAGMA table_info`.
- **The v6→v7 upgrade** was rehearsed against a database built by the pre-fix
  code: migration applies, `integrity_check` ok, re-opening is a no-op.
- Compiles clean under the actual runtime (3.9.6); no bare `except:`, mutable
  default arguments, naive `datetime.now()`, `utcnow`, `assert`, or TODOs; no
  committed secrets.
- The two headline gaps from the system review are genuinely closed: the deployed
  tree is byte-identical to HEAD, and all 8 launchd jobs report last exit 0.

## Still open

Unchanged from the second pass: the deferred-defect list (audit rows in a
separate transaction, attachment replacement with identical name/type/size,
sales-sync cursor freeze, missing `receivedDateTime`, probability `1` ambiguity),
plus the standing decisions — multi-tenant posture, send path, first real CRM
integration, CallOps telephony, CI, and JS tests. `web/app.js` still has no test
coverage, which is why L15 is asserted only by reading.

---

## Post-deploy addendum — H16, found by the production smoke test

Running `tagging-review` against the real 5,807-vector corpus after deploying
printed three `RuntimeWarning`s ahead of its JSON:

```
RuntimeWarning: divide by zero encountered in matmul
RuntimeWarning: overflow encountered in matmul
RuntimeWarning: invalid value encountered in matmul
```

The fixtures never surfaced this — they are too small to take numpy's vectorized
path. An audit of all 5,807 production vectors found **no** NaN, inf, zero-norm,
or blob-length problem (max component 0.204), and `np.errstate(all="raise")`
pinned the flags to `self._matrix @ query` itself, with both operands verified
finite. It is numpy 2.0.2's SIMD matmul on arm64 raising FPU status flags from
its padding lanes. The arithmetic was never wrong — the BLAS result agrees with
`np.einsum`, an explicit row-wise sum, and the pure-Python `_cosine` to within
1e-16, and the cosines land in a sane 0.153–0.637.

So the output was correct and the warnings were noise — but noise printed on
every run, ahead of the JSON an operator is meant to trust, and destined for
`var/log/*.error.log` if the command is ever scheduled.

`retrieval.py:298-300` already had the right pattern for this
(`np.errstate` + `nan_to_num` on the scores); `semantic_tags.py` had diverged
from it, which is the same root cause as H2. It now matches. Suppressing the
spurious flag is deliberately *not* the same as trusting the result: scores are
still sanitised, and a genuinely non-finite score becomes -1.0, sorting below
`MIN_SIMILARITY` so the assist abstains instead of letting NaN poison `argsort`'s
ordering — a latent correctness bug the old code would have hit silently.

**Lesson worth keeping:** two of this pass's findings (H2 and H16) are
`semantic_tags.py` diverging from a pattern `retrieval.py` had already been fixed
into. New code that reimplements an existing lane should be diffed against it.

## Post-deploy addendum 2 — L17, backup retention

Flagged during the deploy: the volume had fallen from 9.1 GB free to 3.4 GB
(99% full), with `backups/` holding 1.2 GB. Three compounding causes:

1. **Retention globbed one prefix.** `find -name 'mailops-*.db' -delete` never
   matched the `pre-migration-*.db` copies — which the deploy step added in
   `5bb6cf6`, i.e. a regression introduced by this very review pass. Two deploys
   had already left 514 MB that nothing would ever reclaim.
2. **Only the `.db` was deleted.** `sqlite3 .backup` leaves the copy in WAL mode,
   so a `-wal` and `-shm` land beside it; retention removed neither. Production
   held six orphaned sidecars.
3. **A day-based cap on a growing database.** The database gained 40 MB/day
   (217 → 257 MB inside 24 h). Fourteen days of that is ~3.4 GB — effectively all
   the remaining disk.

**Fix.** Retention is now primarily a **size** cap (1200 MB) with age as a
secondary bound (5 days), pruning oldest-first across *every* artifact in the
directory regardless of prefix. Backups are converted out of WAL mode
(`wal_checkpoint(TRUNCATE)` then `journal_mode=DELETE`) so SQLite removes the
sidecars itself, with a belt-and-braces sweep for the `-shm` that reopening the
file to verify it recreates. A free-space floor (1024 MB) makes the job **refuse**
rather than run the volume dry — a backup that fills the disk is worse than one
that never started — and pruning never removes the last remaining copy. The
deploy now takes a pre-migration copy only when the schema is actually behind,
instead of a quarter gigabyte on every deploy.

Thresholds are environment-overridable (`MAILOPS_VAR`,
`MAILOPS_BACKUP_MAX_TOTAL_MB`, …), which is what makes the six new tests able to
drive the real script against a temporary directory.

**Note on the trade-off:** a size cap means recovery depth shrinks as the database
grows — at 500 MB/copy the 1200 MB budget holds two. That is deliberate on a
volume this tight, but it is a real reduction in coverage, and the honest fix is
more disk, not a larger cap.

**Two follow-ups that only running it against production revealed**, both now
fixed and tested:

- The orphan sweep only caught sidecars whose `.db` was already gone, so a
  *retained* legacy copy kept its `-wal`/`-shm` — and stayed in WAL mode, meaning
  restoring it by copying the `.db` alone would silently discard whatever the
  `-wal` held. Every retained file is now checkpointed, converted, and
  integrity-checked once (`cca9c2f`).
- That conversion refreshed mtimes, and since both retention passes order by
  mtime, the very next run pruned a backup taken minutes earlier while keeping
  one from midday. Conversion now preserves the timestamp (`a3b7a59`): retention
  order is a property of when a backup was taken, not of when maintenance last
  touched the file.

Final production state: 4 copies, 1028 MB of the 1200 MB budget, zero sidecars,
every copy `journal_mode=delete` with `integrity_check=ok` and a readable message
count.

## Post-deploy addendum 3 — the document viewer, and H18 behind it

Two findings surfaced from one complaint ("the PDFs aren't loading").

### The viewer
The browser's built-in PDF plugin loads, paints its backdrop and never renders a
page inside the evidence pane. Three attempts to coax it failed, and the
diagnostic harness built to isolate the responsible header was worthless: the
browser available here downloads PDFs rather than displaying them, so it rendered
every variant blank regardless. The decisive clue had been on screen the whole
time — the *tile thumbnail* for the same document rendered correctly, so poppler
read those bytes without complaint and only the plugin refused.

Server-side page images fixed the symptom but read one page at a time, with no
text layer, soft zoom past ~2x, and ~1 MB of disk per page viewed (13 MB after a
handful of pages, on a volume that had been at 99%).

`pdfjs-dist` 6.1.200 (Apache-2.0) is now vendored and driven directly: canvas
render, continuous scroll, lazily per page with aspect ratios reserved up front,
zoom that re-renders rather than upscales. Two things follow from owning the
render — a real text layer, so the evidence can be selected and searched, and a
per-page highlight, so a fact's bbox lands on the page it came from. Only images
could show that before.

Vendored narrow at 2.4 MB: engine, worker, standard fonts. Omitted: cmaps (CJK),
the WebAssembly decoders — so the shell policy still needs no `unsafe-eval` or
`wasm-unsafe-eval`, only `worker-src 'self'` — and `quickjs-eval`, which runs
JavaScript embedded in a PDF and has no business in a viewer for untrusted
attachments. The tarball was checked against the registry's sha512 before
extraction and that hash is recorded in `VERSION`. The server-side renderer and
its megabyte page cache are gone; only 4–11 KB tile thumbnails persist.

One trap worth remembering: the first attempt handed the `<img>` a `blob:` URL
and it silently never decoded — no console error, no failed request — because the
shell is served `img-src 'self' data:`. A CSP refusal on an image is invisible.

### H18. The dashboard held an expired Graph token until restarted
Verifying the viewer kept failing with `401 InvalidAuthenticationToken: Lifetime
validation failed, the token is expired`, while a fresh process fetched the same
attachment in 0.8 s. The provider counted token lifetime with `time.monotonic`,
which on macOS does not advance while the machine sleeps — so a laptop that
sleeps wakes holding a token the cache still believes is fresh and Microsoft has
already expired, and stays that way until the service restarts. That is why it
presented as intermittent.

Fixed twice over: lifetimes are tracked on the wall clock they are issued in, and
a 401 now invalidates the cached token and retries once, because the issuer is
authoritative about its own tokens and our arithmetic is not. A second 401
surfaces rather than looping. Both request paths are covered.

Suite: **252 passing**.
