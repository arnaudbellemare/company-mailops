# Sales synchronization and reconciliation

MailOps synchronizes provider business objects into tenant-scoped canonical records
without making a CRM the product core. The current engine supports people,
organizations, leads, deals, pipelines, stages, products, and activities.

## Identity and replay rules

1. A provider external reference wins when one already exists.
2. A unique normalized person email or organization domain may link a new provider
   identity to an existing canonical record.
3. Otherwise the local ID is a SHA-256-derived function of company, provider,
   entity, and external ID. The same record replays to the same ID; another company
   receives a different ID.
4. Every delta item and webhook has a durable operation ID, payload hash, original
   input, status, attempt count, and result. An operation ID cannot be rebound to a
   different payload.
5. A cursor advances only after every page item is succeeded or preserved as a
   conflict. Failed pages remain retryable from their stored input.

## Conflict rule

The external reference stores both the last provider payload hash and the canonical
record hash observed at that time. If both hashes change independently, MailOps does
not choose a winner. It stores the complete local and remote versions in
`sales_sync_conflicts`, marks the operation `conflict`, and exposes the conflict in
Codex, Claude, and the mobile workspace.

The internal engine supports `accept_remote`, `keep_local`, and an explicit merged
record. Conversational resolution is not exposed until the capability-aware exact
approval planner is enabled. Keeping local or merging produces a new outbound
operation; it does not silently overwrite the CRM.

## Tombstones and writes

Remote deletion events create one replay-safe tombstone and soft-delete the local
record when supported. A concurrent local edit becomes a conflict instead.

Outbound operations use the provider capability manifest to select the declared
tool. The first call creates an exact approval; only that approval can execute the
same provider, record, tool, and payload. Provider execution receipts prevent a retry
from writing twice.

## Operator commands

```bash
scripts/sales-sync.sh --db /path/to/mailops.db --crm-manifest /path/to/crm.json report
scripts/sales-sync.sh --db /path/to/mailops.db --crm-manifest /path/to/crm.json pull --provider pipedrive --entity person
scripts/sales-sync.sh --db /path/to/mailops.db --crm-manifest /path/to/crm.json conflicts --provider pipedrive
scripts/sales-sync.sh --db /path/to/mailops.db --crm-manifest /path/to/crm.json retry --operation OPERATION_ID --approval APPROVAL_ID
```

Do not schedule provider pulls until the integration is enabled, its credential
refresh is working, and a read-only tenant smoke test passes. Conflict resolution,
provider writes, and destructive webhook administration remain approval-bound.

## Reconciliation evidence

`sales_sync_report` and `mailops://sales/sync` report every operation status, total
attempted/accounted operations, cursors, open conflicts, and tombstones. The report
does not infer that a Beads task proves provider completion.
