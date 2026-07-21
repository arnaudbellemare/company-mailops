#!/bin/zsh
# Nightly online backup of the MailOps database. Uses SQLite's .backup (safe
# against a live WAL database).
#
# Retention is primarily a *size* cap, not an age cap: the database grows about
# 40 MB a day, so a fixed day count silently claims more disk every week. This
# volume has sat at 99% full, and a disk-full event has already caused
# "disk I/O error" in the autopilots job — losing the oldest copy is always
# cheaper than filling the disk.
set -euo pipefail

VAR="${MAILOPS_VAR:-$HOME/Library/Application Support/GestionVeloraMailOps/var}"
DB="$VAR/mailops.db"
DEST="$VAR/backups"

#: Upper bound on age. The size cap below usually binds first.
KEEP_DAYS="${MAILOPS_BACKUP_KEEP_DAYS:-5}"
#: Total budget for everything in backups/, in MB.
MAX_TOTAL_MB="${MAILOPS_BACKUP_MAX_TOTAL_MB:-1200}"
#: Never leave the volume with less than this free, in MB.
MIN_FREE_MB="${MAILOPS_BACKUP_MIN_FREE_MB:-1024}"

[[ -f "$DB" ]] || { echo "no database at $DB" >&2; exit 1; }
mkdir -p "$DEST"
chmod 700 "$DEST"

# Every artifact here is a backup, whatever produced it: the nightly copies and
# the pre-migration copies the deploy script takes. Retention that globbed only
# one prefix let the other accumulate without bound.
_backups_oldest_first() { print -l -- "$DEST"/*.db(NOm); }
_count() { print -l -- "$DEST"/*.db(NOm) | grep -c . || true; }
_total_mb() {
  local total=0 file
  for file in "$DEST"/*.db(N); do total=$(( total + $(stat -f%z "$file") )); done
  print $(( total / 1048576 ))
}
_free_mb() { df -m "$VAR" | awk 'NR==2 {print $4}'; }

# A backup's -wal/-shm go with it. Orphans left by earlier runs, which deleted
# only the .db, are swept here too.
_drop() {
  local file="$1"
  rm -f -- "$file" "$file-wal" "$file-shm"
  echo "  pruned $(basename -- "$file")"
}
_sweep_orphans() {
  local sidecar base
  for sidecar in "$DEST"/*.db-wal(N) "$DEST"/*.db-shm(N); do
    base="${sidecar%-*}"
    [[ -f "$base" ]] || { rm -f -- "$sidecar"; echo "  pruned orphan $(basename -- "$sidecar")"; }
  done
}

# Every retained file must be a standalone, restorable database. Copies taken
# before this policy are still in WAL mode with sidecars beside them, and
# restoring one by copying just the .db would silently discard whatever the -wal
# still held. Converge them once, here, rather than trusting that the sidecar
# happened to be empty.
_normalize() {
  local file="$1" stamp
  [[ "$(sqlite3 "$file" 'PRAGMA journal_mode;')" == "wal" ]] || return 0
  # Both retention passes order by mtime, so converting must not make an old
  # copy look new — otherwise the size cap prunes a newer backup and keeps an
  # older one. Capture the age first and put it back afterwards.
  stamp="$(stat -f "%Sm" -t "%Y%m%d%H%M.%S" "$file")"
  sqlite3 "$file" "PRAGMA wal_checkpoint(TRUNCATE);" >/dev/null
  sqlite3 "$file" "PRAGMA journal_mode=DELETE;" >/dev/null
  if [[ "$(sqlite3 "$file" 'PRAGMA integrity_check;')" != "ok" ]]; then
    echo "  WARNING: $(basename -- "$file") failed integrity check after conversion" >&2
    touch -t "$stamp" "$file"
    return 0
  fi
  rm -f -- "$file-wal" "$file-shm"
  touch -t "$stamp" "$file"
  echo "  converted $(basename -- "$file") out of WAL mode"
}

# Rendered document thumbnails are a rebuildable cache keyed by document
# revision, so superseded entries are simply dead weight. They are not backed
# up — they are re-rendered on demand — but they do share this volume.
THUMBNAIL_KEEP_DAYS="${MAILOPS_THUMBNAIL_KEEP_DAYS:-30}"
_sweep_thumbnails() {
  local directory="$VAR/thumbnails" file pruned=0
  [[ -d "$directory" ]] || return 0
  for file in "$directory"/*.png(Nm+$THUMBNAIL_KEEP_DAYS) "$directory"/*.part(N); do
    rm -f -- "$file"; pruned=$(( pruned + 1 ))
  done
  (( pruned )) && echo "  pruned $pruned stale thumbnail(s)"
  return 0
}

_sweep_orphans
_sweep_thumbnails
for file in "$DEST"/*.db(Nm+$KEEP_DAYS); do _drop "$file"; done
for file in "$DEST"/*.db(N); do _normalize "$file"; done

# Make room before writing, never during: a backup that runs the volume dry is
# worse than one that never started. Always keep at least the newest copy.
NEEDED_MB=$(( $(stat -f%z "$DB") / 1048576 + 64 ))
while (( $(_free_mb) - NEEDED_MB < MIN_FREE_MB && $(_count) > 1 )); do
  _drop "$(_backups_oldest_first | head -1)"
done
if (( $(_free_mb) - NEEDED_MB < MIN_FREE_MB )); then
  echo "refusing to back up: $(_free_mb) MB free, need ${NEEDED_MB} MB plus a ${MIN_FREE_MB} MB floor" >&2
  exit 1
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
TARGET="$DEST/mailops-$STAMP.db"
sqlite3 "$DB" ".backup '$TARGET'"
chmod 600 "$TARGET"

# .backup leaves the copy in WAL mode, so a -wal and -shm land beside it and the
# old retention never removed them. An archive has no use for WAL: checkpoint and
# convert, which drops both sidecars through SQLite rather than by hand.
sqlite3 "$TARGET" "PRAGMA wal_checkpoint(TRUNCATE);" >/dev/null
sqlite3 "$TARGET" "PRAGMA journal_mode=DELETE;" >/dev/null

# Integrity check on the copy, never the live file, and after the conversion so
# it verifies the artifact actually kept.
if [[ "$(sqlite3 "$TARGET" 'PRAGMA integrity_check;')" != "ok" ]]; then
  echo "backup failed integrity check: $TARGET" >&2
  rm -f -- "$TARGET" "$TARGET-wal" "$TARGET-shm"
  exit 1
fi
# Opening the copy to convert and verify it recreates a -shm even once it is in
# rollback mode. The file is self-contained and verified by this point, so the
# sidecars carry nothing; drop them rather than archiving a stale pair.
rm -f -- "$TARGET-wal" "$TARGET-shm"

while (( $(_total_mb) > MAX_TOTAL_MB && $(_count) > 1 )); do
  _drop "$(_backups_oldest_first | head -1)"
done

echo "backed up $(du -h "$TARGET" | cut -f1 | tr -d ' ') -> $TARGET"
echo "retained $(_count) copies, $(_total_mb) MB of ${MAX_TOTAL_MB} MB cap, $(_free_mb) MB free"
