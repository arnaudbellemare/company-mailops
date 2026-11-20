import json
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from velora_mailops.beads import MemoryTaskStore
from velora_mailops.database import StateStore
from velora_mailops.dispatch import dispatch
from velora_mailops.engine import EngineOptions, MailOperationsEngine
from velora_mailops.handoff_receiver import receive, codex_review
from velora_mailops.handoffs import create
from velora_mailops.handoff_reviews import read_review
from velora_mailops.models import EmailAddress, EmailMessage
from velora_mailops.outlook import FixtureOutlookClient
from velora_mailops.rules import RuleEngine

ROOT=Path(__file__).resolve().parents[1]
class ReceiverTest(unittest.TestCase):
    def test_handoff_retries_until_review_and_acknowledgment(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); state=StateStore(str(root/'test.db'))
            engine=MailOperationsEngine(FixtureOutlookClient([]),MemoryTaskStore(),state,RuleEngine(str(ROOT/'config/inbox-rules.json')))
            message=EmailMessage(id='source-1',subject='No heat',sender=EmailAddress('a@example.test'),received_at=datetime.now(timezone.utc),body_preview='No heat',conversation_id='thread')
            engine.process_message(message,EngineOptions())
            case=state.rows('select case_key from cases')[0]['case_key']
            hid=create(state,case,'triage','maintenance-dispatcher','Review', ['source-1'],[])
            calls=[]
            def run(command, **kwargs): calls.append(command)
            labels={'maintenance-dispatcher':'com.gestionvelora.mailops.receiver-maintenance'}
            self.assertEqual(dispatch(state,labels,run)['submitted'],2)
            self.assertEqual(dispatch(state,labels,run)['submitted'],1)
            def fail(bundle): raise RuntimeError('model unavailable')
            self.assertEqual(receive(state,'maintenance-dispatcher',root/'reviews',fail,'test')['failed'],1)
            self.assertEqual(state.rows('select status from agent_handoffs')[0]['status'],'pending')
            def model(bundle):
                self.assertEqual(bundle['messages'][0]['id'],'source-1')
                return 'Heat unavailable [source-1]. Review required.'
            self.assertEqual(receive(state,'maintenance-dispatcher',root/'reviews',model,'test')['reviewed'],1)
            saved=read_review(root/'reviews',hid)
            self.assertEqual(saved['review_status'],'unverified_human_review_required')
            self.assertEqual(saved['source_message_ids'],['source-1'])
            with self.assertRaisesRegex(ValueError, 'invalid handoff'):
                read_review(root/'reviews', '../bad')
            self.assertEqual(state.rows('select status from agent_handoffs')[0]['status'],'acknowledged')
            self.assertEqual(dispatch(state,labels,run)['submitted'],0)

    def test_open_urgent_alert_is_retried_until_acknowledged(self):
        with tempfile.TemporaryDirectory() as temp:
            state=StateStore(str(Path(temp)/'test.db'))
            with state.connect(immediate=True) as conn:
                conn.execute("insert into urgent_alerts(message_id,case_key,reason,created_at) values('m','c','review','now')")
            t=datetime(2026,1,1,tzinfo=timezone.utc); calls=[]
            def run(command, **kwargs): calls.append(command)
            self.assertEqual(dispatch(state,{},run,now=t)['submitted'],1)
            self.assertEqual(dispatch(state,{},run,now=t+timedelta(minutes=14))['submitted'],0)
            self.assertEqual(dispatch(state,{},run,now=t+timedelta(minutes=15))['submitted'],1)
            from velora_mailops.alerts import acknowledge
            acknowledge(state,'m')
            self.assertEqual(dispatch(state,{},run,now=t+timedelta(minutes=30))['submitted'],0)

    def test_codex_is_read_only_and_receives_evidence_as_stdin(self):
        calls=[]
        def run(command, **kwargs):
            calls.append((command,kwargs))
            Path(command[command.index('--output-last-message')+1]).write_text('Review [source-1].')
        result=codex_review({'id':'source-1'},executable='/test/codex',run=run)
        self.assertEqual(result,'Review [source-1].')
        command, kwargs=calls[0]
        self.assertIn('--ignore-user-config',command)
        self.assertIn('mcp_servers={}',command)
        self.assertIn('--ephemeral',command)
        self.assertEqual(command[command.index('--sandbox')+1],'read-only')
        self.assertIn('source-1',kwargs['input'])
        self.assertNotIn('source-1',command)

if __name__ == '__main__': unittest.main()
