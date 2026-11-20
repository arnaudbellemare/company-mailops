import importlib.util
import os
import plistlib
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
from velora_mailops.database import StateStore
from velora_mailops.release_macos import MacServices
from velora_mailops.release_transaction import install

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('prepare_release',ROOT/'scripts/prepare-release.py')
prepare=importlib.util.module_from_spec(spec); spec.loader.exec_module(prepare)

class ReleaseEndToEndTest(unittest.TestCase):
    @patch("velora_mailops.release_transaction.shutil.disk_usage", return_value=SimpleNamespace(free=8*1024**3))
    def test_install_and_register_receiver_on_isolated_runtime(self, _disk):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); target=root/'runtime'; target.mkdir(); plists=root/'launchagents'; plists.mkdir()
            label='com.gestionvelora.mailops.sync'
            (plists/(label+'.plist')).write_bytes(plistlib.dumps({'Label':label,'ProgramArguments':['/bin/true']}))
            state=StateStore(str(target/'var/mailops.db'))
            with state.connect(immediate=True) as c: c.execute("insert into sync_state values('fixture','keep','now')")
            proposal=root/'proposal'; digest=prepare.prepare(proposal)['digest_sha256']; calls=[]
            def run(args,**kwargs):
                calls.append(args)
                if args[0].endswith('lsof'): return SimpleNamespace(returncode=0,stdout=str(os.getpid()))
                return SimpleNamespace(returncode=0,stdout='')
            services=MacServices([label],plists,run,health=lambda:True)
            result=install(proposal,target,root/'backups',services,digest,prepare.verify,lambda _:None)
            self.assertEqual(result['status'],'activated')
            self.assertEqual(StateStore(str(target/'var/mailops.db')).rows("select value from sync_state where key='fixture'")[0]['value'],'keep')
            self.assertTrue((plists/'com.gestionvelora.mailops.receiver-maintenance.plist').is_file())
            self.assertTrue(any('receiver-maintenance.plist' in ' '.join(args) for args in calls))
            self.assertTrue((Path(result['backup'])/'mailops.db').is_file())

if __name__ == '__main__': unittest.main()
