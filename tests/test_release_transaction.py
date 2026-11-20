import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from pathlib import Path
from velora_mailops.database import StateStore
from velora_mailops.release_transaction import PostActivationFailure, install, resume_after_activation

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('prepare_release', ROOT / 'scripts/prepare-release.py')
prepare = importlib.util.module_from_spec(spec); spec.loader.exec_module(prepare)

class Services:
    def __init__(self, fail_start=False): self.stopped=False; self.starts=0; self.fail_start=fail_start
    def stop(self): self.stopped=True
    def require_no_open_database(self, database):
        if not self.stopped: raise AssertionError('services not stopped')
    def verify_started(self): pass
    def install_new_jobs(self, *args): pass
    def rollback_new_jobs(self): pass
    def recovery_plan(self): return ['com.gestionvelora.mailops.sync']
    def ensure_started(self, labels): self.recovered=labels
    def start(self):
        self.starts += 1
        if self.fail_start: raise RuntimeError('injected activation failure')
        self.stopped=False

class ReleaseTransactionTest(unittest.TestCase):
    def setUp(self):
        patcher=patch('velora_mailops.release_transaction.shutil.disk_usage', return_value=SimpleNamespace(free=8*1024**3))
        patcher.start(); self.addCleanup(patcher.stop)

    def setup_release(self, root):
        proposal = root / 'proposal'; target = root / 'target'; target.mkdir()
        digest = prepare.prepare(proposal)['digest_sha256']
        (target / 'velora_mailops').mkdir(); (target / 'velora_mailops/old.txt').write_text('old')
        state = StateStore(str(target / 'var/mailops.db'))
        with state.connect(immediate=True) as conn:
            conn.execute("insert into sync_state(key,value,updated_at) values('pilot','before','now')")
        return proposal, target, digest

    def test_smoke_failure_rolls_back_before_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); proposal,target,digest=self.setup_release(root); services=Services()
            def fail(_): raise RuntimeError('injected smoke failure')
            with self.assertRaisesRegex(RuntimeError, 'injected smoke'):
                install(proposal,target,root/'backups',services,digest,prepare.verify,fail)
            self.assertEqual((target/'velora_mailops/old.txt').read_text(), 'old')
            self.assertEqual(StateStore(str(target/'var/mailops.db')).rows("select value from sync_state where key='pilot'")[0]['value'],'before')
            self.assertEqual(services.starts,1)

    def test_forward_recovery_retains_work_written_during_failed_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); proposal,target,digest=self.setup_release(root)
            class WriteThenFail(Services):
                def start(self):
                    with StateStore(str(target/'var/mailops.db')).connect(immediate=True) as conn:
                        conn.execute("insert into sync_state(key,value,updated_at) values('new-work','keep','now')")
                    raise RuntimeError('injected failure')
            services=WriteThenFail()
            with self.assertRaises(PostActivationFailure):
                install(proposal,target,root/'backups',services,digest,prepare.verify,lambda _: None)
            backup=next((root/'backups').glob('mailops-release-*'))
            result=resume_after_activation(proposal,backup,services,prepare.verify)
            self.assertEqual(result['status'],'recovered_forward')
            self.assertEqual(services.recovered,['com.gestionvelora.mailops.sync'])
            self.assertEqual(StateStore(str(target/'var/mailops.db')).rows("select value from sync_state where key='new-work'")[0]['value'],'keep')

    def test_forward_recovery_refuses_changed_installed_code(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); proposal,target,digest=self.setup_release(root); services=Services(fail_start=True)
            with self.assertRaises(PostActivationFailure):
                install(proposal,target,root/'backups',services,digest,prepare.verify,lambda _: None)
            backup=next((root/'backups').glob('mailops-release-*'))
            (target/'velora_mailops/rules.py').write_text('changed')
            with self.assertRaisesRegex(ValueError,'installed release differs'):
                resume_after_activation(proposal,backup,services,prepare.verify)
            self.assertFalse(hasattr(services,'recovered'))

    def test_recovery_receipt_can_resume_in_a_new_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); proposal,target,digest=self.setup_release(root)
            class WriteThenFail(Services):
                def start(self):
                    with StateStore(str(target/'var/mailops.db')).connect(immediate=True) as conn:
                        conn.execute("insert into sync_state(key,value,updated_at) values('new-work','keep','now')")
                    raise RuntimeError('injected failure')
            with self.assertRaises(PostActivationFailure):
                install(proposal,target,root/'backups',WriteThenFail(),digest,prepare.verify,lambda _: None)
            backup=next((root/'backups').glob('mailops-release-*'))
            code='''import importlib.util,json,sys\nfrom pathlib import Path\nfrom velora_mailops.release_transaction import resume_after_activation\nspec=importlib.util.spec_from_file_location("prepare",sys.argv[1]+"/scripts/prepare-release.py"); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\nclass Services:\n def ensure_started(self,labels): assert labels == ["com.gestionvelora.mailops.sync"]\nprint(json.dumps(resume_after_activation(Path(sys.argv[2]),Path(sys.argv[3]),Services(),m.verify)))'''
            result=subprocess.run([sys.executable,'-c',code,str(ROOT),str(proposal),str(backup)],cwd=directory,env=dict(os.environ,PYTHONPATH=str(ROOT)),capture_output=True,text=True,check=True)
            self.assertEqual(json.loads(result.stdout)['status'],'recovered_forward')
            self.assertEqual(StateStore(str(target/'var/mailops.db')).rows("select value from sync_state where key='new-work'")[0]['value'],'keep')

    def test_restart_failure_does_not_restore_old_database(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); proposal,target,digest=self.setup_release(root)
            class WriteThenFail(Services):
                def start(self):
                    self.starts += 1
                    state=StateStore(str(target/'var/mailops.db'))
                    with state.connect(immediate=True) as conn:
                        conn.execute("insert into sync_state(key,value,updated_at) values('new-work','preserve','now')")
                    raise RuntimeError('injected activation failure after write')
            services=WriteThenFail()
            with self.assertRaises(PostActivationFailure) as failure:
                install(proposal,target,root/'backups',services,digest,prepare.verify,lambda _: None)
            backups=list((root/'backups').glob('mailops-release-*'))
            self.assertEqual(len(backups),1)
            self.assertIn(str(backups[0]),str(failure.exception))
            import json
            self.assertEqual(json.loads((backups[0]/'receipt.json').read_text())['status'],'recovery_required')
            self.assertTrue((target/'velora_mailops/database.py').exists())
            self.assertEqual(StateStore(str(target/'var/mailops.db')).rows("select value from sync_state where key='new-work'")[0]['value'], 'preserve')
            self.assertEqual(services.starts,1)

    def test_incomplete_rollback_leaves_services_stopped(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); proposal,target,digest=self.setup_release(root)
            class BadRollback(Services):
                def rollback_new_jobs(self): raise OSError('injected restore failure')
            services=BadRollback()
            def fail(_): raise RuntimeError('injected smoke failure')
            with self.assertRaisesRegex(RuntimeError,'services remain stopped'):
                install(proposal,target,root/'backups',services,digest,prepare.verify,fail)
            self.assertEqual(services.starts,0)
            self.assertEqual((target/'velora_mailops/old.txt').read_text(),'old')

    def test_low_space_stops_before_service_shutdown(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); proposal,target,digest=self.setup_release(root); services=Services()
            with patch('velora_mailops.release_transaction.shutil.disk_usage', return_value=SimpleNamespace(free=100)):
                with self.assertRaisesRegex(RuntimeError,'not enough free disk space'):
                    install(proposal,target,root/'backups',services,digest,prepare.verify)
            self.assertFalse(services.stopped)

    def test_changed_approval_stops_before_service_shutdown(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); proposal,target,digest=self.setup_release(root); services=Services()
            with self.assertRaisesRegex(ValueError,'approved digest'):
                install(proposal,target,root/'backups',services,'wrong',prepare.verify)
            self.assertFalse(services.stopped)

if __name__ == '__main__': unittest.main()
