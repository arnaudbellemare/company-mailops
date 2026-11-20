"""Inspect unverified Codex handoff drafts stored on this machine."""
import argparse
import json
import re
from pathlib import Path

ID = re.compile(r'^[0-9a-f]{32}$')

def read_review(directory, handoff_id):
    if not ID.fullmatch(handoff_id):
        raise ValueError('invalid handoff ID')
    path = Path(directory) / (handoff_id + '.json')
    value = json.loads(path.read_text(encoding='utf-8'))
    if value.get('handoff_id') != handoff_id:
        raise ValueError('review ID does not match its file')
    return value

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dir', required=True, type=Path)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('list')
    show = sub.add_parser('show'); show.add_argument('--id', required=True)
    args = parser.parse_args()
    if args.command == 'show': result = read_review(args.dir, args.id)
    else:
        result=[]
        for path in sorted(args.dir.glob('*.json')):
            if ID.fullmatch(path.stem):
                value=read_review(args.dir,path.stem)
                result.append({k:value.get(k) for k in ('handoff_id','case_key','source_message_ids','model','review_status','created_at')})
    print(json.dumps(result, indent=2, ensure_ascii=False))

if __name__ == '__main__': main()
