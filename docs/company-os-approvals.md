# Company OS approvals

Protected MailOps operations are approved in Company OS, not in the local database.
A row in the user-owned SQLite file proves nothing about who decided it: any process
that can open the file, or import `AgentSupervisor`, can write `approved`. Company OS
refuses to let a model-driven principal (an agent or a run) decide, and accepts only
humans, so its grant is the evidence that a person approved.

## What is protected

Every executor that changes the outside world or the ledger of what happened asks Company OS
for a grant immediately before its effect, after its local expiry and argument checks:

| Action (approval key `action`) | Executor |
| --- | --- |
| `sales.record.write` | `sales_approved_execute` |
| `call.session.start` | `call_session_approved_execute` |
| `call.outcome.commit` | `call_outcome_approved_execute` |
| `connector.action` | `connector_approved_execute` |
| `crm.tool.call` | `crm-call` / `CRMConnector.call` with an approval ID |
| `crm.reconcile` | `crm-reconcile` |
| `playbook.promote` | `playbook-promotion-decide --approve` (rejecting stays local) |

The local `approval_requests` row remains, as the exact-argument record and an audit
mirror. It must still exist, be unexpired (24 hours) and match its argument hash. After
a grant is consumed it is marked `approved` and records `company_os_approval_request_id`,
`company_os_decided_by` and `company_os_consumed_at`.

## Lifecycle

1. The agent proposes (`*_propose`); a pending local row is written. Nothing runs.
2. The agent calls the executor. MailOps POSTs to Company OS
   (`/api/company/companies/{company}/external-effect-approvals`):
   - `428 approval_required`: nothing runs. The error names the Company OS request; a
     person approves it in the Console approvals inbox.
   - `403 approval_rejected`: refused; the local row is marked `rejected`.
   - `200 allowed`: a human-approved one-shot grant was consumed; the effect runs once.
   - anything else (network error, timeout after 15 s, other status, malformed answer):
     fail closed, nothing runs.
3. After the person approves, the agent calls the same executor again.

Replays of an already executed operation return the stored result and do not consume a
second grant. A grant that was consumed but whose effect then failed is spent; a retry asks
Company OS again.

`approval_key` is deterministic for one exact operation:
`approval:v1:` + sha256 of the canonical JSON of
`{schema: "hsm.company_os.mailops_effect.v1", company_id, mailops_company, action, argument_hash}`.

## Setup

```bash
python -m velora_mailops company-os-connect --url https://company-os.example --company-id <company-uuid>
```

The service principal token is read from a hidden prompt, or from stdin when piped
(`printf '%s' "$TOKEN" | python -m velora_mailops company-os-connect ...`), never from
an argument. The token, URL and company id are stored in the secret store (macOS keychain,
Windows DPAPI, `secret-tool`, or a `0600` fallback file) under `company_os_principal_token`,
`company_os_url` and `company_os_company_id`.

Environment fallback, used only for a field the secret store does not hold:
`COMPANY_OS_URL`, `COMPANY_OS_COMPANY_ID`, `COMPANY_OS_PRINCIPAL_TOKEN`. Plain `http` is
accepted only for loopback addresses.

Until Company OS is configured every protected operation is disabled: the executor
refuses and names the missing variables and this command.

## Deciding

`python -m velora_mailops approval-decide` no longer records anything. It prints where to
decide and exits 3. Approve or reject in the Company OS Console approvals inbox.

## Limits

- This moves the authority to Company OS; it does not authenticate a person inside MailOps.
  The guarantee depends on Company OS refusing agent principals and on the MailOps service
  principal token being held by the MailOps process rather than handed to agents.
- A process that can read the keychain item, or run MailOps with its own configuration,
  can still point MailOps at a server it controls. The secret store takes precedence over
  the environment so that merely exporting `COMPANY_OS_URL` does not redirect the gate.
