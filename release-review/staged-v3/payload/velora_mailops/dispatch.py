"""Deliver local desktop alerts and wake allowlisted launchd agents.

A scheduled process must invoke this module; no network or Outlook writes occur.
"""
import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from .database import StateStore, now_iso

LABEL = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')


def dispatch(state, agent_labels, run=subprocess.run):
    if not isinstance(agent_labels, dict) or any(not isinstance(k, str) or not isinstance(v, str) or not LABEL.fullmatch(v) for k, v in agent_labels.items()):
        raise ValueError('agent labels must be an explicit mapping to valid launchd labels')
    alerts = state.rows("SELECT message_id FROM urgent_alerts WHERE status='open' ORDER BY created_at")
    handoffs = state.rows("SELECT handoff_id,recipient FROM agent_handoffs WHERE status='pending' ORDER BY created_at")
    events = [('alert:' + a['message_id'], 'desktop', '') for a in alerts]
    events += [('handoff:' + h['handoff_id'], 'agent', agent_labels.get(h['recipient'], '')) for h in handoffs]
    result = {'delivered': 0, 'failed': 0, 'unconfigured': 0}
    for key, channel, label in events:
        # A launched receiver can fail before acknowledging the handoff. Keep
        # retrying pending handoffs; notification receipts alone suppress repeats.
        if channel == 'desktop' and state.rows('SELECT 1 FROM dispatch_receipts WHERE event_key=?', (key,)):
            continue
        if channel == 'agent' and not label:
            result['unconfigured'] += 1
            continue
        if channel == 'desktop':
            # Static text: message and sender content never become script input.
            command = ['/usr/bin/osascript', '-e', 'display notification "An urgent MailOps case needs review." with title "Gestion Velora"']
        else:
            command = ['/bin/launchctl', 'kickstart', 'gui/{}/{}'.format(os.getuid(), label)]
        try:
            run(command, check=True, capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            result['failed'] += 1
            continue
        with state.connect(immediate=True) as connection:
            connection.execute('INSERT OR IGNORE INTO dispatch_receipts(event_key,channel,dispatched_at) VALUES(?,?,?)', (key, channel, now_iso()))
        result['delivered'] += 1
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    parser.add_argument('--agent-labels', type=Path, required=True, help='JSON object mapping recipient names to launchd labels')
    args = parser.parse_args()
    result = dispatch(StateStore(args.db), json.loads(args.agent_labels.read_text()))
    print(json.dumps(result))
    return 1 if result['failed'] or result['unconfigured'] else 0

if __name__ == '__main__':
    raise SystemExit(main())
