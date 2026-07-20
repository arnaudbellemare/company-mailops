# CRM capability manifest and adapter contract

## Why it exists

MailOps must know what a connected CRM can do before Codex, Claude, mobile, or a
voice agent proposes a workflow. Tool names alone are not a safe contract: custom
tools may have misleading names, providers expose different resources, and a CRM
connection does not authorize a write.

Each optional `capabilities` object in `config/crm-integrations.json` declares the
provider-neutral resources and operations supported by that adapter. Integrations
without a capability object remain compatible, but undeclared tools use conservative
name-based classification and every unknown non-read tool is a protected high-risk
write.

## Contract sections

| Section | Meaning |
|---|---|
| `schema_version` | Capability contract version; currently `1` |
| `provider` | Stable adapter family identifier |
| `authentication` | Authentication type and required secret environment names |
| `resources` | Canonical people, organizations, leads, deals, pipelines, stages, products, activities, communications, documents, projects, users, and webhooks |
| `operations` | Canonical action, MCP tool, risk, approval requirement, and idempotency |
| `field_mappings` | Canonical field name to provider field path |
| `pagination` | None, offset, page, cursor, or link pagination contract |
| `deltas` | Whether incremental synchronization is supported and its cursor field |
| `webhooks` | Whether webhooks are supported and which events are declared |
| `limits` | Non-negative page-size, rate, or other adapter limits |
| `unsupported_operations` | Explicit canonical operations that planners must not propose |

All declared writes must set `approval_required` to true. A declared read may use a
provider tool whose name does not look read-only; the explicit risk contract wins.
An undeclared tool never inherits write permission from another operation.

## Planning and discovery

`CRMAdapterSDK.plan_operation()` returns a structured supported/unsupported answer
before execution. Explicitly unsupported operations and operations that are simply
not declared have different reasons. This lets the conversational planner offer a
provider-specific fallback instead of failing after approval.

`CRMAdapterSDK.describe(..., live=True)` starts the configured stdio MCP server,
compares `tools/list` with the declared contract, and reports:

- operations available on the live server;
- declared tools missing from the live server;
- undeclared server tools and their conservative risk policy;
- authentication, pagination, delta, webhook, limit, field, and unsupported-operation
  capabilities.

The equivalent operator command is:

```bash
scripts/crm/integrations.sh capabilities --id CRM_ID
scripts/crm/integrations.sh capabilities --id CRM_ID --live
```

Register a profile without placing credentials in the profile or manifest:

```bash
scripts/crm/integrations.sh register \
  --id crm-id \
  --name "CRM name" \
  --command /absolute/path/to/mcp-server \
  --secret-env 'CRM_TOKEN=keychain:MailOps CRM/crm-id' \
  --capabilities-file /absolute/path/to/capabilities.json
```

The profile `authentication.secret_names` must be a subset of the secret names
configured as environment or Keychain references on the integration. Raw secret
values are rejected and the saved manifest remains mode `0600`.

## Adapter SDK behavior

- `CRMCapabilityManifest` validates and indexes the provider contract.
- `CRMAdapterSDK` plans canonical operations, returns exact tool policies, and can
  compare the manifest with live MCP discovery.
- `CRMConnector` uses the declared policy for read/write and risk decisions.
- Unknown tools still default to protected writes unless they are recognizably read
  operations.
- Exact approval remains bound to integration ID, tool name, and arguments. A
  capability manifest describes support; it never grants authorization.

## Contract fixtures

`tests/fixtures/crm/` contains Pipedrive-shaped and HubSpot-shaped adapter fixtures.
They prove that two different provider mappings satisfy one canonical contract; they
are not production provider certification. Production Pipedrive authentication,
fields, pagination, delta behavior, and sandbox calls are verified in the next
certification workstream.

`tests/fixtures/mock_crm_mcp.py` implements a dependency-free stdio MCP server used
to verify live `initialize`, `tools/list`, missing-tool detection, undeclared-tool
risk, and connector shutdown behavior.

Verification:

```bash
PYTHONPATH=. python3 -m unittest tests.test_crm_capabilities -v
PYTHONPATH=. python3 -m unittest discover -s tests -v
```
