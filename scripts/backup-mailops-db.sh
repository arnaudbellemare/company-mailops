#!/bin/zsh
# Nightly online backup of the MailOps database. Uses SQLite's .backup (safe
# against a live WAL database) and keeps the most recent 14 days.
set -euo pipefail

VAR="$HOME/Library/Application Support/GestionVeloraMailOps/var"
DB="$VAR/mailops.db"
DEST="$VAR/backups"
KEEP_DAYS=14

[[ -f "$DB" ]] || { echo "no database at $DB" >&2; exit 1; }
mkdir -p "$DEST"
chmod 700 "$DEST"

STAMP="$(date +%Y%m%d-%H%M%S)"
TARGET="$DEST/mailops-$STAMP.db"
sqlite3 "$DB" ".backup '$TARGET'"
chmod 600 "$TARGET"

# Integrity check on the copy, never the live file.
if [[ "$(sqlite3 "$TARGET" 'PRAGMA integrity_check;')" != "ok" ]]; then
  echo "backup failed integrity check: $TARGET" >&2
  exit 1
fi

find "$DEST" -name 'mailops-*.db' -mtime +"$KEEP_DAYS" -delete
echo "backed up $(du -h "$TARGET" | cut -f1 | tr -d ' ') -> $TARGET"
