# Funding radar commands

## MCP tools (`company-mailops-sales`)

| Tool | Use |
|---|---|
| `funding_ask` | `{question, category?, jurisdiction?, limit?, min_score?, include_reviewed?}` → results, counts, freshness, stale_sources, manual_sources, profile_gaps |
| `funding_sources_get` | Every source with kind, enabled, last fetch, last error; plus the profile and its gaps |
| `funding_scan_run` | `{source_ids?}` → runs the read-only scan now (SEAO/CanadaBuys files can take a minute) |
| `funding_review_set` | `{opportunity_id, status, note?, by}` — status ∈ new, interested, applied, dismissed, not_eligible |
| `funding_profile_update` | `{changes, by}` — merge facts such as `{"ownership": {"women_owned": false}, "founded_year": 2024}` |

Resource: `mailops://funding/latest` (top 30 open matches).

## CLI (source checkout)

```bash
python3 -m velora_mailops --db "$DB" --company "$COMPANY" funding-sources --format text
python3 -m velora_mailops --db "$DB" --company "$COMPANY" funding-scan
python3 -m velora_mailops --db "$DB" --company "$COMPANY" funding-scan --source seao-open-data --source pme-mtl-evenements
python3 -m velora_mailops --db "$DB" --company "$COMPANY" funding-ask --question "appels d'offres gestion immobilière Montréal" --format text
python3 -m velora_mailops --db "$DB" --company "$COMPANY" funding-ask --category event --limit 10
python3 -m velora_mailops --db "$DB" --company "$COMPANY" funding-review --id OPPORTUNITY_ID --status interested --note "Prepare bid package" --by "Arnaud"
python3 -m velora_mailops --db "$DB" --company "$COMPANY" funding-profile
python3 -m velora_mailops --db "$DB" --company "$COMPANY" funding-profile --set 'ownership={"women_owned": false, "youth_owned_18_39": false}' --set founded_year=2024 --by "Arnaud"
python3 -m velora_mailops --db "$DB" --company "$COMPANY" funding-sources --disable canadabuys-open-tenders --by "Arnaud"
```

The scheduled job: `scripts/run_mailops.sh funding` (launchd label
`com.gestionvelora.mailops.funding`, daily at 07:30). The `funding-radar` autopilot then
raises review-only alerts for strong new matches (score ≥ profile `alert_min_score`),
changed watch pages, and sources that failed three scans in a row; they appear in
`autopilot-alerts` and the dashboard's Autopilots view.

## Natural-language mappings

- "What funding can we apply for?" / "latest subventions" → `funding_ask` with the question; no category.
- "Any appel d'offres / public tender for gestion immobilière?" → `funding_ask` with `category: tender`.
- "Prêt, capital, financement" → `funding_ask` with `category: loan` (the answer also includes grants and programs).
- "Crédits d'impôt" → `funding_ask` with `category: tax_credit`; remind the user that Revenu Québec and ARC pages are manual checks.
- "Événements / ateliers / webinaires" → `funding_ask` with `category: event`.
- "Is the radar up to date?" → `funding_sources_get`; if stale, offer `funding_scan_run`.
- "We applied to X" / "not for us" → `funding_review_set` with the user's name.
- "We are 2 employees, founded in 2024, women-owned" → `funding_profile_update`.

## Coverage and blind spots

`funding_ask` returns `coverage` (per category level and producing sources) and `blind_spots`
(what the radar structurally cannot see and what to do about it). Always mention the relevant
blind spot when the user asks for "everything" in a category: login portals (MERX search,
Biddingo, Bonfire, Ariba), the Benefits Finder questionnaire, invitation-only private buyers,
canada.ca pages, equity, and unknown profile facts.

## Answer format

Lead with the count and the as-of time. For each result: title — provider — category/jurisdiction —
deadline (days left) — score and 2–3 reasons — URL — next step. Close with stale sources,
profile gaps, and the manual-check list. Never state that something was submitted.
