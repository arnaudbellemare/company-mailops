# MailOps System Review — what it does, and what's missing — 2026-07-19

Companion to the two defect reviews (`mailops-fresh-eyes-review` and
`mailops-second-pass-review`). This one maps the **functional surface** and names the
gaps between "the code works" and "the product is complete."

Scale: ~15,600 lines across 25 Python modules (stdlib-only, Python 3.9), a vanilla-JS
web dashboard, 186 tests, 60+ CLI subcommands, 6 launchd services, 5 installed agent
skills, and 3 MCP server surfaces.

---

## 1. What the system is

A **local-first, approval-first email-operations suite** for Gestion Velora: it reads a
shared Outlook mailbox through Microsoft Graph, turns messages into classified cases,
tasks, invoice states, and follow-ups, keeps every consequential action (send, move,
delete, pay, commit, call, CRM write) behind an operator approval bound to the exact
arguments, and exposes the whole thing to coding agents (Claude/Codex) through skills
and MCP servers, and to the operator through a localhost Kanban dashboard.

Design invariants, all verified structurally:
- **The runtime cannot send email** — `outlook.py` has no send method; drafts only.
- **Approvals are hash-bound** — executors act on stored arguments, never caller input.
- **One database per company**; sales/call/document layers additionally company-scoped.
- **Nothing leaves the machine** — embeddings, reranking, OCR, and TTS are loopback
  Ollama / local binaries; no cloud inference anywhere.

## 2. Subsystem map

| Subsystem | Modules | What it does |
|---|---|---|
| Mail engine | `outlook, engine, rules, models` | Graph sync (fixture + live), rule classification (FR/EN), category/task/draft proposals, sent-mail as context only |
| Cases & board | `database, tasks, beads, kanban` | Conversation cases, Beads task store (`br` CLI), task links, follow-up claims, 5-column board |
| Finance | `invoices, database` | Invoice events keyed `square:{n}`, state machine (unpaid/paid/overdue/needs_review), amount+customer mismatch guards |
| Documents | `documents` | Attachment sync w/ revisions, ticketed previews, extraction: `pdftotext-bbox` → `tesseract-tsv` → FrankenOCR → **vision OCR (new, live)**; facts w/ bbox + review workflow |
| Intelligence | `intelligence, drafts, retrieval, memory` | Playbooks + autonomy tiers, bilingual draft templates, hybrid retrieval (BM25 + local embeddings + case graph) with leakage counters, evidence lanes |
| Agents & approvals | `agents, playbooks` | 3 roles w/ budgets (runs/calls/cost), hash-bound approval requests, routine assignments, supervised playbook promotion |
| Autopilots | `autopilots` | 7 review-only checks (waiting-48h, overdue invoices, contractor, Monday board, safety, insurance expiry, client follow-ups); alerts only, `outlook_writes: False` |
| Sales & CRM | `sales, sales_sync, sales_mcp, crm, crm_mcp, crm_capabilities, pipedrive_mcp` | Tenant-scoped people/deals/activities, delta+webhook sync w/ conflict ledger, outbound queue w/ ID translation, capability contracts, approval-bound writes |
| CallOps | `callops` | Call sessions: propose→approve→media_ready→transcripts→outcome, consent-gated recording w/ retention, DNC attestation, allowed-hours window |
| Voice | `voice, speech` | Loopback voice-commander bridge (proposals only), local `say` TTS |
| Dashboard | `kanban` server + `web/` | Localhost HTTP: board/documents/field-sales/agents APIs, mutation token + Host/origin guard, CSP, ticketed previews |
| Ops | `cli` (60+ cmds), `scripts/`, `config/launchd/` (6 jobs), skills ×5, MCP ×3 | Full operator surface |
| Research | `autoresearch` | Sandboxed (read-only DB, no network) rule-candidate evaluation, promotion gated on human approval |

## 3. Verified working (this session)

- 186 tests green; all modules compile; CLI boots.
- Dashboard against the **real DB**: 46 cards, 48 documents; rebound/cross-site requests 403.
- Vision OCR **live end-to-end**: `frob/unlimited-ocr:Q8_0` via loopback Ollama, grounded
  `text [x1,y1,x2,y2]` output parsed into citable line-level facts, 1.3 s/image on the M4;
  enabled in the live DB via the new audited `document-ocr-configure`.
- Approval core, no-send guarantee, SQL parameterization: verified in the defect passes.

## 4. What's missing to be complete

### 4.1 CRITICAL — production runs yesterday's code
The launchd services set `PYTHONPATH=~/Library/Application Support/GestionVeloraMailOps`
and import the **deployed copy**, which is from **Jul 18** — it predates every fix from
both review passes (no `REDACTED_IBAN`, no origin guard, no `callops.py` at all). The
kanban dashboard **currently running on :8765 is the unguarded, unfixed build**.
Meanwhile ~40 fixes sit **uncommitted** in the repo working tree.

To close: commit to `fix/review-findings` → merge → **a deploy step** (rsync repo →
App Support, restart launchd jobs). No deploy script exists; `scripts/` has run/sync
helpers but nothing that ships the package. This is the single biggest gap: everything
above is only *true of the repo*, not of what's running.

