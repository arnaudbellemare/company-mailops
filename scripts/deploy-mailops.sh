#!/bin/zsh
# Deploy MailOps to the launchd runtime and restart services.
#
# The launchd jobs import from PYTHONPATH=~/Library/Application Support/GestionVeloraMailOps
# and execute scripts from that copy — not from this repo — so committed changes do
# nothing in production until this script runs. Tests gate the deploy: a red suite
# aborts before anything is copied.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEST_ROOT="$HOME/Library/Application Support/GestionVeloraMailOps"
AGENTS="$HOME/Library/LaunchAgents"
JOBS=(sync daily weekly followups autopilots kanban backup retrieval-index)

if [[ ! -d "$ROOT/.git" ]]; then
  echo "error: $ROOT is not the MailOps git repo" >&2
  exit 1
fi

COMMIT="$(git -C "$ROOT" rev-parse --short HEAD)"
if [[ -n "$(git -C "$ROOT" status --porcelain)" ]]; then
  echo "warning: deploying with uncommitted changes on top of $COMMIT" >&2
fi

echo "== running test suite =="
(cd "$ROOT" && python3 -m pytest -q)

echo "== deploying $COMMIT -> $DEST_ROOT =="
mkdir -p "$DEST_ROOT/velora_mailops" "$DEST_ROOT/scripts" "$DEST_ROOT/config"
rsync -a --delete \
  --exclude '.git' --exclude '.memoire' --exclude 'claudedocs' --exclude '__pycache__' \
  "$ROOT/velora_mailops/" "$DEST_ROOT/velora_mailops/"
rsync -a --delete "$ROOT/scripts/" "$DEST_ROOT/scripts/"
rsync -a --delete "$ROOT/config/" "$DEST_ROOT/config/"
echo "$COMMIT $(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$DEST_ROOT/velora_mailops/DEPLOYED"

echo "== installing launchd services =="
UID_NUM="$(id -u)"
for job in "${JOBS[@]}"; do
  label="com.gestionvelora.mailops.$job"
  plist="$ROOT/config/launchd/$label.plist"
  [[ -f "$plist" ]] || { echo "  missing $plist" >&2; continue; }
  cp "$plist" "$AGENTS/$label.plist"
  if ! launchctl print "gui/$UID_NUM/$label" >/dev/null 2>&1; then
    launchctl bootstrap "gui/$UID_NUM" "$AGENTS/$label.plist" && echo "  bootstrapped $label"
  fi
done

# Scheduled jobs are one-shot processes and pick up the new code on their next
# fire; only the resident dashboard holds old code in memory and needs a restart.
launchctl kickstart -k "gui/$UID_NUM/com.gestionvelora.mailops.kanban" \
  && echo "  restarted com.gestionvelora.mailops.kanban"

echo "== done: $COMMIT deployed =="
