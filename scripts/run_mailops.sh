#!/bin/zsh
set -eu

ROOT="${0:A:h:h}"
BEADS_WORKSPACE="${MAILOPS_BEADS_WORKSPACE:-$ROOT}"
MAILBOX="${MS_GRAPH_MAILBOX:-}"
export PYTHONPATH="$ROOT"
# /opt/homebrew/bin carries pdftotext, pdftoppm, and tesseract. documents.py
# hardcodes a fallback to that directory for exactly those three, but nothing
# else does — keep the scheduled jobs' PATH matching the dashboard's so the next
# tool added does not silently go missing only on the schedule.
export PATH="/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

if [[ "${1:-}" == "sync" || "${1:-}" == "backfill" ]]; then
  [[ -n "$MAILBOX" ]] || { echo "MS_GRAPH_MAILBOX is required for legacy Graph sync" >&2; exit 78; }
  [[ -n "${MS_GRAPH_TENANT_ID:-}" ]] || { echo "MS_GRAPH_TENANT_ID is required for legacy Graph sync" >&2; exit 78; }
  [[ -n "${MS_GRAPH_CLIENT_ID:-}" ]] || { echo "MS_GRAPH_CLIENT_ID is required for legacy Graph sync" >&2; exit 78; }
fi

mkdir -p "$ROOT/var/log"
cd "$ROOT"

case "${1:-}" in
  sync)
    # A failed mail sync must not stop the Company OS write-through (and an unreachable
    # Company OS must not fail the sync): drain the outbox either way, then report the
    # sync's own status.
    sync_status=0
    /usr/bin/python3 -m velora_mailops --db var/mailops.db graph-sync \
      --mailbox "$MAILBOX" --folders inbox sentitems --limit 100 \
      --workspace "$BEADS_WORKSPACE" --beads-parent gvmail-p0x --create-tasks --summary-only || sync_status=$?
    /usr/bin/python3 -m velora_mailops --db var/mailops.db company-os-sync || echo "company-os-sync failed (queued records stay queued)" >&2
    [[ "$sync_status" -eq 0 ]] || exit "$sync_status"
    # File new attachments onto their sender's client record as soon as the
    # sync that saw them finishes. Derived data for already-known clients only
    # (idempotent, audited); creating a NEW client stays an operator decision
    # via sales-clients-sync.
    exec /usr/bin/python3 -m velora_mailops --db var/mailops.db sales-documents-sync \
      --apply --by "scheduled-sync"
    ;;
  backfill)
    exec /usr/bin/python3 -m velora_mailops --db var/mailops.db graph-sync \
      --mailbox "$MAILBOX" --folders inbox sentitems --limit 10000 --summary-only --preview-only
    ;;
  daily)
    exec /usr/bin/python3 -m velora_mailops --db var/mailops.db daily-summary
    ;;
  followups)
    exec /usr/bin/python3 -m velora_mailops --db var/mailops.db followups
    ;;
  weekly)
    exec /usr/bin/python3 -m velora_mailops --db var/mailops.db weekly-summary
    ;;
  review)
    exec /usr/bin/python3 -m velora_mailops --db var/mailops.db shadow-review --days 7
    ;;
  autopilots)
    exec /usr/bin/python3 -m velora_mailops --db var/mailops.db autopilots-run
    ;;
  retrieval-index)
    exec /usr/bin/python3 -m velora_mailops --db var/mailops.db retrieval-index
    ;;
  funding)
    # Read-only daily radar over Québec/Canada/Montréal public funding, tender,
    # program, and event sources. Network GETs only; nothing is submitted.
    exec /usr/bin/python3 -m velora_mailops --db var/mailops.db funding-scan
    ;;
  obligations)
    # Daily ledger maintenance: derive from invoice/funding state, mark breaches,
    # then print the at-risk brief to the log. Local database only.
    /usr/bin/python3 -m velora_mailops --db var/mailops.db obligations-sync
    /usr/bin/python3 -m velora_mailops --db var/mailops.db company-os-sync || echo "company-os-sync failed (queued records stay queued)" >&2
    exec /usr/bin/python3 -m velora_mailops --db var/mailops.db obligations-brief --format text
    ;;
  verification)
    # First-of-month board pack for the previous month.  Structured source gaps
    # remain visible exceptions; this job never pays, approves, or sends.
    /usr/bin/python3 -m velora_mailops --db var/mailops.db obligations-sync
    exec /usr/bin/python3 -m velora_mailops --db var/mailops.db verification-pack \
      --period previous --property "${MAILOPS_VERIFICATION_PROPERTY:-SDC Enticy}" \
      --output-root var/verification-packs --by "scheduled-verification"
    ;;
  *)
    echo "usage: $0 {sync|backfill|daily|followups|weekly|review|autopilots|retrieval-index|funding|obligations|verification}" >&2
    exit 64
    ;;
esac
