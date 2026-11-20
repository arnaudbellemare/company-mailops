"""Release transaction for a quiesced MailOps runtime.

The caller supplies service control and performs owner approval. Never restore a
pre-release database after services have resumed: it may omit newly accepted work.
"""
from __future__ import annotations

import json
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict


class PostActivationFailure(RuntimeError):
    """Activation began; automatic database restore would risk newer work."""


def _snapshot(source: Path, target: Path) -> None:
    fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    os.close(fd)
    try:
        source_db = sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)
        try:
            target_db = sqlite3.connect(str(target))
            try:
                source_db.backup(target_db, pages=-1)
                if target_db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise RuntimeError('backup integrity check failed')
            finally:
                target_db.close()
        finally:
            source_db.close()
    except Exception:
        target.unlink(missing_ok=True)
        raise


def install(payload: Path, target: Path, backup_root: Path, services: Any,
            expected_digest: str, verify_release: Any, smoke: Any = None) -> Dict[str, Any]:
    """Install a verified proposal; `services` must stop, verify, and restart writers.

    Owner authorization is a prerequisite outside this function. `expected_digest`
    binds that separate approval to the current proposal.
    """
    payload = payload.resolve(); target = target.resolve(); backup_root = backup_root.resolve()
    proposal = verify_release(payload)
    if proposal.get('digest_sha256') != expected_digest:
        raise ValueError('proposal differs from the approved digest')
    staged_root = payload / 'payload'
    database = target / 'var/mailops.db'
    if not database.is_file():
        raise ValueError('target database is missing')
    backup_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.stat(target).st_dev != os.stat(backup_root).st_dev:
        raise ValueError('backup directory must be on the runtime filesystem for atomic replacement')
    needed = database.stat().st_size * 2 + 2 * 1024 * 1024 * 1024
    if shutil.disk_usage(backup_root).free < needed:
        raise RuntimeError('not enough free disk space for both snapshots and the safety reserve')
    backup = Path(tempfile.mkdtemp(prefix='mailops-release-', dir=backup_root))
    (backup / 'receipt.json').write_text(json.dumps({'release_digest': expected_digest, 'target': str(target), 'status': 'preparing'}))
    paths = ('velora_mailops', 'scripts', 'config/inbox-rules.json',
             'config/agent-wake-labels.json',
             'config/launchd/com.gestionvelora.mailops.dispatch.plist',
             'config/launchd/com.gestionvelora.mailops.receiver-operations.plist',
             'config/launchd/com.gestionvelora.mailops.receiver-finance.plist',
             'config/launchd/com.gestionvelora.mailops.receiver-maintenance.plist')
    stopped = False; activated = False; replaced = []
    try:
        services.stop()
        stopped = True
        services.require_no_open_database(database)
        # A renamed SQLite main file is not a valid rollback if its latest pages
        # still live in the old WAL sidecar. With writers stopped, checkpoint it.
        connection = sqlite3.connect(str(database), timeout=5)
        try:
            checkpoint = connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
            if checkpoint and checkpoint[0] != 0:
                raise RuntimeError('database checkpoint remained busy')
        finally:
            connection.close()
        services.require_no_open_database(database)
        _snapshot(database, backup / 'mailops.db')
        staged_database = backup / 'staged.db'
        _snapshot(database, staged_database)
        staged_code = staged_root / 'velora_mailops'
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=str(staged_root))
        subprocess.run([sys.executable, '-m', 'velora_mailops.schema_migrate', '--db', str(staged_database)],
                       cwd=staged_root, env=env, check=True, capture_output=True)
        # A staged SQLite database must be a standalone file before replacement.
        conn = sqlite3.connect(str(staged_database))
        try:
            conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            conn.execute('PRAGMA journal_mode=DELETE')
        finally: conn.close()
        if not staged_code.is_dir():
            raise ValueError('release package lacks application code')
        # Refuse if the approved package was changed during staging.
        if verify_release(payload).get('digest_sha256') != expected_digest:
            raise ValueError('proposal changed during staging')
        services.require_no_open_database(database)
        for rel in paths + ('var/mailops.db',):
            dst = target / rel
            old = backup / 'files' / rel
            source = staged_database if rel == 'var/mailops.db' else staged_root / rel
            old.parent.mkdir(parents=True, exist_ok=True); dst.parent.mkdir(parents=True, exist_ok=True)
            existed = dst.exists()
            if existed: os.replace(dst, old)
            replaced.append((dst, old, existed))
            if rel == 'var/mailops.db':
                # Both paths are on the checked filesystem. Moving avoids a
                # third database-sized copy while free space is already low.
                os.replace(source, dst)
            elif source.is_dir():
                shutil.copytree(source, dst)
            else:
                shutil.copy2(source, dst)
        services.install_new_jobs(staged_root, target, backup)
        if smoke:
            smoke(target)
        else:
            subprocess.run([sys.executable, '-c', 'import velora_mailops.rules'], cwd=target,
                           env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=str(target)), check=True)
        recovery = {'release_digest': expected_digest, 'target': str(target),
                    'services': services.recovery_plan(), 'status': 'ready_to_activate'}
        (backup / 'receipt.json').write_text(json.dumps(recovery))
        # A service might write as soon as start begins, even if start then fails.
        activated = True
        services.start()
        services.verify_started()
        recovery['status'] = 'activated'
        (backup / 'receipt.json').write_text(json.dumps(recovery))
        return {'status': 'activated', 'backup': str(backup), 'digest': expected_digest}
    except Exception as exc:
        if activated:
            recovery['status'] = 'recovery_required'
            (backup / 'receipt.json').write_text(json.dumps(recovery))
            raise PostActivationFailure('Service activation began. Preserve the current database and inspect services before recovery. Release backup: ' + str(backup)) from exc
        rollback_errors = []
        try:
            services.rollback_new_jobs()
        except Exception as rollback_exc:
            rollback_errors.append('launchd configuration: ' + type(rollback_exc).__name__)
        for dst, old, existed in reversed(replaced):
            try:
                if dst.is_dir(): shutil.rmtree(dst)
                elif dst.exists(): dst.unlink()
                if existed: os.replace(old, dst)
            except Exception as rollback_exc:
                rollback_errors.append(str(dst.relative_to(target)) + ': ' + type(rollback_exc).__name__)
        if rollback_errors:
            (backup / 'receipt.json').write_text(json.dumps({'release_digest': expected_digest, 'target': str(target), 'status': 'manual_recovery_required', 'errors': rollback_errors}))
            raise RuntimeError('Rollback was incomplete; services remain stopped. Backup: ' + str(backup)) from exc
        if stopped:
            try:
                services.start()
                services.verify_started()
            except Exception as restart_exc:
                (backup / 'receipt.json').write_text(json.dumps({'release_digest': expected_digest, 'target': str(target), 'status': 'restart_of_previous_release_failed'}))
                raise RuntimeError('Previous files restored, but service restart failed. Backup: ' + str(backup)) from restart_exc
        (backup / 'receipt.json').write_text(json.dumps({'release_digest': expected_digest, 'target': str(target), 'status': 'rolled_back_before_activation'}))
        raise


def resume_after_activation(payload: Path, backup: Path, services: Any, verify_release: Any) -> Dict[str, Any]:
    """Resume the same release after a failed start, preserving the current DB.

    Caller must separately authorize service changes. This is forward recovery,
    not a rollback to earlier code or a replacement of the database.
    """
    payload = payload.resolve(); backup = backup.resolve()
    receipt = json.loads((backup / 'receipt.json').read_text())
    if receipt.get('status') != 'recovery_required':
        raise ValueError('release receipt does not require activation recovery')
    target = Path(receipt['target']).resolve()
    proposal = verify_release(payload)
    if proposal.get('digest_sha256') != receipt.get('release_digest'):
        raise ValueError('recovery release differs from the recorded release')
    labels = receipt.get('services')
    if not isinstance(labels, list) or not labels or any(not isinstance(label, str) for label in labels):
        raise ValueError('release receipt lacks the intended service list')
    for rel, expected in proposal['files'].items():
        path = target / rel
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError('installed release differs from the recorded package: ' + rel)
    services.ensure_started(labels)
    receipt['status'] = 'recovered_forward'
    (backup / 'receipt.json').write_text(json.dumps(receipt))
    return {'status': 'recovered_forward', 'target': str(target), 'services': labels}
