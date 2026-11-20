import importlib.util
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from velora_mailops.database import StateStore
from velora_mailops.models import EmailAddress, EmailMessage
from velora_mailops.rules import RuleEngine

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('reliability_check', ROOT / 'scripts/reliability-check.py')
checks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checks)

class ReliabilityTests(unittest.TestCase):
    def test_message_waits_for_writer_before_reading_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'state.db'
            state = StateStore(str(path))
            blocker = sqlite3.connect(str(path), check_same_thread=False)
            blocker.execute('BEGIN IMMEDIATE')
            message = EmailMessage(id='test-message', subject='Test', sender=EmailAddress('a@example.test'), received_at=datetime.now(timezone.utc), body_preview='Hello')
            classification = RuleEngine(str(ROOT / 'config/inbox-rules.json')).classify(message)
            errors = []
            def write():
                try:
                    state.upsert_message(message, classification)
                except Exception as exc:
                    errors.append(exc)
            thread = threading.Thread(target=write)
            thread.start()
            time.sleep(.15)
            blocker.commit()
            blocker.close()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(state.rows('SELECT id FROM messages WHERE id=?', ('test-message',))[0]['id'], 'test-message')

    def test_initialize_does_not_treat_lock_as_fresh_schema(self):
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / 'state.db')
            StateStore(path)
            with patch('velora_mailops.database.sqlite3.connect', side_effect=sqlite3.OperationalError('database is locked')):
                with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                    StateStore(path)

    def test_financial_exception_precedes_generic_interac_rule(self):
        engine = RuleEngine(str(ROOT / 'config/inbox-rules.json'))
        message = EmailMessage(id='expired', subject='Interac transfer expired', sender=EmailAddress('notice@payments.interac.ca'), received_at=datetime.now(timezone.utc), body_preview='')
        result = engine.classify(message)
        self.assertEqual(result.rule_id, 'financial-exception')
        self.assertTrue(result.actionable)

    def test_regular_interac_does_not_match_exception_rule(self):
        engine = RuleEngine(str(ROOT / 'config/inbox-rules.json'))
        message = EmailMessage(id='normal', subject='Interac confirmation', sender=EmailAddress('notice@payments.interac.ca'), received_at=datetime.now(timezone.utc), body_preview='')
        self.assertNotEqual(engine.classify(message).rule_id, 'financial-exception')

    def test_freshness_requires_both_folders_and_flags_stale(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'state.db'
            db = sqlite3.connect(path)
            db.execute('create table mail_sync_runs(folder text, status text, completed_at text)')
            now = datetime.now(timezone.utc)
            db.executemany('insert into mail_sync_runs values(?,?,?)', [('inbox','succeeded',now.isoformat()), ('sentitems','succeeded',(now-timedelta(minutes=45)).isoformat())])
            db.commit(); db.close()
            result = checks.sync_health(path, 30, now)
            self.assertTrue(result['inbox']['healthy'])
            self.assertFalse(result['sentitems']['healthy'])

if __name__ == '__main__':
    unittest.main()
