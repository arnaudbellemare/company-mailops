# Approval and connector boundary

The Outlook connector and the local MailOps runtime are separate capabilities coordinated by the chat agent. Connector availability does not authorize a mutation.

Always require explicit approval for sending/forwarding, moving/archive/deletion, payments/refunds, bank-detail changes, legal or financial commitments, prices, externally promised dates, sensitive assignments, and changes affecting multiple cases.

CRM searches and reads may run without approval. CRM create/update/delete/log/schedule tools—and every unknown tool—require a revision-bound approval matching the integration ID, tool name, and exact arguments. A CRM connection does not authorize contact with a client.

Before approval show exact recipients, subject/body, attachments, amounts, dates, and affected case/task. Bind approval to those exact arguments. Any edit invalidates the prior approval.

Categorization, summaries, memory reads, task deduplication, and ordinary Beads status updates may proceed when requested and reversible. Draft creation is not sending. Sent Items provide company-specific style evidence but never override approved policy or current facts.

Every company is isolated. Never retrieve another company’s messages, examples, policies, directory, or learned style. Never use customer content for cross-company training.
