import importlib.util
import json
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    obj = importlib.util.module_from_spec(spec); spec.loader.exec_module(obj); return obj
prepare = load('prepare_recovery_test', ROOT / 'scripts/prepare-release.py')
recover = load('recovery_test', ROOT / 'scripts/recover-approved.py')

class RecoveryReviewTest(unittest.TestCase):
    def test_review_binds_target_release_and_services(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); payload = root/'release'; proposal = prepare.prepare(payload)
            backup = root/'backup'; backup.mkdir(); receipt = backup/'receipt.json'
            data = {'status':'recovery_required', 'target':str(root/'target'),
                    'release_digest':proposal['digest_sha256'], 'services':['com.gestionvelora.mailops.sync']}
            receipt.write_text(json.dumps(data))
            plan, first = recover.review(payload, backup)
            self.assertEqual(plan['release_digest'], proposal['digest_sha256'])
            data['services'].append('com.gestionvelora.mailops.dispatch'); receipt.write_text(json.dumps(data))
            self.assertNotEqual(first, recover.review(payload, backup)[1])

    def test_noninteractive_cannot_start_services(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); payload = root/'release'; proposal = prepare.prepare(payload)
            backup = root/'backup'; backup.mkdir()
            (backup/'receipt.json').write_text(json.dumps({'status':'recovery_required', 'target':str(root/'target'), 'release_digest':proposal['digest_sha256'], 'services':['com.gestionvelora.mailops.sync']}))
            with patch('sys.argv',['recover-approved',str(payload),str(backup),'--execute']), patch.object(recover.sys.stdin,'isatty',return_value=False), patch('sys.stdout',new_callable=StringIO), patch.object(recover,'resume_after_activation') as resume:
                with self.assertRaisesRegex(RuntimeError,'interactive terminal'): recover.main()
                resume.assert_not_called()

    def test_interactive_approval_is_recorded_before_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); payload=root/'release'; proposal=prepare.prepare(payload)
            backup=root/'backup'; backup.mkdir()
            (backup/'receipt.json').write_text(json.dumps({'status':'recovery_required', 'target':str(root/'target'), 'release_digest':proposal['digest_sha256'], 'services':['com.gestionvelora.mailops.sync']}))
            _,digest=recover.review(payload,backup); output=StringIO()
            with patch('sys.argv',['recover-approved',str(payload),str(backup),'--execute']), \
                 patch.object(recover.sys.stdin,'isatty',return_value=True), \
                 patch.object(output,'isatty',return_value=True), patch('sys.stdout',output), \
                 patch('builtins.input',return_value='APPROVE RECOVERY '+digest), \
                 patch.object(recover,'MacServices'), \
                 patch.object(recover,'resume_after_activation',return_value={'status':'recovered_forward'}) as resume:
                self.assertEqual(recover.main(),0)
                record=next(backup.glob('recovery-approval-'+digest+'-*.json'))
                self.assertEqual(json.loads(record.read_text())['owner_words'],'APPROVE RECOVERY '+digest)
                self.assertEqual(record.stat().st_mode & 0o777,0o600)
                resume.assert_called_once()

if __name__ == '__main__': unittest.main()
