#!/usr/bin/env python3
"""Create an isolated synthetic MailOps database for manual CLI testing."""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from velora_mailops.beads import MemoryTaskStore
from velora_mailops.database import StateStore
from velora_mailops.engine import EngineOptions, MailOperationsEngine
from velora_mailops.mail_sync import MailSyncService
from velora_mailops.models import EmailAddress, EmailMessage, MessageSyncPage
from velora_mailops.outlook import FixtureOutlookClient
from velora_mailops.rules import RuleEngine


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, type=Path, help='New database path; existing files are refused')
    args = parser.parse_args(); db = args.db.expanduser().resolve()
    if db.exists():
        parser.error('database already exists; choose a new path')
    state = StateStore(str(db)); now = datetime.now(timezone.utc)
    message = EmailMessage(id='pilot-no-heat', subject='No heat unit 101', sender=EmailAddress('resident@example.test'), received_at=now, body_preview='Please help restore heat.', conversation_id='pilot-thread')
    class Provider(FixtureOutlookClient):
        def list_message_changes(self, cursor='', folder='inbox', limit=100):
            return MessageSyncPage(messages=[message] if folder == 'inbox' and not cursor else [], next_cursor='pilot-' + folder, folder=folder)
    provider = Provider([])
    engine = MailOperationsEngine(provider, MemoryTaskStore(), state, RuleEngine(str(ROOT / 'config/inbox-rules.json')))
    sync = MailSyncService(state, engine, 'gestion-velora', 'fixture', 'pilot@example.test')
    result = sync.sync(options=EngineOptions(create_tasks=True))
    if result['status'] != 'succeeded':
        raise RuntimeError('synthetic sync failed')
    print(json.dumps({'database': str(db), 'sync': result['status'], 'case': state.rows('SELECT case_key FROM cases')[0]['case_key'], 'urgent_message_id': message.id, 'outlook_writes': False}, indent=2))

if __name__ == '__main__': main()
