# Monthly Verification Pack and AGA roll-up

The pack is the board-facing output of Company OS: once a month it states, with a
source index, what was reconciled, what is pending, and what is an exception for one
syndicate. It is conservative by design: a control whose authoritative source is not
connected is printed as **source not connected**, never as a zero or a green check.

## Sections

| Category | Fed by |
|---|---|
| Deposits and collections | reviewed verification inputs |
| Condo fees | reviewed verification inputs |
| Invoices and UpperBee approvals | ledger obligations of kind payment/decision + verification inputs |
| Insurance and claims | ledger obligations mentioning insurance, claims, certificates, BFL + inputs |
| Maintenance closures | remaining ledger obligations (deadlines, documents) + inputs |
| Budget variance | reviewed verification inputs |

Verification inputs (`verification_inputs`, migration 11) are the bridge until an
accounting connector exists: an operator records each monthly control with expected and
actual amounts, status, evidence, and notes. A `reconciled` input needs evidence. Import
them from JSON with `verification-inputs-import` or record one with the MCP tool
`verification_input_upsert`.

Every item carries its sources; the pack numbers them (S001…) and prints an evidence
index with clickable links where a web link exists and the record reference otherwise.

## Commands

```bash
python3 -m velora_mailops --db var/mailops.db verification-preview --period 2026-08 --property "SDC Enticy"
python3 -m velora_mailops --db var/mailops.db verification-inputs-import --file inputs.json --by "Arnaud"
python3 -m velora_mailops --db var/mailops.db verification-pack --period 2026-08 --property "SDC Enticy" --by "Arnaud"
python3 -m velora_mailops --db var/mailops.db verification-aga --year 2026 --property "SDC Enticy" --by "Arnaud"
```

MCP: `verification_pack_preview`, `verification_input_upsert`, `verification_pack_generate`,
`verification_aga_generate`; resources `mailops://verification/packs` and
`mailops://verification/{property_key}/{period}`.

## Receipts

Each generated PDF is written under `var/verification-packs/<company>/<property>/`
with the content hash in its name and a receipt row in `verification_packs` (manifest,
SHA-256, path, generator, time). Regenerating identical content is a no-op; a changed
month produces a new receipt. The AGA roll-up indexes the twelve latest monthly receipts
of a year and lists missing months as exceptions.

## Schedule

`com.gestionvelora.mailops.verification` runs on the 1st at 08:05: `obligations-sync`
then the pack for the previous month (property from `MAILOPS_VERIFICATION_PROPERTY`,
default SDC Enticy). Output goes to `var/log/verification.log`.

## Boundaries

The pack reports. It never pays, approves, notifies, or sends. Sensitive values in
evidence labels are redacted by the same rules as the rest of MailOps.
