# Conversational sales MCP contract

## Purpose

`velora_mailops.sales_mcp` is the shared local MCP surface for Codex, Claude, mobile,
and Voice Commander clients. It exposes tenant-scoped canonical sales and CallOps evidence and separates a
protected change into three explicit operations:

1. propose exact arguments;
2. approve or reject those unchanged arguments;
3. execute the approved operation exactly once.

Connecting this MCP server gives an agent tools; it does not grant Outlook, CRM,
calendar, telephone, price, contract, or payment authority.

CallOps is documented in [callops-voice-provider.md](callops-voice-provider.md). Its protected tools
cover exact call proposals, approved media preparation, live diarized transcript ingestion, consent,
local recording evidence, identity resolution, and revision-bound CRM/Beads outcomes.

## Start the server

```bash
scripts/sales-mcp-server.sh \
  --db "/absolute/path/to/mailops.db" \
  --company "company-id" \
  --crm-manifest "/absolute/path/to/crm-integrations.json"
```

MCP client configuration uses the same command and arguments for Codex and Claude:

```json
{
  "mcpServers": {
    "company-mailops-sales": {
      "command": "/absolute/path/to/scripts/sales-mcp-server.sh",
      "args": [
        "--db", "/absolute/path/to/mailops.db",
        "--company", "company-id",
        "--crm-manifest", "/absolute/path/to/crm-integrations.json"
      ]
    }
  }
}
```

Company and database selection is fixed at process startup. Individual tools do not
accept a company override, preventing a conversational request from crossing tenant
scope.

## Resources

| URI | Contents |
|---|---|
| `mailops://sales/schema` | Applied schema versions, canonical entities, and protected write action |
| `mailops://sales/deals` | First cursor-paginated page of active tenant deals |
| `mailops://approvals/pending` | Exact pending protected actions and evidence |
| `mailops://crm/integrations` | Safe adapter metadata and configured secret names, never secret references or values |
| `mailops://sales/{entity_type}/{entity_id}` | One record, provider identities, and provenance evidence |
| `mailops://calls/configuration` | Voice profiles, accents, playbooks and consent/retention policy |
| `mailops://calls/recent` | Recent tenant-scoped call sessions with provider addresses withheld |
| `mailops://calls/{call_id}` | One call, transcript, participants, recording metadata and outcomes |

## Tools

### Read

- `sales_context_get`
- `sales_deals_list`
- `sales_crm_capabilities_get`
- `sales_crm_operation_plan`
- `call_capabilities_get`
- `call_configuration_get`
- `call_sessions_list`
- `call_context_get`

Read tools return tenant identity, stable record IDs, provider references, provenance,
and explicit support or fallback information. `sales_deals_list` accepts a maximum
page size of 100 and returns an opaque stable cursor.

### Protected write lifecycle

- `sales_write_propose`
- `sales_approved_execute`

Between them, a person decides in the Company OS Console approvals inbox (see
[Company OS approvals](company-os-approvals.md)). `sales_approved_execute` answers
`approval_required` (JSON-RPC code -32011, naming the Company OS request) until that
decision exists, then consumes the one-shot human grant and runs exactly once.
No MCP tool can approve, `python -m velora_mailops approval-decide` no longer decides
anything, and proposals expire after 24 hours.

Calls use the same human decision plus matching executors:

- `call_session_propose` → person approves in Company OS → `call_session_approved_execute`
- `call_outcome_propose` → person approves in Company OS → `call_outcome_approved_execute`

Approved live sessions accept `call_transcript_append`, `call_consent_record`,
`call_recording_ingest`, `call_identity_resolve`, and revision-checked completion events. These tools
cannot start an unapproved call or recording.

The first contract version supports local canonical `person.create`, `deal.create`,
and `activity.create`. A proposal requires a caller-stable `operation_id`, exact input,
evidence list, and reason. Missing record IDs are materialized deterministically from
the operation ID before approval, so retries address the same object.

The proposal creates `sales.record.write` approval state but no sales record. Approval
must echo the exact proposal arguments; changed fields fail. Execution requires the
approved request and records the operation ID, approval ID, argument hash, result, and
timestamp in migration 2 table `mcp_operation_executions`. Repeating execution returns
the first result with `replayed=true`. Reusing an operation ID with different arguments
returns an idempotency conflict.

Tool annotations declare read-only, idempotent, destructive, and open-world hints.
These are planning metadata; server-side approval and tenant checks remain mandatory.

## Error contract

| Code | Meaning |
|---:|---|
| `-32700` | Invalid JSON |
| `-32600` | Invalid JSON-RPC request |
| `-32601` | Unknown method or tool |
| `-32602` | Invalid, missing, changed, or unknown arguments |
| `-32603` | Internal error with only the exception type exposed |
| `-32004` | Resource or approval not found |
| `-32009` | Operation ID or replay conflict |
| `-32010` | Execution attempted without an approved protected action |

Secret values, raw Keychain references, stack traces, and cross-company records are
never included in tool errors or resources.

## Capability-aware fallbacks

Before proposing an external CRM change, call `sales_crm_operation_plan`. It returns
the provider tool, risk, approval requirement, idempotency, and support status. When
an operation is unsupported, it returns reviewable alternatives:

- store only the local canonical record;
- prepare a manual provider update;
- use another configured adapter.

This contract prevents an agent from discovering after approval that the provider
cannot perform the requested action.

## Verification

```bash
PYTHONPATH=. python3 -m unittest tests.test_sales_mcp -v
PYTHONPATH=. python3 -m unittest discover -s tests -v
```

The contract suite covers JSON-RPC initialization, stdio discovery, tool schemas,
annotations, resources, tenant-scoped pagination, evidence, safe integration metadata,
unsupported-provider fallbacks, changed approvals, unauthorized execution, operation
ID conflicts, and exactly-once replay.