### 4.2 Operational health
- **Autopilots job is failing** (launchd exit 2): log shows repeated
  `database is locked` and `disk I/O error`. The I/O errors line up with the disk-full
  event; the lock errors indicate contention between concurrent services — repo code
  sets WAL + `busy_timeout=10000`, but the **stale deployed copy predates the
  busy_timeout fix**, so redeploying likely cures it. Verify after deploy.
- **Disk**: 9.1 GB free after the model pull. No routine DB backup job exists
  (only pre-migration backups). A nightly copy of `var/mailops.db` is cheap insurance.
- **No CI**: 186 tests, nothing runs them automatically. Even a pre-commit hook or a
  single GitHub Action (if the repo gets a remote) closes this.

### 4.3 Functional gaps (by subsystem)
- **Send path — deliberately absent.** Approved `reply.send` actions have no executor;
  the human sends from Outlook. If "complete" ever means send-on-approval, an executor
  bound to the stored approval hash is the shape — but absence is a defensible design.
- **CRM: zero live integrations.** `config/crm-integrations.json` is empty; the whole
  sync/conflict/outbound machinery has never run against a real provider. Pipedrive
  adapter exists but is standalone (writes now refused). Completing field sales =
  registering one real integration and running reconciliation in production.
- **CallOps: no telephony.** The state machine, consent, retention, and approval
  gating are done, but nothing places or answers a call ("attach an approved SIP
  trunk" is aspirational). `docs/callops-voice-provider.md` sketches the provider.
- **Vision OCR: images only.** Scanned PDFs still dead-end (pdftotext finds no text →
  FrankenOCR not installed → vision lane refuses non-images). A rasterize step
  (`pdftoppm`, already in poppler alongside pdftotext) per page would route scanned
  PDFs through the vision lane with correct page numbers. Today `pages` is always 1.
- **Retrieval: embedding index isn't scheduled.** `retrieval-index` must be run by
  hand; no launchd job covers it, so semantic search silently lags the mailbox.
- **Dashboard token UX**: the mutation token is per-process — every restart logs the
  browser out silently; the UI has no re-fetch-token flow beyond page reload.
- **New CLI command not yet in docs/skills**: `document-ocr-configure` (and the
  citable/uncitable fact distinction) isn't described in `docs/` or the installed
  `company-mailops` skill, which otherwise match the CLI exactly.

### 4.4 Known deferred defects (documented, deliberate)
From the second-pass review, still open by choice: audit rows commit in a separate
transaction from state changes; attachment replacement with identical name/type/size
is undetectable without a content hash; sales-sync cursor freeze on omitted cursor
(contract forbids changing semantics); missing `receivedDateTime` falls back to
`utc_now()`; probability `1` ambiguity. Plus: `redact()` deliberately does not touch
email addresses.

### 4.5 Test-coverage distribution
Strong: sales (sync/mcp/capabilities), documents, callops, engine fixtures, the 63
regression tests. Thin/absent: **`web/app.js` (no JS tests at all)**, `voice.py`,
`speech.py`, `memory.py`, `summaries.py`, `dashboard.py`, live-Graph paths (fixture
client only — reasonable), and the launchd/ops layer.

### 4.6 Multi-tenant posture (decide, then enforce)
The codebase is half-way between "one DB per company" (mail core, no `company_id`)
and "shared DB multi-tenant" (sales/call/document layers, scoped and constrained).
Both defect passes found latent traps at the seam. Either commit to one-DB-per-company
(then the sales-layer scoping is belt-and-braces) or add tenant columns to the mail
core (a migration project). Drifting between the two is where the next tenant bug
comes from.

### 4.7 Status update (same night)

Items 4.1–4.3's quick wins are **done**: three fix commits plus repo-root widening are
deployed via `scripts/deploy-mailops.sh` (tests gate the deploy; scripts/config ship
too; only the resident kanban service is force-restarted). Nightly integrity-checked
DB backup (02:30, 14-day retention — first run verified, 217 MB) and nightly
`retrieval-index` (03:00) are installed. Scanned PDFs now rasterize into the vision
lane (10-page cap) with correct page numbers. Docs and the `company-mailops` skill
describe the OCR lane and citability rules; the installed skill copy is synced.

Known wrinkle, accepted: if kanban's process start races a long DB operation, its
startup seed can exceed the 10 s busy timeout and the first spawn dies; launchd
relaunches it and the service comes up healthy. Observed only when a deploy restart
coincided with a manually triggered backup; the nightly schedule does not reproduce it.

Still open: the decisions (multi-tenant posture, send path, CRM integration), CallOps
telephony, CI, JS tests, and the deliberate deferred-defect list.

## 5. Suggested order of work

1. **Commit + deploy + restart services** (closes 4.1, likely cures the autopilot
   failures in 4.2) — everything else is moot while production runs the old build.
2. Verify autopilots go green; add the nightly DB backup job.
3. Schedule `retrieval-index`; add PDF rasterization to the vision lane.
4. Update `docs/` + `company-mailops` skill for the OCR lane and new command.
5. Register the first real CRM integration (or descope field sales for now).
6. Decide the multi-tenant posture; write it down in `docs/architecture.md`.
7. CI (even minimal), then the deferred-defect list as appetite allows.
