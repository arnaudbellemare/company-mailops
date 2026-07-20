# Gestion Velora Enterprise Context

## Identity and operating role

- Mailbox: `info@gestionvelora.com`
- Company: Gestion Velora / Velora immobilier inc.
- Operator observed in sent mail: Arnaud Bellemare, President
- Primary operating context observed: condominium and property management in Montreal,
  especially SDC Enticy at 1160 rue Mackay.
- Core stakeholders: co-owners, tenants, condominium boards, notaries and brokers,
  contractors, insurers, accountants, security staff, and software/payment vendors.

## Services visible in the mailbox

- Condominium administration and accounting
- Condo-fee collection, deposits, budgets, and reserve-fund support
- Tenant onboarding/offboarding and lease-document collection
- Intercom, fob, garage-controller, and Expedibox access administration
- Maintenance intake, contractor coordination, quotations, scheduling, and board approval
- Notary/sale document packages and ownership changes
- Insurance certificates, claims, liability notices, and reimbursements
- Board communications, approvals, meeting preparation, and follow-up

## Observed communication style

Analysis of 1,676 sent messages shows a concise, operational, bilingual style.

- Open with `Bonjour` or `Hi`.
- Acknowledge receipt quickly: `Bien reçu`, `Well received`, or a direct confirmation.
- State the decision, missing input, fee, responsibility boundary, or next action.
- Ask one concrete question at a time when clarification is required.
- Close with `Merci` or `Thanks`.
- Use the existing signature rather than reproducing contact details in generated text.
- Match the correspondent's language; preserve French for French threads and English for
  English threads.

## Recurring sent-mail themes

| Theme | Sent messages observed | Typical job |
|---|---:|---|
| Invoice / payment | 436 | Issue, confirm, collect, reconcile, or follow up on payment |
| Package / locker | 143 | Expedibox registration, pickup, code, or resident assignment |
| Ownership / notary | 134 | Sale package, attestation, statements, ownership changes |
| Maintenance | 131 | Responsibility triage, quote, schedule, vendor follow-up |
| Tenant / leasing | 121 | Onboarding, offboarding, lease, insurance, rules |
| Access / keys | 76 | Fob, remote, intercom, delivery after payment |
| Board / meeting | 53 | Approval, budget impact, options, recommendation |
| Move / elevator | 30 | Date, elevator reservation, documents, building rules |
| Vendor / quote | 30 | Scope, price, schedule, budget, board decision |
| Insurance / claim | 13 | Certificate, claim evidence, liability, reimbursement |

## Decision and approval boundaries

The automation may perform low-risk clerical work: classify, summarize, detect a request,
create/update a Beads task, calculate a follow-up date, and create a draft.

Human approval is required before:

- sending or forwarding a message;
- promising a date, price, refund, waiver, access right, or contractor authorization;
- deciding whether an expense is a syndicate or private-unit responsibility when evidence
  is ambiguous;
- accepting or marking a payment as settled without a trusted payment confirmation;
- issuing legal, insurance, liability, or notary statements;
- archiving an active thread or permanently deleting any mail.

## Source hierarchy for context-aware drafts

1. Current message and its full thread
2. Building/unit-specific records and active Beads issue
3. Approved workflow/template in `templates/reply-playbook.md`
4. Prior sent replies to the same correspondent or same request type
5. General enterprise context in this document

If sources conflict, the draft must state the uncertainty and request review rather than
inventing facts.
