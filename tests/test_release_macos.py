import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from velora_mailops.release_macos import MacServices

class MacServicesTest(unittest.TestCase):
    def test_service_stop_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); label='com.gestionvelora.mailops.sync'; (root/(label+'.plist')).write_text('plist')
            calls=[]
            def run(args, **kwargs):
                calls.append(args); return SimpleNamespace(returncode=0,stdout='')
            service=MacServices([label],root,run); service.stop(); service.start()
            self.assertTrue(any(x[1]=='bootout' for x in calls))
            self.assertTrue(any(x[1]=='bootstrap' for x in calls))

    def test_receiver_templates_are_rendered_and_restored_on_abort(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); plists=root/'agents'; plists.mkdir(); backup=root/'backup'; backup.mkdir()
            existing=plists/'com.gestionvelora.mailops.dispatch.plist'; existing.write_text('original')
            service=MacServices([],plists,lambda args, **kwargs: SimpleNamespace(returncode=0,stdout=''))
            staged=Path(__file__).resolve().parents[1]
            service.install_new_jobs(staged,root/'runtime',backup)
            self.assertIn(str(root/'runtime'), existing.read_text())
            self.assertEqual(len(service.new_jobs),4)
            service.rollback_new_jobs()
            self.assertEqual(existing.read_text(),'original')
            self.assertFalse((plists/'com.gestionvelora.mailops.receiver-maintenance.plist').exists())

    def test_dashboard_health_required_after_restart(self):
        service=MacServices([],run=lambda args, **kwargs: SimpleNamespace(returncode=0,stdout=''), health=lambda: True)
        service.started=['com.gestionvelora.mailops.kanban']
        service.verify_started()
        service.health=lambda: False
        from unittest.mock import patch
        with patch('velora_mailops.release_macos.time.sleep'):
            with self.assertRaisesRegex(RuntimeError, 'health check'):
                service.verify_started()

    def test_dashboard_probe_allows_slow_startup(self):
        opener=MagicMock()
        opener.open.return_value.__enter__.return_value.status=200
        with patch('velora_mailops.release_macos.urllib.request.build_opener',return_value=opener):
            self.assertTrue(MacServices._dashboard_health())
        opener.open.assert_called_once_with('http://127.0.0.1:8765/api/health',timeout=15)

    def test_retry_after_partial_start_only_bootstraps_failed_jobs(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            sync='com.gestionvelora.mailops.sync'
            dispatch='com.gestionvelora.mailops.dispatch'
            attempts=[]
            def run(args, **kwargs):
                if args[1] == 'bootstrap':
                    label=Path(args[-1]).stem
                    attempts.append(label)
                    return SimpleNamespace(returncode=int(label == dispatch and attempts.count(dispatch) == 1), stdout='')
                return SimpleNamespace(returncode=0, stdout='')
            service=MacServices([], root, run)
            service.stopped=[(sync, root/(sync+'.plist'))]
            service.new_jobs=[(dispatch, root/(dispatch+'.plist'))]
            with self.assertRaisesRegex(RuntimeError, dispatch):
                service.start()
            service.start()
            service.verify_started()
            self.assertEqual(attempts, [sync, dispatch, dispatch])
            self.assertEqual(service.stopped, [])

    def test_forward_recovery_starts_only_missing_reviewed_services(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); existing='com.gestionvelora.mailops.sync'; missing='com.gestionvelora.mailops.dispatch'
            for label in (existing,missing): (root/(label+'.plist')).write_text('test')
            loaded={existing}; bootstrapped=[]
            def run(args, **kwargs):
                if args[1]=='print' and args[-1].startswith('gui/') and '/' in args[-1][4:]:
                    label=args[-1].split('/')[-1]
                    return SimpleNamespace(returncode=0 if label in loaded else 1,stdout='')
                if args[1]=='bootstrap':
                    label=Path(args[-1]).stem; bootstrapped.append(label); loaded.add(label)
                return SimpleNamespace(returncode=0,stdout='')
            service=MacServices([],root,run)
            service.ensure_started([existing,missing])
            self.assertEqual(bootstrapped,[missing])
            self.assertEqual(service.started,[existing,missing])

    def test_holder_probe_fails_closed_and_reports_other_process(self):
        with tempfile.TemporaryDirectory() as directory:
            db=Path(directory)/'db'; db.touch()
            def no_visibility(args, **kwargs): return SimpleNamespace(returncode=1,stdout='')
            with self.assertRaisesRegex(RuntimeError,'visibility'):
                MacServices([],run=no_visibility).require_no_open_database(db)
            def occupied(args, **kwargs): return SimpleNamespace(returncode=0,stdout=str(os.getpid())+'\n99999\n')
            with self.assertRaisesRegex(RuntimeError,'still open'):
                MacServices([],run=occupied).require_no_open_database(db)
            def clear(args, **kwargs): return SimpleNamespace(returncode=0,stdout=str(os.getpid())+'\n')
            MacServices([],run=clear).require_no_open_database(db)

if __name__ == '__main__': unittest.main()
