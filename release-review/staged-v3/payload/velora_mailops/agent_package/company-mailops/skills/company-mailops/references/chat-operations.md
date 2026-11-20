# Chat operations

Portable installations resolve the active tenant from `company-mailops` configuration.
Use `company-mailops health` for connectors and the shared `company-mailops-sales`
MCP for conversational work. Developer/source checkouts may still run the lower-level
CLI with an explicit database and company.

## Read operations

```bash
python3 -m velora_mailops --db "$DB" --company "$COMPANY" mail-sync-status
```

The normal mail path is cursor-based and provider-driven. It consumes only
new/changed messages, updates the Company OS case/evidence store, and retains
provider removals as local tombstones. It does not change Outlook categories,
folders, read state, drafts, or sent mail.

```bash
python3 -m velora_mailops --db "$DB" --company "$COMPANY" mail-sync --mailbox "$MAILBOX"
```

`mail-sync` returns a stable JSON envelope with the company, provider, folder
counts, cursor fingerprints, warnings, and sync status. The opaque provider
cursor is stored locally and is never printed. Use `--full` only to restart a
provider delta bootstrap; it does not delete local evidence. The older
`graph-sync` command remains available for bounded listing and migration work.

The portable `company-mailops-sales` MCP exposes the same boundary through
`mail_sync_run`, `mail_sync_status_get`, and the `mailops://mail/sync` resource.
Those calls use the tenant's configured provider and mailbox; callers do not
provide credentials, provider cursors, or a second mailbox listing.

```bash
python3 -m velora_mailops --db "$DB" --company "$COMPANY" executive-dashboard --json
python3 -m velora_mailops --db "$DB" --company "$COMPANY" board-json --workspace "$WORKSPACE" --summary
python3 -m velora_mailops --db "$DB" --company "$COMPANY" cases --limit 100
python3 -m velora_mailops --db "$DB" --company "$COMPANY" memory-search --query "search terms" --limit 10
python3 -m velora_mailops --db "$DB" --company "$COMPANY" autopilot-alerts --status open
python3 -m velora_mailops --db "$DB" --company "$COMPANY" agents-status
python3 -m velora_mailops --db "$DB" --company "$COMPANY" supervision-report
python3 -m velora_mailops --db "$DB" --company "$COMPANY" agent-playbooks
python3 -m velora_mailops --db "$DB" --company "$COMPANY" evidence-bundle --query "question" --case "CASE_KEY"
python3 -m velora_mailops --db "$DB" --company "$COMPANY" retrieval-search --query "request and known facts" --message-id "MESSAGE_ID" --case "CASE_KEY"
python3 -m velora_mailops --db "$DB" --company "$COMPANY" client-list --workspace "$WORKSPACE"
python3 -m velora_mailops --db "$DB" --company "$COMPANY" client-show --workspace "$WORKSPACE" --journey "JOURNEY_ID"
```

Use the Outlook connector for current message/thread content. Sent Items are evidence for tone and precedent, not new tasks.

After showing retrieval choices, record only deliberate feedback:

```bash
python3 -m velora_mailops --db "$DB" --company "$COMPANY" retrieval-feedback --query-id "RETRIEVAL_ID" --selected "MESSAGE_ID" --rejected "OTHER_ID" --draft-edit-ratio 0.12 --by "Operator"
python3 -m velora_mailops --db "$DB" --company "$COMPANY" retrieval-feedback --query-id "RETRIEVAL_ID" --none-useful --by "Operator"
```

Never present a `style_precedent` as business-fact evidence. Show citations and warnings from each lane.

## Case and Beads operations

