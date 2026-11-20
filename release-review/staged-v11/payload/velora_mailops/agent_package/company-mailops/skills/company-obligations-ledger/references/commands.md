# Obligations ledger commands

## MCP tools (`company-mailops-sales`)

| Tool | Use |
|---|---|
| `obligations_brief` | `{soon_days?, watch_days?}` → counts, sections (breached, critical, high, waiting_overdue, watch, later), payments_due_soon, recently_satisfied, signals |
| `obligations_list` | `{status?, kind?, property_key?, include_closed?, limit?}` |
| `obligations_upsert` | `{obligation_id?, fields, by}` — create (no id) or update; `fields` keys: title, kind, due_at, counterparty, amount, currency, owner, property_key, waiting_on, promised_at, consequence, notes, evidence, recurrence, external_ref, status |
| `obligations_sync` | derive from invoice states and funding decisions; mark breaches |

Resource: `mailops://obligations/brief`.

Kinds: payment, document, deadline, renewal, decision, follow_up, application, statutory, other.
Statuses: open, waiting, at_risk, satisfied, breached, cancelled.
Recurrence: `{"months": 1}`, `{"days": 30}`, `{"years": 1, "until": "2028-07-31"}`.

## CLI (source checkout)

```bash
python3 -m velora_mailops --db "$DB" obligations-brief --format text
python3 -m velora_mailops --db "$DB" obligations-list --status waiting
python3 -m velora_mailops --db "$DB" obligations-add --title "BFL instalment 3 of 3" --kind payment --due 2026-09-28 --counterparty "BFL Canada" --amount 16838.69 --property "SDC Enticy" --consequence "Policy cancellation" --by "Arnaud"
python3 -m velora_mailops --db "$DB" obligations-update --id ID --status waiting --set waiting_on="SIMFIO" --set promised_at=2026-09-05 --by "Arnaud"
python3 -m velora_mailops --db "$DB" obligations-update --id ID --status satisfied --evidence "UpperBee payment 4471 confirmed 2026-09-03" --by "Arnaud"
python3 -m velora_mailops --db "$DB" obligations-import --file config/obligations/sdc-enticy-2026-09-01.json --by "Arnaud"
python3 -m velora_mailops --db "$DB" obligations-sync
```

Scheduled: `scripts/run_mailops.sh obligations` (launchd `com.gestionvelora.mailops.obligations`,
daily 07:45) runs sync and prints the brief to `var/log/obligations.log`. The
`obligations-at-risk` autopilot (finance controller, daily) raises review-only alerts;
the daily mail brief opens with the same at-risk list.

## Natural-language mappings

- "What's due / overdue / at risk / what do I chase?" → `obligations_brief`.
- "Show everything for SDC Enticy" → `obligations_list` with `property_key`.
- "We have to pay X by Y" / "Contractor promised Monday" → `obligations_upsert` (new).
- "Paid / delivered / done" → ask for proof, then `obligations_upsert` with `status: satisfied` and `evidence`.
- "Not our responsibility anymore" → `status: cancelled` with a note.
- "Refresh from invoices" → `obligations_sync`.

## Monthly verification pack (same MCP server)

`verification_pack_preview {period, property_key}` shows the month's controls and exceptions;
`verification_input_upsert {fields, by}` records a reviewed control (deposits, condo_fees,
upperbee, insurance_claims, maintenance, budget_variance; `reconciled` needs evidence);
`verification_pack_generate {period, property_key, by}` writes the board PDF and its receipt;
`verification_aga_generate {year, property_key, by}` rolls up twelve monthly receipts.
CLI: `verification-preview`, `verification-inputs-import`, `verification-pack`, `verification-aga`.
