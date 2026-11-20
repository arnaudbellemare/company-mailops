# Operations routines

## Intake and triage

Return `case_action` (`accept`, `merge`, `duplicate`, `snooze`, `decline`, `review`), case key, owner/squad suggestion, Beads proposal, deadline, waiting state, confidence, evidence, and missing facts.

## Waiting follow-up

After the configured interval, confirm that no relevant reply or resolution exists. Prepare a follow-up draft and review card. Do not send it.

## Executive brief

Summarize action today, overdue, waiting, unanswered important messages, unpaid/overdue invoices, drafts awaiting approval, stalled tasks, and low-confidence/high-risk cases. Link every count to cases.

## Voice intents

Support deterministic reviewed intents such as “review today,” “assign case,” “snooze until Friday,” “prepare a reply,” and “approve routing.” Voice input creates a proposal; “send” remains separately double-confirmed.

