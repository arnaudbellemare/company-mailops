#!/usr/bin/env python3
"""Review a forward recovery that restarts missing jobs without restoring SQLite."""
import argparse
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from velora_mailops.release_macos import MacServices
from velora_mailops.release_transaction import resume_after_activation


def verify_package(path):
    spec = importlib.util.spec_from_file_location('prepare_release', ROOT / 'scripts/prepare-release.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module.verify(path)


def review(payload, backup):
    proposal = verify_package(payload)
    for rel in ('scripts/recover-approved.py', 'scripts/prepare-release.py',
                'velora_mailops/release_transaction.py', 'velora_mailops/release_macos.py'):
        if hashlib.sha256((ROOT / rel).read_bytes()).hexdigest() != proposal['files'].get(rel):
            raise ValueError('running recovery code differs from staged release: ' + rel)
    receipt = json.loads((backup / 'receipt.json').read_text())
    if receipt.get('status') != 'recovery_required' or receipt.get('release_digest') != proposal['digest_sha256']:
        raise ValueError('receipt does not match a release requiring recovery')
    plan = {'release_digest': proposal['digest_sha256'], 'backup': str(backup.resolve()),
            'target': receipt['target'], 'services': receipt['services'],
            'action': 'Start missing services using the same release; do not replace the current database.'}
    encoded = json.dumps(plan, sort_keys=True, separators=(',', ':')).encode()
    return plan, hashlib.sha256(encoded).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('payload', type=Path); parser.add_argument('backup', type=Path)
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args(); payload = args.payload.resolve(); backup = args.backup.resolve()
    plan, digest = review(payload, backup)
    print(json.dumps({'review': plan, 'review_sha256': digest}, indent=2))
    if not args.execute: return 0
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError('recovery requires the owner at an interactive terminal')
    phrase = 'APPROVE RECOVERY ' + digest
    print('Owner approval phrase: ' + phrase)
    if input('Owner: type the phrase exactly to approve this recovery: ').strip() != phrase:
        raise RuntimeError('recovery approval did not match the exact review')
    if review(payload, backup)[1] != digest:
        raise RuntimeError('recovery scope changed; review again')
    fd, _ = tempfile.mkstemp(prefix='recovery-approval-'+digest+'-', suffix='.json', dir=backup)
    with os.fdopen(fd, 'w') as handle:
        json.dump({'review': plan, 'review_sha256': digest, 'owner_words': phrase,
                   'recorded_at': datetime.now(timezone.utc).isoformat(),
                   'channel': 'interactive_terminal'}, handle, indent=2)
    print(json.dumps(resume_after_activation(payload, backup, MacServices([]), verify_package), indent=2))
    return 0

if __name__ == '__main__': raise SystemExit(main())
