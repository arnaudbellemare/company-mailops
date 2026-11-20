"""List and acknowledge local urgent review items."""
import argparse
import json
from .database import StateStore


def acknowledge(state, message_id):
    with state.connect(immediate=True) as connection:
        changed = connection.execute("UPDATE urgent_alerts SET status='acknowledged' WHERE message_id=? AND status='open'", (message_id,)).rowcount
    if not changed:
        raise ValueError('No open alert for this message')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('open')
    ack = sub.add_parser('ack'); ack.add_argument('--message-id', required=True)
    args = parser.parse_args(); state = StateStore(args.db)
    if args.command == 'open':
        print(json.dumps(state.rows("SELECT * FROM urgent_alerts WHERE status='open' ORDER BY created_at"), indent=2))
    else:
        acknowledge(state, args.message_id); print(json.dumps({'acknowledged': True}))

if __name__ == '__main__': main()
