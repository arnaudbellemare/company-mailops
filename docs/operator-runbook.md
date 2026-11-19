# Operator Runbook

## Install and verify

```bash
PYTHONPATH=. python3 -m unittest discover -s tests -v
PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db evaluate
PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db shadow-rules
```

The evaluation must score 1.0 and tests must pass before live use.

## Shadow-mode mailbox review

For unattended macOS operation, set `MS_GRAPH_TENANT_ID` and `MS_GRAPH_CLIENT_ID`.
The runtime retrieves the client secret from the login Keychain service
`gestion-velora-mailops-client-secret` and renews short-lived Graph tokens automatically.
`MS_GRAPH_TOKEN` remains available for a temporary manual test. Run without write flags:

```bash
PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db graph-sync --limit 100
```

Review the JSON proposals for category, task, and draft actions. No Outlook or Beads write
occurs in this mode.

For the initial historical inbox collection, use the paginated compact backfill:

```bash
scripts/run_mailops.sh backfill
```

It reads up to 5,000 messages, persists classifications locally, and prints aggregate counts.
It does not enable any Outlook or Beads write capability.

## Enable one reversible capability at a time

1. Categories only:

   ```bash
   PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db graph-sync --limit 25 --apply-categories
   ```

2. Beads task creation after dedupe review:

   ```bash
   PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db graph-sync --limit 25 --create-tasks
   ```

3. Draft creation after template review:

   ```bash
   PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db graph-sync --limit 10 --create-drafts
   ```

Never combine new capabilities on their first production run.

## Daily operation

1. Run cursor-based `mail-sync` ingestion in the approved mode.
2. Review `Needs Review`, payment exceptions, safety items, and legal deadlines first.
3. Review each `Draft Ready` message against the thread and Beads issue.
4. Send manually from Outlook after approval.
5. Record the sent outcome as `Waiting on Reply` or verified `Done`.
6. Reconcile invoices before changing `Unpaid`, `Paid`, or `Overdue`.
7. Generate the daily brief:

   ```bash
   PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db daily-summary
   ```

8. Claim due follow-ups (24-hour duplicate-reminder cooldown):

   ```bash
   PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db followups
   ```

## Document evidence review

Scheduled Outlook ingestion enumerates attachment metadata from Inbox and Sent Items but does not
download file bytes. Open `http://127.0.0.1:8765`, choose **Documents**, select an Outlook
attachment, and choose **Review evidence**.

- **Load secure preview** issues a 90-second same-origin ticket and accepts only byte-validated PDF,
  JPEG, PNG, or WebP files up to 15 MB.
- **Extract facts** uses local PDF layout extraction or OCR when installed. It creates proposals;
  it does not change invoice, CRM, case, or Outlook state.
- Review the page/region citation and exact value before choosing **Approve exact value** or
  **Reject**.
- If the provider revision or content hash changes, the prior extraction is superseded and must be
  reviewed again.

Never approve a price, payment term, legal clause, signature, recipient, or deadline solely because
OCR confidence is high. Follow the normal finance/legal approval and source-document checks.

The dashboard launch agent needs the non-secret `MS_GRAPH_TENANT_ID`, `MS_GRAPH_CLIENT_ID`, and
`MS_GRAPH_MAILBOX` environment values so it can obtain short-lived tokens from the existing
Keychain secret. No secret belongs in a plist.

## Weekly operation

```bash
PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db weekly-summary
```

Review aging tasks, invoice states, low-confidence classifications, rule false positives,
template edits, and folder proposals. Approve no permanent deletion.

```bash
PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db folder-proposals
PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db audit --limit 100
```

## Scheduling

Use an external scheduler only after the shadow review passes. The recommended cadence is:

- ingestion/classification: every 15 minutes;
- daily summary: 08:00 America/Toronto;
- follow-up claim: 08:15 and 13:00 America/Toronto;
- weekly summary: Monday 08:30 America/Toronto.

