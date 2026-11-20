"""Deliver local desktop alerts and wake allowlisted launchd agents.

A scheduled process must invoke this module; no network or Outlook writes occur.
"""
import argparse
import json
import os
import re
import subprocess
from datetime import datetime, timezone, timedelta
from pathlib import Path
from .database import StateStore

LABEL = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')


def dispatch(state, agent_labels, run=subprocess.run, now=None, reminder_minutes=15):
    if not isinstance(agent_labels, dict) or any(not isinstance(k, str) or not isinstance(v, str) or not LABEL.fullmatch(v) for k, v in agent_labels.items()):
        raise ValueError('agent labels must be an explicit mapping to valid launchd labels')
    alerts = state.rows("SELECT message_id FROM urgent_alerts WHERE status='open' ORDER BY created_at")
    handoffs = state.rows("SELECT handoff_id,recipient FROM agent_handoffs WHERE status='pending' ORDER BY created_at")
    events = [('alert:' + a['message_id'], 'desktop', '') for a in alerts]
    events += [('handoff:' + h['handoff_id'], 'agent', agent_labels.get(h['recipient'], '')) for h in handoffs]
    current = now or datetime.now(timezone.utc)
    if reminder_minutes <= 0:
        raise ValueError('reminder interval must be positive')
    result = {'submitted': 0, 'failed': 0, 'partial': 0, 'unconfigured': 0}
    sound_attempted = False
    for key, channel, label in events:
        # Submission is not proof that the owner saw an alert. Repeat open
        # alerts at a bounded cadence until the item is acknowledged.
        if channel == 'desktop':
            receipts = state.rows('SELECT dispatched_at FROM dispatch_receipts WHERE event_key=?', (key,))
            if receipts:
                try:
                    last = datetime.fromisoformat(receipts[0]['dispatched_at'].replace('Z', '+00:00'))
                    if current - last < timedelta(minutes=reminder_minutes):
                        continue
                except (ValueError, TypeError):
                    pass
        if channel == 'agent' and not label:
            result['unconfigured'] += 1
            continue
        if channel == 'desktop':
            # Static text and sound: no message content enters process arguments.
            commands = [['/usr/bin/osascript', '-e', 'display notification "An urgent MailOps case needs review." with title "Gestion Velora"']]
            # Several urgent items in one run should not sound in a burst.
            if not sound_attempted:
                commands.append(['/usr/bin/afplay', '/System/Library/Sounds/Glass.aiff'])
                sound_attempted = True
        else:
            commands = [['/bin/launchctl', 'kickstart', 'gui/{}/{}'.format(os.getuid(), label)]]
        successes = 0
        for command in commands:
            try:
                run(command, check=True, capture_output=True, timeout=15)
                successes += 1
            except (OSError, subprocess.SubprocessError):
                pass
        if not successes:
            result['failed'] += 1
            continue
        if successes != len(commands):
            result['partial'] += 1
        with state.connect(immediate=True) as connection:
            connection.execute('INSERT INTO dispatch_receipts(event_key,channel,dispatched_at) VALUES(?,?,?) ON CONFLICT(event_key) DO UPDATE SET dispatched_at=excluded.dispatched_at', (key, channel, current.isoformat()))
        result['submitted'] += 1
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    parser.add_argument('--agent-labels', type=Path, required=True, help='JSON object mapping recipient names to launchd labels')
    args = parser.parse_args()
    result = dispatch(StateStore(args.db), json.loads(args.agent_labels.read_text()))
    print(json.dumps(result))
    return 1 if result['failed'] or result['partial'] or result['unconfigured'] else 0

if __name__ == '__main__':
    raise SystemExit(main())
