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
  --exclude '.claude' \
  "$ROOT/velora_mailops/" "$DEST_ROOT/velora_mailops/"
rsync -a --delete "$ROOT/scripts/" "$DEST_ROOT/scripts/"
rsync -a --delete "$ROOT/config/" "$DEST_ROOT/config/"
echo "$COMMIT $(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$DEST_ROOT/velora_mailops/DEPLOYED"

# Apply schema migrations here, deliberately, rather than letting whichever
# process opens the database first win the race. StateStore.initialize() skips
# straight to a read when the database is already current, but an out-of-date one
# takes the write-heavy rebuild path — and several services may boot at once.
# This also takes the pre-migration backup that the racing path never would.
DB="$DEST_ROOT/var/mailops.db"
if [[ -f "$DB" ]]; then
  CURRENT_VERSION="$(sqlite3 "$DB" 'PRAGMA user_version;')"
  EXPECTED_VERSION="$(PYTHONPATH="$DEST_ROOT" /usr/bin/python3 -c \
    'from velora_mailops.database import SCHEMA_MIGRATIONS; print(max(v for v, _, _ in SCHEMA_MIGRATIONS))')"
  if [[ "$CURRENT_VERSION" == "$EXPECTED_VERSION" ]]; then
    echo "== schema already at v$CURRENT_VERSION, nothing to migrate =="
  else
    # The pre-migration copy is the whole database, so take it only when a
    # migration will actually run. Taking one on every deploy added a quarter
    # gigabyte per deploy to a volume already at 99%.
    echo "== migrating schema v$CURRENT_VERSION -> v$EXPECTED_VERSION =="
    "$DEST_ROOT/scripts/migrate-mailops-schema.sh" \
      --db "$DB" \
      --backup "$DEST_ROOT/var/backups/pre-migration-$(date -u +%Y%m%d-%H%M%S).db" \
      | python3 -c 'import json,sys; d=json.load(sys.stdin); print("  integrity={} version={}".format(d["integrity"], d["schema_versions"][-1]["version"]))'
  fi
fi

echo "== installing launchd services =="
UID_NUM="$(id -u)"
# launchd holds the job definition it was bootstrapped with, not the file on
# disk. Copying an edited plist over an already-loaded label therefore changes
# nothing until the next logout — a schedule or environment change deploys
# silently and never takes effect. Compare first, and re-bootstrap what changed.
for job in "${JOBS[@]}"; do
  label="com.gestionvelora.mailops.$job"
  plist="$ROOT/config/launchd/$label.plist"
  [[ -f "$plist" ]] || { echo "  missing $plist" >&2; continue; }
  installed="$AGENTS/$label.plist"
  if launchctl print "gui/$UID_NUM/$label" >/dev/null 2>&1; then
    if cmp -s "$plist" "$installed"; then
      continue
    fi
    cp "$plist" "$installed"
    launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true
    launchctl bootstrap "gui/$UID_NUM" "$installed" && echo "  reloaded $label (definition changed)"
  else
    cp "$plist" "$installed"
    launchctl bootstrap "gui/$UID_NUM" "$installed" && echo "  bootstrapped $label"
  fi
done

# Scheduled jobs are one-shot processes and pick up the new code on their next
# fire; only the resident dashboard holds old code in memory and needs a restart.
launchctl kickstart -k "gui/$UID_NUM/com.gestionvelora.mailops.kanban" \
  && echo "  restarted com.gestionvelora.mailops.kanban"

echo "== done: $COMMIT deployed =="
