#!/usr/bin/env python3
"""Rehearse an isolated code release and rollback, never the installed runtime."""
import argparse
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIVE = Path.home() / 'Library/Application Support/GestionVeloraMailOps'


def rehearse(target, fail=False, release=None):
    target = target.resolve()
    live = LIVE.resolve()
    if target == live or live in target.parents or target in live.parents:
        raise ValueError('the installed runtime is not a rehearsal target')
    if not (target / '.mailops-rehearsal').is_file():
        raise ValueError('target requires a .mailops-rehearsal marker')
    existing_db = target / 'var/mailops.db'
    if existing_db.exists():
        required = existing_db.stat().st_size * 2 + 2 * 1024 * 1024 * 1024
        if shutil.disk_usage(target).free < required:
            raise RuntimeError('not enough free space for rehearsal copies and safety reserve')
    # Verify the exact prepared payload before rehearsing it.
    source_root = ROOT
    release_digest = None
    if release is not None:
        spec = importlib.util.spec_from_file_location('mailops_prepare_release', ROOT / 'scripts/prepare-release.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        proposal = module.verify(Path(release))
        source_root = Path(release) / 'payload'
        release_digest = proposal['digest_sha256']
    paths = ('velora_mailops', 'scripts', 'config/inbox-rules.json')
    with tempfile.TemporaryDirectory(prefix='mailops-release-', dir=target.parent) as temp:
        base = Path(temp); staged = base / 'staged'; backup = base / 'backup'
        for rel in paths:
            source = source_root / rel; dest = staged / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir(): shutil.copytree(source, dest, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.bak*', 'DEPLOYED'))
            else: shutil.copy2(source, dest)
        subprocess.run(['python3', '-m', 'compileall', '-q', str(staged / 'velora_mailops')], check=True, env={**os.environ, 'PYTHONPYCACHEPREFIX': str(base / 'pycache')})
        db = target / 'var/mailops.db'
        if db.exists():
            wal = Path(str(db) + '-wal')
            if wal.exists() and wal.stat().st_size:
                raise ValueError('rehearsal database must be offline and checkpointed')
            staged_db = staged / 'var/mailops.db'
            staged_db.parent.mkdir(parents=True, exist_ok=True)
            source = sqlite3.connect(str(db)); destination = sqlite3.connect(str(staged_db))
            try: source.backup(destination)
            finally: destination.close(); source.close()
            subprocess.run(['python3', '-m', 'velora_mailops.schema_migrate', '--db', str(staged_db)], cwd=staged, check=True, capture_output=True, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(staged)})
            # Finish the staged DB as a standalone file before moving it.
            with sqlite3.connect(str(staged_db)) as connection:
                connection.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                connection.execute('PRAGMA journal_mode=DELETE')
            paths += ('var/mailops.db',)
        replaced = []
        try:
            for rel in paths:
                dst = target / rel; old = backup / rel; new = staged / rel
                dst.parent.mkdir(parents=True, exist_ok=True); old.parent.mkdir(parents=True, exist_ok=True)
                existed = dst.exists()
                if existed: os.replace(dst, old)
                replaced.append((dst, old, existed))
                os.replace(new, dst)
                if fail is True or fail == rel: raise RuntimeError('injected smoke failure')
            subprocess.run(['python3', '-c', 'import velora_mailops.rules'], cwd=target, check=True, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(target)})
            backup_parent = target.parent / (target.name + '-rehearsal-backups')
            backup_parent.mkdir(mode=0o700, exist_ok=True)
            saved = Path(tempfile.mkdtemp(prefix='release-', dir=backup_parent))
            try:
                shutil.copytree(backup, saved / 'files', dirs_exist_ok=True)
                (saved / 'manifest.json').write_text(json.dumps({'version': 1, 'target': str(target), 'paths': [{'path': str(dst.relative_to(target)), 'existed': existed} for dst, _, existed in replaced]}))
            except Exception:
                shutil.rmtree(saved)
                raise
        except Exception:
            for dst, old, existed in reversed(replaced):
                if dst.is_dir(): shutil.rmtree(dst)
                elif dst.exists(): dst.unlink()
                if existed: os.replace(old, dst)
            raise
    return {'ok': True, 'target': str(target), 'backup': str(saved), 'release_digest': release_digest}


def rollback(target, backup):
    target = target.resolve(); backup = backup.resolve()
    live = LIVE.resolve()
    if target == live or live in target.parents or target in live.parents:
        raise ValueError('the installed runtime is not a rehearsal target')
    if not (target / '.mailops-rehearsal').is_file():
        raise ValueError('target requires a .mailops-rehearsal marker')
    parent = (target.parent / (target.name + '-rehearsal-backups')).resolve()
    if backup.parent != parent:
        raise ValueError('backup is outside the rehearsal backup directory')
    manifest = json.loads((backup / 'manifest.json').read_text())
    if manifest.get('target') != str(target) or manifest.get('version') != 1:
        raise ValueError('backup manifest does not match target')
    allowed = {'velora_mailops', 'scripts', 'config/inbox-rules.json', 'var/mailops.db'}
    for item in manifest['paths']:
        if item['path'] not in allowed:
            raise ValueError('unexpected path in backup manifest')
        if item['existed'] and not (backup / 'files' / item['path']).exists():
            raise ValueError('backup is incomplete')
    for item in reversed(manifest['paths']):
        rel = item['path']
        dst = target / rel; src = backup / 'files' / rel
        if dst.is_dir(): shutil.rmtree(dst)
        elif dst.exists(): dst.unlink()
        if item['existed']:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir(): shutil.copytree(src, dst)
            else: shutil.copy2(src, dst)
    return {'ok': True, 'target': str(target), 'restored': str(backup)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('target', type=Path)
    parser.add_argument('--rollback', type=Path, help='Restore a backup made for this marked test target')
    parser.add_argument('--release', type=Path, help='Verify and rehearse the exact prepared proposal')
    args = parser.parse_args()
    print(json.dumps(rollback(args.target, args.rollback) if args.rollback else rehearse(args.target, release=args.release)))

if __name__ == '__main__': main()
