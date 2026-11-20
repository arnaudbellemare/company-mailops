# Agent and playbook supervision

Keep this machinery out of the daily Kanban unless the user explicitly asks for supervision details.

Use `supervision-report` to inspect responsibilities, routines, budget consumption, pending approvals, performance, playbooks, promotions, and audit history. Use `agent-playbooks` for the smaller reusable-playbook view.

Use `agent-budget-set` only on an explicit operator request; daily usage resets automatically. Use `routine-set` to auditably change responsibility, cadence, or enabled state. A disabled routine is skipped during ordinary scheduled runs.

Playbooks begin in `shadow`. Promotion requires a passing evaluation of at least ten examples, no false positives or missed actions, score at least 0.90, and average edit ratio no more than 0.20. Even after promotion, protected actions remain approval-only. A human must approve the promotion itself.

Use `evidence-bundle --query ... --case ...` before a material recommendation. It returns bounded MailOps evidence and, only when the company explicitly enables a scoped Loci collection and provides a loopback token, a Loci answer. Treat Loci answers without source-level citations as leads that require verification.

Use `voice-propose` to preview a Voice Commander review card. Ordinary MailOps intents become a reviewed `clacky.start_task` proposal. Commander-1 cleans dictation but does not decide or execute. `send_reply` maps to Voice Commander's critical `email.send` action and requires two confirmations bound to exact recipient, subject, and body. MailOps never calls Voice Commander's approve or execute routes.

Client callback and appointment intents map to Voice Commander's native `reminder.create` and `calendar.create_event` review cards. Commander-1 is not a text-to-speech model. `client-brief --speak` uses a separate local macOS speech step and does not expose credentials or execute CRM actions.

Use `research-freeze`, `research-baseline`, and `research-run` for private MailOps autoresearch. Keep the dataset local and outside the source tree. Treat `keep_for_operator_review` as an experiment result only: do not change production rules, playbooks, task behavior, or Outlook without a separate exact operator approval. Production predictions may measure drift but cannot serve as promotion truth.

Use `retrieval-search` for the hybrid BM25, local-embedding, and relationship/case-graph retriever. Keep previous replies, company facts, similar cases, and current state in separate evidence lanes. A `style_precedent` cannot support a business fact. Use `retrieval-feedback` only for deliberate selections, rejections, none-useful decisions, and measured draft edits; never infer approval from a click or from message proximity.
