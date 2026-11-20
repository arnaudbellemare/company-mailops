#!/usr/bin/env python3
"""Read-only classifier fingerprint and sync freshness checks."""
import argparse
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

FILES = ('velora_mailops/rules.py', 'config/inbox-rules.json')

def fingerprints(root):
    return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in FILES}

def sync_health(database, max_age_minutes, now=None):
    now = now or datetime.now(timezone.utc)
    uri = Path(database).resolve().as_uri() + '?mode=ro'
    db = sqlite3.connect(uri, uri=True)
    try:
        rows = db.execute("SELECT folder, MAX(completed_at) FROM mail_sync_runs WHERE status='succeeded' AND folder IN ('inbox','sentitems') GROUP BY folder").fetchall()
    finally:
        db.close()
    latest = dict(rows)
    result = {}
    for folder in ('inbox', 'sentitems'):
        value = latest.get(folder)
        try:
            age = (now - datetime.fromisoformat(value.replace('Z', '+00:00'))).total_seconds() / 60
            healthy = 0 <= age <= max_age_minutes
        except (ValueError, TypeError):
            age, healthy = None, False
        result[folder] = {'last_success': value, 'age_minutes': round(age, 1) if age is not None else None, 'healthy': healthy}
    return result

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    compare = sub.add_parser('compare')
    compare.add_argument('candidate', type=Path)
    compare.add_argument('installed', type=Path)
    health = sub.add_parser('sync-health')
    health.add_argument('database')
    health.add_argument('--max-age-minutes', type=float, default=30)
    args = parser.parse_args()
    if args.command == 'compare':
        left, right = fingerprints(args.candidate), fingerprints(args.installed)
        report = {name: {'candidate': left[name], 'installed': right[name], 'matches': left[name] == right[name]} for name in FILES}
        ok = all(x['matches'] for x in report.values())
    else:
        report = sync_health(args.database, args.max_age_minutes)
        ok = all(x['healthy'] for x in report.values())
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if ok else 1

if __name__ == '__main__':
    raise SystemExit(main())
