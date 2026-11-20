#!/usr/bin/env python3
"""Create a reviewable, immutable-by-verification MailOps release proposal.

Preparation never changes the installed service or grants deployment approval.
"""
import argparse
import hashlib
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INCLUDE = ('velora_mailops', 'scripts', 'config/inbox-rules.json', 'config/launchd/com.gestionvelora.mailops.dispatch.plist', 'config/agent-wake-labels.json', 'config/launchd/com.gestionvelora.mailops.receiver-operations.plist', 'config/launchd/com.gestionvelora.mailops.receiver-finance.plist', 'config/launchd/com.gestionvelora.mailops.receiver-maintenance.plist')


def checksums(directory):
    result = {}
    for item in sorted(directory.rglob('*')):
        if item.is_symlink():
            raise ValueError('symlinks are not permitted')
        if item.is_file():
            result[str(item.relative_to(directory))] = hashlib.sha256(item.read_bytes()).hexdigest()
    return result


def prepare(destination):
    destination = destination.resolve()
    if destination.exists():
        raise ValueError('destination already exists')
    destination.mkdir(parents=True, mode=0o700)
    try:
        payload = destination / 'payload'
        for rel in INCLUDE:
            source = ROOT / rel; target = payload / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_symlink():
                raise ValueError('symlinks are not permitted')
            if source.is_dir():
                shutil.copytree(source, target, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.bak*', 'DEPLOYED'), symlinks=True)
            else:
                shutil.copy2(source, target)
        files = checksums(payload)
        encoded = json.dumps({'version': 1, 'files': files}, sort_keys=True, separators=(',', ':')).encode()
        digest = hashlib.sha256(encoded).hexdigest()
        proposal = {'version': 1, 'digest_sha256': digest, 'files': files,
                    'scope': 'code, scripts, inbox rules and dispatch launchd template',
                    'excludes': 'database, secrets, other runtime configuration and existing launchd jobs',
                    'approval': 'not requested or granted'}
        (destination / 'proposal.json').write_text(json.dumps(proposal, indent=2, sort_keys=True) + '\n')
        return proposal
    except Exception:
        shutil.rmtree(destination)
        raise


def verify(destination):
    proposal = json.loads((destination / 'proposal.json').read_text())
    actual = checksums(destination / 'payload')
    encoded = json.dumps({'version': 1, 'files': actual}, sort_keys=True, separators=(',', ':')).encode()
    if actual != proposal.get('files') or hashlib.sha256(encoded).hexdigest() != proposal.get('digest_sha256'):
        raise ValueError('release proposal changed after preparation')
    return proposal


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepare', 'verify'])
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    result = prepare(args.destination) if args.action == 'prepare' else verify(args.destination)
    print(json.dumps({'digest_sha256': result['digest_sha256'], 'files': len(result['files']), 'approval': result['approval']}, indent=2))

if __name__ == '__main__': main()
