# Pipedrive connector certification

## Certification level

The first Pipedrive adapter is contract- and sandbox-certified. It is not connected
to a production Pipedrive company until an operator supplies an OAuth access-token
reference and completes the tenant smoke check.

The provider remains behind the universal CRM capability contract. Pipedrive is a
certification target, not a dependency of the canonical sales model, conversational
MCP, Beads, mobile workspace, or approval service.

## Covered provider surface

- People and organizations: list, get, search, create, and update
- Leads: list, get, create, and update
- Deals: list, get, search, create, and update
- Pipelines and stages: list and get
- Activities: list, get, create, and update
- Products: list, get, search, create, and update
- Notes: list, get, create, and update
- Files: list, get, protected download, and protected upload
- Webhooks: list, protected create, and protected delete
- Cursor pagination, updated-time delta fallback, and declared provider limits

The executable adapter is `scripts/pipedrive-mcp-server.sh`. Its machine-readable
profile is `tests/fixtures/crm/pipedrive-capabilities.json`; packaging may copy that
unchanged profile into a private integration manifest. The profile contains secret
names only.

## Authentication and registration

Store the OAuth access token in Keychain or an injected environment variable. Never
put its value in the CRM manifest.

```bash
python3 -m velora_mailops.crm_mcp \
  --manifest "$HOME/Library/Application Support/GestionVeloraMailOps/config/crm-integrations.json" \
  register \
  --id pipedrive \
  --name Pipedrive \
  --command /absolute/path/to/scripts/pipedrive-mcp-server.sh \
  --secret-env 'PIPEDRIVE_ACCESS_TOKEN=keychain:GestionVeloraMailOps/pipedrive-oauth-access-token' \
  --capabilities-file /absolute/path/to/tests/fixtures/crm/pipedrive-capabilities.json \
  --disabled
```

Keep the integration disabled until token refresh and the real-tenant, read-only
smoke check succeed. Enabling the connector does not enable writes: every declared
write still requires an exact revision-bound approval.

## Write and replay boundary

The first write call creates an approval request containing the exact integration,
tool, and arguments. Changed record IDs, content, dates, prices, files, or webhook
targets do not match that approval. After approval, MailOps records the provider
result in `crm_tool_executions`. Replaying the same approval returns that receipt and
does not call Pipedrive again.

The later synchronization workstream adds client-generated operation IDs across
webhooks, deltas, retries, tombstones, and crash recovery. This connector receipt is
the provider-call boundary required before that reconciliation layer can be built.

## Verification

`tests/test_crm_capabilities.py` verifies:

- every manifest tool exists in the real adapter;
- every declared read passes the MCP sandbox smoke test;
- OAuth bearer headers, cursor queries, provider paths, and JSON bodies;
- operation IDs are retained by MailOps but not sent as Pipedrive fields;
- manifests have private permissions and contain no credential values;
- undeclared tools default to protected writes;
- exact approval matching and replay-safe execution receipts;
- non-loopback plaintext endpoints are rejected.

Production certification remains an operator gate: run read-only discovery and a
small sandbox-company write after configuring credentials, then record the provider
organization, API version, timestamp, and approval receipt in the audit log.
