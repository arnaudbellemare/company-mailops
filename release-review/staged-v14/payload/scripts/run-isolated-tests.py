#!/usr/bin/env python3
"""Run tests with a temporary home and fail closed on the installed SQLite DB."""
import argparse
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUARD = '''import os, pathlib, sqlite3, urllib.parse
_original = sqlite3.connect
_live = pathlib.Path(os.environ["MAILOPS_TEST_FORBIDDEN_DB"]).resolve()
def _guard(database, *args, **kwargs):
    if isinstance(database, (str, bytes, os.PathLike)):
        value = os.fsdecode(database)
        if value.startswith("file:"):
            value = urllib.parse.unquote(urllib.parse.urlsplit(value).path)
        if value != ":memory:":
            try: resolved = pathlib.Path(value).expanduser().resolve()
            except (ValueError, OSError): resolved = None
            if resolved == _live:
                raise RuntimeError("Tests must not open the installed MailOps database")
    return _original(database, *args, **kwargs)
sqlite3.connect = _guard
'''

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pattern', default='test_*.py')
    parser.add_argument('--test', default='', help='Optional unittest dotted name')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='mailops-test-home-') as directory:
        root = Path(directory); guard = root / 'guard'; guard.mkdir()
        (guard / 'sitecustomize.py').write_text(GUARD)
        # Tests must not inherit an active tenant, mailbox, token location, or
        # Codex config from the host. Test cases can set their own fake values.
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(('MAILOPS_', 'MS_GRAPH_', 'LOCI_', 'PIPEDRIVE_'))
               and k not in ('HOME', 'CODEX_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME')}
        paths = [str(guard), str(ROOT)]
        pillow = importlib.util.find_spec('PIL')
        if pillow and pillow.origin:
            paths.append(str(Path(pillow.origin).resolve().parent.parent))
        env.update({'HOME': str(root), 'CODEX_HOME': str(root / 'codex'),
                    'XDG_CONFIG_HOME': str(root / 'config'), 'XDG_DATA_HOME': str(root / 'data'),
                    'PYTHONDONTWRITEBYTECODE':'1',
                    'MAILOPS_TEST_FORBIDDEN_DB': str(Path.home() / 'Library/Application Support/GestionVeloraMailOps/var/mailops.db'),
                    'PYTHONPATH': os.pathsep.join(paths)})
        probe = "import os,sqlite3; p=os.environ['MAILOPS_TEST_FORBIDDEN_DB'];\ntry: sqlite3.connect(p)\nexcept RuntimeError: pass\nelse: raise SystemExit('database guard did not activate')"
        subprocess.run([sys.executable, '-c', probe], cwd=ROOT, env=env, check=True)
        command = [sys.executable, '-m', 'unittest']
        command += [args.test] if args.test else ['discover', '-s', 'tests', '-p', args.pattern]
        return subprocess.run(command, cwd=ROOT, env=env).returncode

if __name__ == '__main__': raise SystemExit(main())
