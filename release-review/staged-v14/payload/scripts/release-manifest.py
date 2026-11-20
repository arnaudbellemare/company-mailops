#!/usr/bin/env python3
"""Produce or verify a deterministic manifest for an isolated release candidate."""
import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INCLUDE = ('velora_mailops', 'config', 'scripts')

def manifest(root):
    files = {}
    for directory in INCLUDE:
        for path in sorted((root / directory).rglob('*')):
            if path.is_symlink():
                raise ValueError('Symlinks are not accepted: {}'.format(path))
            if not path.is_file() or '__pycache__' in path.parts or path.suffix in ('.pyc', '.bak') or '.bak-' in path.name or path.name == 'DEPLOYED':
                continue
            files[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {'format': 1, 'files': files}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('create', 'verify'))
    parser.add_argument('file', type=Path)
    args = parser.parse_args()
    current = manifest(ROOT)
    if args.action == 'create':
        args.file.write_text(json.dumps(current, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        print('Manifest created for {} files'.format(len(current['files'])))
        return 0
    expected = json.loads(args.file.read_text(encoding='utf-8'))
    changed = sorted(k for k in set(current['files']) | set(expected.get('files', {})) if current['files'].get(k) != expected.get('files', {}).get(k))
    if expected.get('format') != 1 or changed:
        print(json.dumps({'ok': False, 'changed': changed}, indent=2))
        return 1
    print(json.dumps({'ok': True, 'files': len(current['files'])}))
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
