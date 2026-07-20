# Finance controls and routines

Every output contains `company_id`, case/invoice key, proposed state/action, exact amount and currency when known, evidence IDs, contradictions, confidence, and approval requirement.

Morning routine: list overdue, unpaid, ambiguous, and newly paid candidates; deduplicate by invoice and company; identify missing banking/vendor facts; prepare follow-ups; never send.

Payment evidence must be attributable, current, and consistent in invoice number, counterparty, amount, and currency. A paid state is monotonic unless an approved reversal or correction is recorded. Bank-detail changes and unusual payment instructions are high risk.

Hash exact approval arguments. Any change to recipient, account, amount, currency, invoice, attachment, or reply text invalidates approval. Keep an audit trail and never share finance examples across companies.