```bash
python3 -m velora_mailops --db "$DB" --company "$COMPANY" task-move --workspace "$WORKSPACE" --id TASK_ID --column waiting
python3 -m velora_mailops --db "$DB" --company "$COMPANY" task-update --workspace "$WORKSPACE" --id TASK_ID --changes '{"priority":1,"assignee":"Name"}'
python3 -m velora_mailops --db "$DB" --company "$COMPANY" case-assign --workspace "$WORKSPACE" --id TASK_ID --owner "Name" --squad maintenance --watcher "Finance" --approved
python3 -m velora_mailops --db "$DB" --company "$COMPANY" alert-status --workspace "$WORKSPACE" --id 12 --status resolved
python3 -m velora_mailops --db "$DB" --company "$COMPANY" client-followup --workspace "$WORKSPACE" --journey "JOURNEY_ID" --type call --title "Call client" --due "2026-07-20T14:00:00-04:00"
python3 -m velora_mailops --db "$DB" --company "$COMPANY" client-advance --workspace "$WORKSPACE" --journey "JOURNEY_ID" --stage qualified --note "Need confirmed"
```

Supported board columns are `triage`, `today`, `in_progress`, `waiting`, and `done`. Closing requires resolution evidence in the case; if it is missing, ask for it rather than treating a moved card as proof of completion.

## Natural-language mappings

- “What needs me today?” → executive dashboard, board summary, open alerts.
- “What funding / appel d'offres / program can we apply for?” → `funding-ask` (or the `funding_ask` MCP tool) via `company-funding-radar`; show deadlines, evidence URLs, stale sources, and manual checks.
- “Find the email about the elevator” → Outlook search plus MailOps memory search; show linked case/task.
- “Put this on my list for today” → deduplicate case, then move its Beads task to `today`.
- “We’re waiting for the contractor” → set the case task to `waiting` and preserve whom/what is awaited.
- “Draft an answer like I usually send” → retrieve thread, Sent precedents, company facts, and playbook; create a draft only.
- “Mark this invoice paid” → reconcile evidence; uncertain or consequential state changes require approval.
- “Send it” → show exact recipients, subject, body, attachments, and commitments; obtain explicit confirmation using the connector’s protected-send flow.
- “Review my inbox” by voice → preview/import `voice-propose --intent review_today`; the native Voice Commander review card remains the approval boundary.
- “Remind me to call the client” → create/deduplicate the Beads follow-up and preview/import `voice-propose --intent schedule_callback` for the native reminder.
- “Book the visit Tuesday” → create the Beads visit follow-up and preview/import `voice-propose --intent schedule_appointment`; exact time, attendees, and location remain reviewed.
- “Read me the client status” → `client-brief --speak`; Commander-1 cleans dictation, while local macOS TTS plays the result as a separate stage.

## Document evidence and OCR

- Attachment facts (invoice number, unit, amount, due date) come from the local extraction
  chain: `pdftotext -bbox` → `tesseract` → optional FrankenOCR → optional vision OCR
  (loopback Ollama). Nothing is sent to a cloud OCR service.
- The vision lane is enabled per company with
  `document-ocr-configure --model <ollama-tag> --by <operator>` and disabled with
  `--disable`; changes are audited as `document.ocr.configure`. Scanned PDFs are
  rasterized (first 10 pages) before entering this lane.
- Trust facts by their citability: extractor `unlimited-ocr-ollama` facts carry a real
  line-level box and are citable; `unlimited-ocr-ollama-text` facts have `citable: false`
  and an empty bbox — treat them as leads requiring human verification, never as proof
  of an amount, invoice state, or commitment.

## Semantic tag assist

- 43% of mail lands on the `fallback-review` rule; the assist votes a better topic
  using each message's local embedding against rule-anchored neighbours, plus
  attachment-fact and sender-domain corroboration. It never overrides an anchored
  rule's verdict and abstains without corroboration or an unambiguous match.
- `tagging-evaluate` — holdout: can the kNN recover the trusted labels? (go/no-go)
- `tagging-review` — read-only shadow report of suggestions with neighbour evidence.
- `tagging-apply --by <operator>` — retags accepted fallback messages; every change
  audited as `tagging.semantic.apply` with its evidence, reversible via the audit trail.
