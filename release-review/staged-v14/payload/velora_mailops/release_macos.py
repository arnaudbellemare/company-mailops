"""macOS launchd adapter for a separately approved MailOps release."""
import os
import plistlib
import shutil
import tempfile
import time
import urllib.request
import subprocess
from pathlib import Path

class MacServices:
    def __init__(self, labels, plist_dir=None, run=subprocess.run, health=None):
        self.labels = tuple(labels)
        self.plist_dir = Path(plist_dir or Path.home() / 'Library/LaunchAgents')
        self.run = run
        self.uid = os.getuid()
        self.health = health or self._dashboard_health
        self.stopped = []
        self.started = []
        self.new_jobs = []
        self.plist_backups = []

    def _run(self, args):
        return self.run(args, capture_output=True, text=True, timeout=15)

    def _service(self, label):
        if not label.startswith('com.gestionvelora.mailops.') or '/' in label:
            raise ValueError('not a MailOps launchd label')
        return 'gui/{}/{}'.format(self.uid, label)

    def stop(self):
        domain = 'gui/{}'.format(self.uid)
        if self._run(['/bin/launchctl', 'print', domain]).returncode:
            raise RuntimeError('cannot inspect the user launchd domain')
        try:
            for label in self.labels:
                service = self._service(label)
                if self._run(['/bin/launchctl', 'print', service]).returncode:
                    continue
                plist = self.plist_dir / (label + '.plist')
                if not plist.is_file():
                    raise RuntimeError('loaded service has no restorable plist: ' + label)
                if self._run(['/bin/launchctl', 'bootout', service]).returncode:
                    raise RuntimeError('failed to stop service: ' + label)
                self.stopped.append((label, plist))
        except Exception:
            self.start()
            raise

    def install_new_jobs(self, staged_root, runtime, backup):
        suffixes = ('dispatch', 'receiver-operations', 'receiver-finance', 'receiver-maintenance')
        rendered = []
        for suffix in suffixes:
            label = 'com.gestionvelora.mailops.' + suffix
            source = staged_root / 'config/launchd' / (label + '.plist')
            data = plistlib.loads(source.read_bytes())
            if data.get('Label') != label:
                raise ValueError('launchd template label mismatch')
            def replace(value):
                if isinstance(value, str): return value.replace('__MAILOPS_RUNTIME__', str(runtime))
                if isinstance(value, list): return [replace(x) for x in value]
                if isinstance(value, dict): return {k: replace(v) for k,v in value.items()}
                return value
            rendered.append((label, plistlib.dumps(replace(data))))
        self.plist_dir.mkdir(parents=True, exist_ok=True)
        save_dir = backup / 'launchd'; save_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for label, content in rendered:
            dst = self.plist_dir / (label + '.plist'); old = save_dir / dst.name
            existed = dst.exists()
            if existed: shutil.copy2(dst, old)
            self.plist_backups.append((dst, old, existed))
            fd, name = tempfile.mkstemp(prefix='.mailops-', dir=self.plist_dir)
            try:
                with os.fdopen(fd, 'wb') as handle: handle.write(content)
                os.replace(name, dst)
            finally:
                if os.path.exists(name): os.unlink(name)
            self.new_jobs.append((label, dst))

    def rollback_new_jobs(self):
        for dst, old, existed in reversed(self.plist_backups):
            if existed: shutil.copy2(old, dst)
            else: dst.unlink(missing_ok=True)
        self.plist_backups.clear()
        self.new_jobs.clear()

    def require_no_open_database(self, database):
        # Probe lsof against our own open handle, so an empty result caused by
        # limited process visibility is not mistaken for proof of quiescence.
        with database.open('rb'):
            result = self._run(['/usr/sbin/lsof', '-t', str(database)])
        if result.returncode not in (0, 1):
            raise RuntimeError('cannot inspect database holders')
        try:
            pids = {int(x) for x in result.stdout.split()}
        except ValueError as exc:
            raise RuntimeError('unexpected lsof output') from exc
        if os.getpid() not in pids:
            raise RuntimeError('cannot verify database-holder visibility')
        others = pids - {os.getpid()}
        if others:
            raise RuntimeError('database is still open by process(es): ' + ','.join(map(str, sorted(others))))

    def start(self):
        failed = []
        for label, plist in list(self.stopped):
            if self._run(['/bin/launchctl', 'bootstrap', 'gui/{}'.format(self.uid), str(plist)]).returncode:
                failed.append(label)
            else:
                self.stopped.remove((label, plist))
                self.started.append(label)
        stopped_labels = {label for label, _ in self.stopped} | set(self.started)
        for label, plist in self.new_jobs:
            if label in stopped_labels: continue
            if self._run(['/bin/launchctl', 'bootstrap', 'gui/{}'.format(self.uid), str(plist)]).returncode:
                failed.append(label)
            else:
                self.started.append(label)
        if failed:
            raise RuntimeError('failed to restart services: ' + ','.join(failed))

    def recovery_plan(self):
        """Record the previously loaded jobs and new jobs before activation."""
        return sorted({label for label, _ in self.stopped} | {label for label, _ in self.new_jobs})

    def ensure_started(self, labels):
        """Start only missing reviewed jobs; do not touch the database."""
        if self._run(['/bin/launchctl', 'print', 'gui/{}'.format(self.uid)]).returncode:
            raise RuntimeError('cannot inspect the user launchd domain')
        self.started = []
        for label in labels:
            service = self._service(label)
            plist = self.plist_dir / (label + '.plist')
            if not plist.is_file():
                raise RuntimeError('service plist is missing: ' + label)
            if self._run(['/bin/launchctl', 'print', service]).returncode:
                if self._run(['/bin/launchctl', 'bootstrap', 'gui/{}'.format(self.uid), str(plist)]).returncode:
                    raise RuntimeError('failed to start service: ' + label)
            self.started.append(label)
        self.verify_started()

    @staticmethod
    def _dashboard_health():
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open('http://127.0.0.1:8765/api/health', timeout=15) as response:
            return response.status == 200

    def verify_started(self):
        for label in self.started:
            if self._run(['/bin/launchctl', 'print', self._service(label)]).returncode:
                raise RuntimeError('service is not loaded after restart: ' + label)
        if 'com.gestionvelora.mailops.kanban' in self.started:
            for attempt in range(5):
                try:
                    if self.health(): return
                except (OSError, urllib.error.URLError):
                    pass
                if attempt < 4: time.sleep(1)
            raise RuntimeError('dashboard health check failed after restart')
