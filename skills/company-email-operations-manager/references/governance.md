# Governance contract

All reads and writes are scoped by `company_id`, role, case, and time. Retrieve the smallest evidence bundle that supports the decision. Each recommendation returns: proposed action, exact arguments, confidence, evidence IDs, missing facts, risk flags, and approval requirement.

Approval is revision-bound. Hash canonical exact arguments; any changed recipient, amount, date, attachment, case, or text invalidates the approval and requires a new revision. Record requester, decider, timestamps, evidence, result, and failures. A proposal is not proof of execution.

Protected actions always require approval: email send, external commitment, sensitive assignment, move/archive/delete, payment, price acceptance, and legal or financial representation. Never use one company’s email or corrections to train or assist another company.

Learning signals are deliberate approvals and edits. Store proposed and corrected values, evidence IDs, and the operator decision. Promote repeated patterns into an interpretable rule or playbook candidate; do not silently rewrite company policy.

