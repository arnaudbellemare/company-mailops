#!/bin/zsh
# Deploy the velora_mailops package to the launchd runtime and restart services.
#
# The launchd jobs import from PYTHONPATH=~/Library/Application Support/GestionVeloraMailOps,
# not from this repo, so committed fixes do nothing in production until this script runs.
# Tests gate the deploy: a red suite aborts before anything is copied.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/velora_mailops"
DEST="$HOME/Library/Application Support/GestionVeloraMailOps/velora_mailops"
JOBS=(sync daily weekly followups autopilots kanban)

if [[ ! -d "$SRC/.git" ]]; then
  echo "error: $SRC is not the velora_mailops git repo" >&2
  exit 1
fi

COMMIT="$(git -C "$SRC" rev-parse --short HEAD)"
if [[ -n "$(git -C "$SRC" status --porcelain)" ]]; then
  echo "warning: deploying with uncommitted changes on top of $COMMIT" >&2
fi

echo "== running test suite =="
(cd "$ROOT" && python3 -m pytest -q)

echo "== deploying $COMMIT -> $DEST =="
mkdir -p "$DEST"
rsync -a --delete \
  --exclude '.git' \
  --exclude '.memoire' \
  --exclude 'claudedocs' \
  --exclude '__pycache__' \
  "$SRC/" "$DEST/"
echo "$COMMIT $(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$DEST/DEPLOYED"

echo "== restarting launchd services =="
UID_NUM="$(id -u)"
for job in "${JOBS[@]}"; do
  label="com.gestionvelora.mailops.$job"
  if launchctl print "gui/$UID_NUM/$label" >/dev/null 2>&1; then
    launchctl kickstart -k "gui/$UID_NUM/$label" && echo "  restarted $label"
  else
    echo "  skipped $label (not loaded)"
  fi
done

echo "== done: $COMMIT deployed =="
