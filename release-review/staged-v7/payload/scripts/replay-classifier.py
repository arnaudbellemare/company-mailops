#!/usr/bin/env python3
"""Replay labeled JSONL through exactly one local rules engine, without a database."""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from velora_mailops.models import EmailMessage
from velora_mailops.rules import RuleEngine

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rules', required=True)
    parser.add_argument('--fixture', required=True)
    args = parser.parse_args()
    engine = RuleEngine(args.rules)
    mismatches, rules = [], Counter()
    total = 0
    with open(args.fixture, encoding='utf-8') as lines:
        for line in lines:
            if not line.strip():
                continue
            item = json.loads(line)
            message = EmailMessage.from_graph(item['message'])
            result = engine.classify(message)
            actual = {'rule_id': result.rule_id, 'topic': result.topic.value, 'actionable': result.actionable}
            expected = item['expected']
            rules[result.rule_id] += 1
            total += 1
            diff = {key: {'expected': expected.get(key), 'actual': value} for key, value in actual.items() if expected.get(key) != value}
            if diff:
                mismatches.append({'message_id': message.id, 'differences': diff})
    print(json.dumps({'messages': total, 'rules': dict(rules), 'mismatches': mismatches}, indent=2, sort_keys=True))
    return 1 if mismatches else 0

if __name__ == '__main__':
    raise SystemExit(main())
