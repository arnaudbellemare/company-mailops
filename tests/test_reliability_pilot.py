import importlib.util
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from velora_mailops.alerts import acknowledge as acknowledge_alert
from velora_mailops.beads import MemoryTaskStore
from velora_mailops.database import StateStore
from velora_mailops.engine import EngineOptions, MailOperationsEngine
from velora_mailops.dispatch import dispatch
from velora_mailops.handoffs import acknowledge, create
from velora_mailops.models import EmailAddress, EmailMessage, InvoiceEvent, InvoiceState, MessageSyncPage
from velora_mailops.mail_sync import MailSyncService
from velora_mailops.outlook import FixtureOutlookClient
from velora_mailops.rules import RuleEngine
from velora_mailops.summaries import SummaryService

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('release_rehearsal', ROOT / 'scripts/rehearse-release.py')
release = importlib.util.module_from_spec(spec); spec.loader.exec_module(release)

class PilotTest(unittest.TestCase):
    def setUp(self):
        patcher=patch.object(release.shutil,'disk_usage',return_value=SimpleNamespace(free=8*1024**3))
        patcher.start(); self.addCleanup(patcher.stop)

    def test_synthetic_message_alert_handoff_invoice_evidence_and_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); state = StateStore(str(root / 'pilot.db'))
            engine = MailOperationsEngine(FixtureOutlookClient([]), MemoryTaskStore(), state, RuleEngine(str(ROOT / 'config/inbox-rules.json')))
            message = EmailMessage(id='pilot-heat', subject='No heat unit 101', sender=EmailAddress('resident@example.test'), received_at=datetime.now(timezone.utc), body_preview='Please restore heat', conversation_id='pilot-conversation')
            engine.process_message(message, EngineOptions(create_tasks=True))
            alert = state.rows('select * from urgent_alerts')[0]
            self.assertEqual(alert['message_id'], message.id)
            self.assertIn('pilot-heat', SummaryService(state).daily())
            commands = []
            def fake_run(command, **kwargs): commands.append(command)
            def fail_run(command, **kwargs): raise OSError('unavailable')
            self.assertEqual(dispatch(state, {}, fail_run)['failed'], 1)
            self.assertEqual(state.rows('select * from dispatch_receipts'), [])
            self.assertEqual(dispatch(state, {}, fake_run)['submitted'], 1)
            self.assertEqual(dispatch(state, {}, fake_run)['submitted'], 0)
            acknowledge_alert(state, message.id)
            self.assertEqual(state.rows('select status from urgent_alerts')[0]['status'], 'acknowledged')
            artifact = root / 'notes.txt'; artifact.write_text('synthetic evidence')
            handoff = create(state, alert['case_key'], 'triage', 'maintenance', 'Review heat', [message.id], [str(artifact)])
            self.assertEqual(state.rows('select status from agent_handoffs where handoff_id=?', (handoff,))[0]['status'], 'pending')
            self.assertEqual(dispatch(state, {}, fake_run)['unconfigured'], 1)
            with self.assertRaises(ValueError):
                dispatch(state, {'maintenance': 'bad/label'}, fake_run)
            self.assertEqual(dispatch(state, {'maintenance': 'com.example.maintenance'}, fake_run)['submitted'], 1)
            self.assertIn('com.example.maintenance', commands[-1][-1])
            artifact.write_text('changed after handoff')
            with self.assertRaisesRegex(ValueError, 'artifact changed'):
                acknowledge(state, handoff, 'maintenance')
            artifact.write_text('synthetic evidence')
            acknowledge(state, handoff, 'maintenance')
            self.assertEqual(state.rows('select status from agent_handoffs where handoff_id=?', (handoff,))[0]['status'], 'acknowledged')
            event = InvoiceEvent('square:1001', '1001', 'vendor.test', Decimal('100'), InvoiceState.UNPAID, 'invoice-1', datetime.now(timezone.utc))
            state.upsert_invoice(event)
            event2 = InvoiceEvent('square:1001', '1001', 'vendor.test', Decimal('120'), InvoiceState.UNPAID, 'invoice-2', datetime.now(timezone.utc))
            self.assertEqual(state.upsert_invoice(event2), InvoiceState.NEEDS_REVIEW)
            self.assertEqual(len(state.rows('select * from invoice_source_events')), 2)

    def test_incremental_mail_pilot_and_cursor_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            state = StateStore(str(Path(directory) / 'pilot.db'))
            now = datetime.now(timezone.utc)
            incoming = EmailMessage(id='pilot-in', subject='No water unit 101', sender=EmailAddress('resident@example.test'), received_at=now, body_preview='Please help', conversation_id='pilot-thread')
            class Provider(FixtureOutlookClient):
                def list_message_changes(self, cursor='', folder='inbox', limit=100):
                    return MessageSyncPage(messages=[incoming] if folder == 'inbox' and not cursor else [], next_cursor='cursor-' + folder, folder=folder)
                def set_categories(self, *args, **kwargs):
                    raise AssertionError('pilot attempted an Outlook category write')
                def create_reply_draft(self, *args, **kwargs):
                    raise AssertionError('pilot attempted an Outlook draft write')
            provider = Provider([])
            engine = MailOperationsEngine(provider, MemoryTaskStore(), state, RuleEngine(str(ROOT / 'config/inbox-rules.json')))
            sync = MailSyncService(state, engine, 'gestion-velora', 'fixture', 'pilot@example.test')
            first = sync.sync(options=EngineOptions(create_tasks=True))
            self.assertEqual(first['status'], 'succeeded')
            self.assertEqual(first['processed'], 1)
            self.assertEqual(sync.sync(options=EngineOptions(create_tasks=True))['processed'], 0)
            self.assertEqual(len(state.rows('select * from urgent_alerts')), 1)
            self.assertEqual(len(state.rows('select * from cases')), 1)

    def test_release_upgrades_an_offline_test_database(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'target'; target.mkdir(); (target / '.mailops-rehearsal').touch()
            db = target / 'var/mailops.db'; state = StateStore(str(db))
            with state.connect() as connection:
                connection.execute('DROP TABLE dispatch_receipts')
                connection.execute('DELETE FROM schema_migrations WHERE version=19')
                connection.execute('PRAGMA user_version=18')
            self.assertTrue(release.rehearse(target)['ok'])
            updated = StateStore(str(db))
            self.assertEqual(updated.rows('PRAGMA user_version')[0]['user_version'], 19)
            self.assertEqual(updated.rows("SELECT name FROM sqlite_master WHERE name='dispatch_receipts'")[0]['name'], 'dispatch_receipts')

    def test_release_database_failure_restores_original_data(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'target'; target.mkdir(); (target / '.mailops-rehearsal').touch()
            db = target / 'var/mailops.db'; state = StateStore(str(db))
            with state.connect() as connection:
                connection.execute("INSERT INTO sync_state(key,value,updated_at) VALUES('pilot-key','before','now')")
            with self.assertRaisesRegex(RuntimeError, 'injected'):
                release.rehearse(target, fail='var/mailops.db')
            restored = StateStore(str(db))
            self.assertEqual(restored.rows("SELECT value FROM sync_state WHERE key='pilot-key'")[0]['value'], 'before')
            self.assertFalse((target / 'velora_mailops').exists())

    def test_release_failure_restores_old_files(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'target'; target.mkdir(); (target / '.mailops-rehearsal').touch()
            (target / 'velora_mailops').mkdir(); (target / 'velora_mailops' / 'old.txt').write_text('old')
            with self.assertRaisesRegex(RuntimeError, 'injected'):
                release.rehearse(target, fail=True)
            self.assertEqual((target / 'velora_mailops' / 'old.txt').read_text(), 'old')
            self.assertFalse((target / 'velora_mailops' / 'database.py').exists())
            result = release.rehearse(target)
            self.assertTrue(result['ok'])
            self.assertTrue((target / 'velora_mailops' / 'database.py').exists())
            release.rollback(target, Path(result['backup']))
            self.assertEqual((target / 'velora_mailops' / 'old.txt').read_text(), 'old')
            self.assertFalse((target / 'velora_mailops' / 'database.py').exists())

if __name__ == '__main__': unittest.main()
