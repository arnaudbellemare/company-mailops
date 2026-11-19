# Company MailOps / Velora MailOps

Company MailOps is an approval-first operating system for company email. Gestion Velora is an initial tenant, not the product boundary. Start with `README.md` and `docs/operator-runbook.md`; consult the relevant skill and source evidence for operational work.

The Python package is `velora_mailops/`, tests are in `tests/`, operational and architecture documentation is in `docs/`, and reusable agent contracts are in `skills/`. The README documents `PYTHONPATH=. python3 -m unittest discover -s tests -v` for verification.

Preserve tenant separation, email and client confidentiality, exact approval gates, and existing signatures. Distinguish drafts and proposals from executed actions. Do not send mail, pay, delete, or perform other protected operations without the required user authorization and applicable approval process.
