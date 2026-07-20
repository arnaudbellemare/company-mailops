# Canonical sales data model

## Purpose

Schema migration `1` adds provider-neutral, tenant-scoped sales records beneath
MailOps. Pipedrive, HubSpot, generic MCP CRM servers, mobile capture, phone agents,
Codex, and Claude use these stable local records instead of copying provider payloads
directly into workflows.

The canonical store is an operational cache and evidence layer. Connected CRMs can
remain authoritative for provider-owned fields. The adapter and synchronization
layers decide field authority explicitly; the data model does not imply permission
to write to an external CRM.

## Records

| Record | Table | Stable key | Purpose |
|---|---|---|---|
| Person | `sales_people` | `(company_id, person_id)` | Client or prospect identity and company-specific fields |
| Person channel | `sales_person_channels` | `(company_id, channel_id)` | Email, phone, WhatsApp, consent, and normalized lookup |
| Organization | `sales_organizations` | `(company_id, organization_id)` | Company, account, customer, contractor, or partner |
| Relationship | `sales_organization_people` | company + organization + person | Role and primary-contact relationship |
| Pipeline | `sales_pipelines` | `(company_id, pipeline_id)` | Configurable lead, deal, or project process |
| Stage | `sales_stages` | company + pipeline + stage | Ordered probability, required fields, and terminal outcome |
| Lead | `sales_leads` | `(company_id, lead_id)` | Unqualified or qualifying commercial opportunity |
| Deal | `sales_deals` | `(company_id, deal_id)` | Valued opportunity with pipeline, owner, stage, and next action |
| Product | `sales_products` | `(company_id, product_id)` | Provider-neutral catalog item and base price |
| Deal product | `sales_deal_products` | `(company_id, line_item_id)` | Versionable commercial line item |
| Activity | `sales_activities` | `(company_id, activity_id)` | Call, appointment, visit, task, or other action linked to Beads |
| Communication | `sales_communications` | `(company_id, communication_id)` | Email, phone, SMS, WhatsApp, meeting, or internal evidence |
| Document | `sales_documents` | `(company_id, document_id)` | Proposal, quote, contract, signature, or supporting file |
| Project | `sales_projects` | `(company_id, project_id)` | Won-deal delivery linked to a Beads parent |
| Provider identity | `sales_external_refs` | company + provider + type + external ID | Deterministic local-to-provider mapping and remote version |
| Provenance event | `sales_provenance` | `provenance_id` plus company | Evidence explaining where a field or decision came from |

## Invariants

- Every business record includes `company_id`; composite foreign keys reject
  cross-company relationships at the SQLite boundary.
- `StateStore.connect()` enables `PRAGMA foreign_keys=ON` on every connection.
- Local IDs are stable and provider-independent. A provider identity is mapped in
  `sales_external_refs` and cannot silently move between local records.
- Money uses integer minor units and an explicit ISO-style currency code. Quote
  calculation and tax policy are implemented in the later pricing workstream.
- Stage and deal probabilities are decimal values from zero through one. Lead scores
  are zero through one hundred.
- JSON columns hold provider-neutral custom fields, metadata, and provenance; core
  routing and reporting fields remain typed columns.
- Soft-deletable records retain `deleted_at`. Provider tombstone and conflict rules
  belong to the synchronization workstream.
- Canonical writes are local audited operations. External CRM writes still require
  the connector approval contract.

## Typed API

`velora_mailops.sales.SalesRecordService` provides tenant-scoped creation, lookup,
relationship linking, pipeline construction, lead/deal/activity/communication
capture, provider reference mapping, provenance, and deal listing. Input dataclasses
make the stable fields explicit:

- `SalesPersonInput`
- `SalesOrganizationInput`
- `SalesStageInput`
- `SalesDealInput`
- `SalesActivityInput`

The service validates the active company and scopes every lookup by that company.
It never invokes a CRM connector or treats a local write as approval for an external
action.

## Upgrade behavior

`StateStore` maintains `schema_migrations` with the version, name, SHA-256 checksum,
and application time. Startup refuses to continue if an applied migration checksum
does not match the code. Migration 1 creates new tables and indexes without rewriting
or deleting messages, cases, tasks, invoices, relationships, or existing
`client_journeys`.

Existing client journeys are intentionally preserved rather than automatically
converted into people and deals. The synchronization workstream will resolve their
provider identities and link them using authoritative CRM data; guessing that mapping
during a schema migration could merge the wrong clients.

Verification commands:

```bash
PYTHONPATH=. python3 -m unittest tests.test_sales -v
PYTHONPATH=. python3 -m unittest discover -s tests -v
```

## Backup and rollback

Before applying a new production schema migration:

1. Stop scheduled MailOps writers.
2. Use SQLite online backup or copy the database together with its WAL and SHM files
   after a checkpoint.
3. Record the backup path, database hash, latest `schema_migrations` row, and MailOps
   version in the deployment audit.
4. Start MailOps and run `PRAGMA integrity_check`, the schema-version check, and the
   read-only dashboard smoke test before enabling scheduled work.

Migration 1 is additive. If application rollback is required, the previous MailOps
version can continue using the database because it ignores the new tables. If database
rollback is required, stop writers and restore the complete pre-migration backup;
never partially drop sales tables from a live database. Re-run integrity and existing
client-journey checks before resuming schedules.
