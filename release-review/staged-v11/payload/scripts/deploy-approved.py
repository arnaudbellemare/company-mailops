#!/usr/bin/env python3
"""Review and execute a digest-bound MailOps release at an owner terminal.

The terminal confirmation is an additional check, not proof of the operator's
identity. The owner must explicitly approve the same review in their own words.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import plistlib
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from velora_mailops.release_macos import MacServices
from velora_mailops.release_transaction import install

LIVE = Path.home() / 'Library/Application Support/GestionVeloraMailOps'
AGENTS = Path.home() / 'Library/LaunchAgents'
NEW = ['com.gestionvelora.mailops.dispatch', 'com.gestionvelora.mailops.receiver-operations',
       'com.gestionvelora.mailops.receiver-finance', 'com.gestionvelora.mailops.receiver-maintenance']


def load_verifier():
    spec = importlib.util.spec_from_file_location('mailops_prepare', ROOT / 'scripts/prepare-release.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module.verify


def make_review(proposal_path, target=None, agents=None):
    target = target or LIVE
    agents = agents or AGENTS
    proposal = load_verifier()(proposal_path)
    # The reviewed payload must include the exact installer code that will run,
    # not just the files it plans to copy.
    for rel in ('scripts/deploy-approved.py', 'scripts/deploy-mailops.sh', 'scripts/recover-approved.py',
                'scripts/prepare-release.py', 'velora_mailops/release_transaction.py',
                'velora_mailops/release_macos.py'):
        actual = hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()
        if proposal['files'].get(rel) != actual:
            raise ValueError('running installer differs from staged release: ' + rel)
    for label in NEW:
        if 'config/launchd/' + label + '.plist' not in proposal['files']:
            raise ValueError('release lacks expected service: ' + label)
    labels = []
    for path in sorted(agents.glob('com.gestionvelora.mailops.*.plist')):
        data = plistlib.loads(path.read_bytes()); label = data.get('Label','')
        if label != path.stem or not label.startswith('com.gestionvelora.mailops.'):
            raise ValueError('installed launchd label does not match its file')
        labels.append(label)
    review = {'release_digest': proposal['digest_sha256'], 'target': str(target.resolve()),
              'existing_services': labels, 'new_services': NEW,
              'backup': 'SQLite snapshot and prior code, rules, scripts, and changed launchd files',
              'rollback_before_restart': 'restore prior files and database, then restart previously loaded jobs',
              'after_restart': 'preserve current database; owner-reviewed forward recovery can start missing services using the same release; earlier-code rollback requires compatibility verification',
              'agent': 'Codex ephemeral read-only review; message previews go to the configured Codex provider and drafts require human review',
              'urgent_alerts': 'attempt a macOS banner and Glass sound; retry open alerts every 15 minutes',
              'outlook': 'scheduled synchronization uses read-only provider operations',
              'known_issue': 'live database already has candidate migrations 18 and 19 from an unverified source',
              'owner_authorization': 'explicit owner approval of this exact review is required'}
    encoded=json.dumps(review,sort_keys=True,separators=(',',':')).encode()
    return review, hashlib.sha256(encoded).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('proposal',type=Path)
    parser.add_argument('--execute',action='store_true',help='Owner-only interactive deployment after explicit approval')
    args=parser.parse_args(); proposal=args.proposal.resolve()
    review, review_hash = make_review(proposal)
    print(json.dumps({'review':review,'review_sha256':review_hash},indent=2))
    if not args.execute: return 0
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError('execution requires an owner at an interactive terminal')
    phrase='APPROVE RELEASE ' + review_hash
    print('Owner approval phrase: ' + phrase)
    typed=input('Owner: type the phrase exactly to approve this review: ').strip()
    if typed != phrase:
        raise RuntimeError('owner approval did not match the exact review')
    # Recheck the full scope after the owner enters their words.
    if make_review(proposal)[1] != review_hash:
        raise RuntimeError('release or affected-service list changed; review again')
    backup_root=LIVE/'var/release-backups'; backup_root.mkdir(mode=0o700,parents=True,exist_ok=True)
    # Every attempt requires a fresh confirmation and keeps its own receipt.
    # A failed attempt must not prevent a later retry of the same review.
    fd, receipt_name = tempfile.mkstemp(prefix='owner-approval-'+review_hash+'-',
                                        suffix='.json', dir=backup_root)
    receipt=Path(receipt_name)
    with os.fdopen(fd,'w') as f:
        json.dump({'review':review,'review_sha256':review_hash,'owner_words':typed,'recorded_at':datetime.now(timezone.utc).isoformat(),'channel':'interactive_terminal'},f,indent=2)
    services=MacServices(review['existing_services'])
    result=install(proposal,LIVE,backup_root,services,review['release_digest'],load_verifier())
    print(json.dumps(result,indent=2))
    return 0

if __name__ == '__main__': raise SystemExit(main())
