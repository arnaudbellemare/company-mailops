"""Durable local handoffs; listing is the wake-up queue for an agent."""
import argparse
import hashlib
import json
import uuid
from pathlib import Path
from .database import StateStore, now_iso


def create(state, case_key, sender, recipient, action, message_ids, artifacts, due_at=''):
    if not all((case_key.strip(), sender.strip(), recipient.strip(), action.strip())):
        raise ValueError('case, sender, recipient and action are required')
    if not message_ids:
        raise ValueError('at least one source message is required')
    items = []
    for item in artifacts:
        path = Path(item).expanduser().resolve(strict=True)
        if not path.is_file():
            raise ValueError('artifact must be a file')
        items.append({'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
    handoff_id = uuid.uuid4().hex
    with state.connect(immediate=True) as connection:
        if not connection.execute('SELECT 1 FROM cases WHERE case_key=?', (case_key,)).fetchone():
            raise ValueError('unknown case')
        for message_id in message_ids:
            if not connection.execute('SELECT 1 FROM case_messages WHERE case_key=? AND message_id=?', (case_key, message_id)).fetchone():
                raise ValueError('source message is not linked to this case')
        connection.execute('INSERT INTO agent_handoffs(handoff_id,case_key,sender,recipient,action,evidence_json,artifacts_json,due_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                           (handoff_id, case_key, sender, recipient, action, json.dumps(message_ids), json.dumps(items), due_at, now_iso()))
    return handoff_id


def acknowledge(state, handoff_id, recipient):
    with state.connect(immediate=True) as connection:
        row = connection.execute("SELECT artifacts_json FROM agent_handoffs WHERE handoff_id=? AND recipient=? AND status='pending'", (handoff_id, recipient)).fetchone()
        if not row:
            raise ValueError('no pending handoff for this recipient')
        for artifact in json.loads(row['artifacts_json']):
            try:
                digest = hashlib.sha256(Path(artifact['path']).read_bytes()).hexdigest()
            except OSError as exc:
                raise ValueError('handoff artifact is unavailable') from exc
            if digest != artifact['sha256']:
                raise ValueError('handoff artifact changed since creation')
        count = connection.execute("UPDATE agent_handoffs SET status='acknowledged',acknowledged_at=? WHERE handoff_id=? AND recipient=? AND status='pending'", (now_iso(), handoff_id, recipient)).rowcount
    if not count:
        raise ValueError('no pending handoff for this recipient')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    sub = parser.add_subparsers(dest='command', required=True)
    c = sub.add_parser('create')
    for option in ('case', 'sender', 'recipient', 'action'):
        c.add_argument('--' + option, required=True)
    c.add_argument('--message', action='append', required=True)
    c.add_argument('--artifact', action='append', default=[])
    c.add_argument('--due-at', default='')
    l = sub.add_parser('pending'); l.add_argument('--recipient', required=True)
    a = sub.add_parser('ack'); a.add_argument('--id', required=True); a.add_argument('--recipient', required=True)
    args = parser.parse_args(); state = StateStore(args.db)
    if args.command == 'create':
        print(json.dumps({'handoff_id': create(state, args.case, args.sender, args.recipient, args.action, args.message, args.artifact, args.due_at)}))
    elif args.command == 'pending':
        print(json.dumps(state.rows("SELECT * FROM agent_handoffs WHERE recipient=? AND status='pending' ORDER BY created_at", (args.recipient,)), indent=2))
    else:
        acknowledge(state, args.id, args.recipient); print(json.dumps({'acknowledged': True}))

if __name__ == '__main__':
    main()
