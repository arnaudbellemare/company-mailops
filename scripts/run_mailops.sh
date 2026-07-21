#!/bin/zsh
set -eu

ROOT="${0:A:h:h}"
BEADS_WORKSPACE="/Users/cno/Documents/Codex/2026-07-16/outlook-email-plugin-outlook-email-openai"
export PYTHONPATH="$ROOT"
# /opt/homebrew/bin carries pdftotext, pdftoppm, and tesseract. documents.py
# hardcodes a fallback to that directory for exactly those three, but nothing
# else does — keep the scheduled jobs' PATH matching the dashboard's so the next
# tool added does not silently go missing only on the schedule.
export PATH="/opt/homebrew/bin:/Users/cno/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export MS_GRAPH_TENANT_ID="083236bf-8a33-410c-8ebf-d5bc09b53f12"
export MS_GRAPH_CLIENT_ID="8865e8b7-955e-463f-bc43-702d3efa4021"

mkdir -p "$ROOT/var/log"
cd "$ROOT"

case "${1:-}" in
  sync)
    /usr/bin/python3 -m velora_mailops --db var/mailops.db graph-sync \
      --mailbox info@gestionvelora.com --folders inbox sentitems --limit 100 \
      --workspace "$BEADS_WORKSPACE" --beads-parent gvmail-p0x --create-tasks --summary-only
    # File new attachments onto their sender's client record as soon as the
    # sync that saw them finishes. Derived data for already-known clients only
    # (idempotent, audited); creating a NEW client stays an operator decision
    # via sales-clients-sync.
    exec /usr/bin/python3 -m velora_mailops --db var/mailops.db sales-documents-sync \
      --apply --by "scheduled-sync"
    ;;
  backfill)
    exec /usr/bin/python3 -m velora_mailops --db var/mailops.db graph-sync \
      --mailbox info@gestionvelora.com --folders inbox sentitems --limit 10000 --summary-only --preview-only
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
  *)
    echo "usage: $0 {sync|backfill|daily|followups|weekly|review|autopilots|retrieval-index}" >&2
    exit 64
    ;;
esac
