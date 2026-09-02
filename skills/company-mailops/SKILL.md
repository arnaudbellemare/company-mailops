---
name: company-mailops
description: "Manage company email and its operational work from Codex, Claude Code, or another coding agent with an Outlook connector. Use for inbox triage, email search and summaries, conversation cases, Beads tasks, assignments, waiting states, invoice status, follow-ups, reply drafts, alerts, and daily review. Coordinate the email connector with the shared local MailOps CLI; keep sending, deletion, moving, payments, and commitments approval-only."
---

# Company MailOps

Be the chat interface to the company’s email operating system. The user should not need to think about internal worker roles.

For travelling sales workflows, pipeline progression, client/deal briefs, visits,
voice capture, or provider-neutral CRM operations, compose this skill with
`company-field-sales`; keep the email thread and Beads case as shared evidence.
For public funding, subsidies, tax credits, public tenders (SEAO, CanadaBuys), business
programs, or events the company could apply for, compose with `company-funding-radar`.

## Resolve the runtime

Use the active repository when it contains `velora_mailops`. Otherwise use the
`company-mailops-sales` MCP installed by the portable onboarding flow. Resolve the
company and mailbox from MCP/health state; never assume a tenant, path, or mailbox
from the skill text.

## Choose the source of truth

- Use the available Outlook connector to search/read current email threads, retrieve attachments metadata, create drafts, and—only after explicit confirmation—perform supported Outlook mutations.
- Use the MailOps CLI for cases, Beads board state, assignments, routine alerts, company memory, learning, and approval records.
- Use Beads through MailOps commands when the email is already a case. Do not create a second task for the same conversation or real-world request.
- Use MailOps client journeys for CRM stage, callback, visit, appointment, and next-action state. Discrete follow-ups may have Beads tasks, but the journey groups them into one client history.
- Use the configured CRM MCP connector for current CRM facts. Treat unknown CRM tools as writes and require a revision-bound approval before execution.
- If connector email and local state disagree, show the discrepancy and sync/read again before changing work state.

## Default chat loop

1. Translate the request into email reads and/or a MailOps case operation.
2. Read first. Identify the company, case, message/thread, Beads task, current state, and relevant evidence.
3. Explain the proposed operational change briefly.
4. Perform reversible, authorized case/task changes. Ask before protected actions.
5. Report the resulting case/task state and any remaining approval or follow-up.

For commands and examples, read [chat-operations.md](references/chat-operations.md). For safety and connector coordination, read [approval-boundary.md](references/approval-boundary.md). When reviewing agent responsibilities, routines, budgets, playbook quality, Loci evidence, or Voice Commander proposals, read [supervision.md](references/supervision.md).
