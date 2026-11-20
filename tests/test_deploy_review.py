import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from io import StringIO

ROOT=Path(__file__).resolve().parents[1]
def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path); obj=importlib.util.module_from_spec(spec); spec.loader.exec_module(obj); return obj
prepare=load('prepare',ROOT/'scripts/prepare-release.py')
deploy=load('deploy',ROOT/'scripts/deploy-approved.py')

class ReviewTest(unittest.TestCase):
    def test_review_binds_release_and_affected_services(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); proposal=root/'release'; agents=root/'agents'; agents.mkdir()
            prepare.prepare(proposal)
            (agents/'com.gestionvelora.mailops.sync.plist').write_text('<?xml version="1.0"?><plist version="1.0"><dict><key>Label</key><string>com.gestionvelora.mailops.sync</string></dict></plist>')
            review,digest=deploy.make_review(proposal,root/'target',agents)
            self.assertEqual(review['existing_services'],['com.gestionvelora.mailops.sync'])
            self.assertEqual(len(digest),64)
            (agents/'com.gestionvelora.mailops.daily.plist').write_text('<?xml version="1.0"?><plist version="1.0"><dict><key>Label</key><string>com.gestionvelora.mailops.daily</string></dict></plist>')
            self.assertNotEqual(digest,deploy.make_review(proposal,root/'target',agents)[1])

    def test_exact_owner_confirmation_is_recorded_before_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); proposal=root/'release'; prepare.prepare(proposal)
            target=root/'runtime'; target.mkdir(); agents=root/'agents'; agents.mkdir()
            review,digest=deploy.make_review(proposal,target,agents)
            output=StringIO()
            with patch.object(deploy,'LIVE',target), patch.object(deploy,'AGENTS',agents), \
                 patch('sys.argv',['deploy-approved',str(proposal),'--execute']), \
                 patch.object(deploy.sys.stdin,'isatty',return_value=True), \
                 patch.object(output,'isatty',return_value=True), patch('sys.stdout',output), \
                 patch('builtins.input',return_value='APPROVE RELEASE '+digest), \
                 patch.object(deploy,'MacServices'), \
                 patch.object(deploy,'install',return_value={'status':'activated'}) as installer:
                self.assertEqual(deploy.main(),0)
                receipt=next((target/'var/release-backups').glob('owner-approval-'+digest+'-*.json'))
                import json
                record=json.loads(receipt.read_text())
                self.assertEqual(record['owner_words'],'APPROVE RELEASE '+digest)
                self.assertEqual(record['review']['release_digest'],review['release_digest'])
                self.assertEqual(receipt.stat().st_mode & 0o777,0o600)
                installer.assert_called_once()

    def test_failed_attempt_can_be_reapproved_without_overwriting_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); proposal=root/'release'; prepare.prepare(proposal)
            target=root/'runtime'; target.mkdir(); agents=root/'agents'; agents.mkdir()
            _,digest=deploy.make_review(proposal,target,agents)
            output=StringIO()
            with patch.object(deploy,'LIVE',target), patch.object(deploy,'AGENTS',agents), \
                 patch('sys.argv',['deploy-approved',str(proposal),'--execute']), \
                 patch.object(deploy.sys.stdin,'isatty',return_value=True), \
                 patch.object(output,'isatty',return_value=True), patch('sys.stdout',output), \
                 patch('builtins.input',return_value='APPROVE RELEASE '+digest) as approve, \
                 patch.object(deploy,'MacServices'), \
                 patch.object(deploy,'install',side_effect=[RuntimeError('not enough free disk space'), {'status':'activated'}]):
                with self.assertRaisesRegex(RuntimeError,'free disk space'):
                    deploy.main()
                self.assertEqual(deploy.main(),0)
            receipts=list((target/'var/release-backups').glob('owner-approval-'+digest+'-*.json'))
            self.assertEqual(len(receipts),2)
            self.assertEqual(approve.call_count,2)
            self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in receipts))

    def test_noninteractive_execution_never_deploys(self):
        with tempfile.TemporaryDirectory() as directory:
            proposal=Path(directory)/'release'; prepare.prepare(proposal)
            with patch('sys.argv',['deploy-approved',str(proposal),'--execute']), patch.object(deploy.sys.stdin,'isatty',return_value=False), patch('sys.stdout',new_callable=StringIO), patch.object(deploy,'install') as install:
                with self.assertRaisesRegex(RuntimeError,'interactive terminal'):
                    deploy.main()
                install.assert_not_called()

if __name__ == '__main__': unittest.main()