On this Mac, the production runtime is copied to
`~/Library/Application Support/GestionVeloraMailOps`, and `launchd` invokes its
`scripts/run_mailops.sh`. This avoids macOS background privacy restrictions on Documents.
The scheduler stores no token or
secret; authentication reads the client secret from Keychain and obtains a short-lived token.
The installed cadence is:

- shadow ingestion every 15 minutes;
- daily summary at 08:00;
- follow-up claims at 08:15 and 13:00;
- weekly summary Monday at 08:30.

Use `shadow-review --days 7` to review low-confidence samples before enabling any write flag.

## Hybrid correspondence retrieval

MailOps retrieves four evidence lanes separately: previous Sent replies for style, approved company
facts/policies, similar cases, and current task/invoice state. Style precedents are explicitly
marked as unable to prove business facts.

```bash
PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db \
  retrieval-configure --model qwen3-embedding:0.6b --by "Operator"
PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db retrieval-index
PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db retrieval-search \
  --query "window repair unit 801" --message-id MESSAGE_ID
```

Candidate generation merges FTS5/BM25, local loopback-only Qwen embeddings, and the
relationship/case/entity graph. A separate feature reranker evaluates the best 30 using
relationship, entity, request type, playbook, language, case state, Sent direction, recency,
approved feedback, edit history, and unresolved/outdated/contradictory penalties.

`retrieval-configure` defaults to shadow-only. Do not add `--enable-production` until a completed
human-labelled evaluation passes the agreed Recall@3 and leakage gates and the operator explicitly
approves activation.

Record deliberate retrieval feedback:

```bash
PYTHONPATH=. python3 -m velora_mailops --db var/mailops.db retrieval-feedback \
  --query-id RETRIEVAL_ID --selected MESSAGE_ID --rejected OTHER_ID \
  --draft-edit-ratio 0.12 --by "Operator"
```

Use `--none-useful` when no displayed precedent should have been used. Evaluation tracks Recall@3,
Recall@5, Recall@10, mean reciprocal rank, no-useful-precedent accuracy, dangerous/outdated
precedent rate, draft-edit reduction, citation correctness, and future/cross-company leakage.

## Private MailOps autoresearch

Freeze evaluation data from the already-synchronized local database; this command never calls
Microsoft Graph. Store the snapshot outside the source tree because it contains private company
correspondence previews.

```bash
PYTHONPATH=. python3 -m velora_mailops \
  --db "$HOME/Library/Application Support/GestionVeloraMailOps/var/mailops.db" \
  research-freeze \
  --output "$HOME/Library/Application Support/GestionVeloraMailOps/var/research/mailops-eval-YYYY-MM-DD"

PYTHONPATH=. python3 -m velora_mailops research-baseline \
  --dataset "$HOME/Library/Application Support/GestionVeloraMailOps/var/research/mailops-eval-YYYY-MM-DD"

PYTHONPATH=. python3 -m velora_mailops research-run \
  --dataset "$HOME/Library/Application Support/GestionVeloraMailOps/var/research/mailops-eval-YYYY-MM-DD"
```

The frozen manifest and JSONL files are mode `0700/0600` and digest-checked. HTML bodies,
attachments, web links, credentials, and Graph tokens are excluded. Gold and observed operational
labels may decide an experiment; production predictions are drift evidence only.

Candidates are compared with paired bootstrap confidence intervals. Discard a candidate when the
lower 95% bound is not positive, the mean gain is below 0.002, or missed actions, duplicate tasks,
false merges, invoice errors, or safety controls regress. A kept result means only
`awaiting_operator_approval`; it does not modify rules, playbooks, Beads, or Outlook.

## Invoice closure checklist

- Invoice number matches.
- Customer matches.
- Amount matches.
- Trusted payment event or operator evidence exists.
- Refund/chargeback/partial-payment ambiguity is absent.
- Related fulfillment (such as fob delivery) is complete.

Only then close the Beads task and apply `Done`.

## Rollback

- Stop the process or scheduler.
- Use the `audit_events` table to identify category mutations.
- Restore previous categories from `before_json`.
- Leave tasks open if evidence is uncertain.
- Add a regression fixture before re-enabling the affected rule.
