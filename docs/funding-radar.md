# Funding and opportunity radar

The radar is the Company OS answer to "what public money, contract, program, or event is
open for us today?". Every day it reads public Québec, Canada, and Montréal sources,
scores what it finds against the company funding profile, and keeps the result in the
MailOps database with its evidence. The operator (or Claude/Codex through the
`company-funding-radar` skill) asks in plain language and gets a ranked, dated,
linked answer.

It is read-only by construction: HTTP GET only, no account, no form, no payment. Applying
is a human decision recorded with `funding-review`.

## Sources

| Id | Jurisdiction | Kind | What it yields |
|---|---|---|---|
| `seao-open-data` | Québec | OCDS JSON via Données Québec | Every active open/selective notice on SEAO (ministries, health, education, municipalities incl. Montréal). The latest weekly file is discovered through the CKAN API. |
| `canadabuys-new-tenders` | Canada | CSV | Federal notices published in the last day. |
| `canadabuys-open-tenders` | Canada | CSV (large) | Every open federal notice; only Québec/Canada-wide notices that match the profile are stored. |
| `quebec-aide-financiere` | Québec | HTML list | Québec.ca directory of financial-assistance programs for businesses (3 pages). |
| `investissement-quebec-programmes` | Québec | HTML list | IQ loans, non-repayable contributions, tax-credit attestations, with "mis à jour le" dates. |
| `investissement-quebec-evenements` | Québec | HTML list | IQ master classes, trade missions, networking (dated). |
| `quebec-fil-de-presse` | Québec | RSS | Government press releases filtered to funding/program announcements. |
| `gc-news-ised` | Canada | Atom | ISED announcements (programs, funds, small-business measures). |
| `gc-news-releases` | Canada | Atom | All federal news releases filtered to business funding and Québec/Montréal. |
| `pme-mtl-financement` | Montréal | HTML list | PME MTL funds (Fonds PME MTL, Jeunes entreprises, innovation, social economy, tariff relief). |
| `pme-mtl-evenements` | Montréal | HTML list | PME MTL workshops and information sessions (dated). |
| `montreal-entreprises` | Montréal | HTML list | Ville de Montréal programs and calls for proposals. |
| `nrc-irap` | Canada | HTML list | CNRC/PARI streams (AI adoption, hiring graduates, IP, clean tech). |
| `gc-news-dec` | Canada | Atom | DEC (Développement économique Canada pour les régions du Québec) announcements, filtered by author from the all-departments feed. |
| `revenu-quebec-credits` | Québec | HTML list | Every corporate tax credit page; sector-specific credits are scored down by the profile exclusions. |
| `quebec-embauche-aide` | Québec | HTML list | Services Québec hiring, training, and HR-support measures for employers. |
| `hydro-quebec-efficacite`, `energir-efficacite` | Québec / private | HTML list | Energy-efficiency programs and grants for commercial buildings. |
| `bdc`, `evol`, `fonds-ftq` | Canada / Québec / private | HTML list | BDC loan products, Evol financing for diverse ownership, Fonds FTQ development-capital criteria. |
| `rgcq-activites`, `corpiq-evenements`, `ccmm-evenements` | private | HTML list | Condominium-management, landlord, and Montréal business events (RGCQ slugs carry the date). |
| `achatscanada-nouvelles` | Canada | HTML list | Procurement Assistance Canada and supplier notices. |
| `merx-open-bids` | Canada | HTML list (partial) | Public, private, and municipal buyers; only the first rows render without a browser session, with closing date and province. |
| `ised-csbfp`, `futurpreneur` | — | watch | Pages without feeds; the radar hashes their visible text and alerts when they change. |
| `innovation-canada-benefits-finder`, `seao-portal`, `canadabuys-portal`, `boma-quebec`, `biddingo`, `bonfire`, `ariba-discovery`, `canada-grants-hub`, `dec-quebec`, `cra-business-credits`, `cra-sred`, `desjardins-entreprises`, `open-canada-grants-search` | — | reference | Manual checks: JavaScript applications, login portals, canada.ca (which drops automated connections from the runtime host), or history lookups. Listed in every answer. |

## Coverage and blind spots

Every answer and the dashboard carry a `coverage` block (per category: automatic, watch,
and reference sources, how many are producing, open items, and a level of strong /
moderate / weak / manual_only) and the `BLIND_SPOTS` list: personalised program finders,
login-only tender portals, invitation-only and private buyers, canada.ca pages, equity
and public offerings, and eligibility facts still unknown in the profile. "Catch all of
them" is not a claim the radar makes; the goal is high coverage with every gap visible.

Sources live in `velora_mailops/funding.py` (`SOURCE_CATALOG`) and are seeded into
`funding_sources` per company; an operator can disable one with
`funding-sources --disable ID --by NAME`.

## Profile and scoring

`velora_mailops/defaults/funding-profile.json` seeds `funding_profiles` for the tenant:
sector keywords (property and condominium management, building maintenance), UNSPSC
families, Montréal/Québec region terms, out-of-region terms, size, stage, ownership flags,
interests (digital, AI, productivity, hiring, training…), exclusions (agriculture, mining,
aerospace…), and thresholds (`alert_min_score`, `store_min_score`, `deadline_min_days`).

`score_opportunity` is deterministic: a category base (grant 30, tender 25, event 15,
news 10…), sector hits (+15…+30, core phrases +20), interests (+6 each, non-tender),
UNSPSC family (+15), region (+10 / −25 for another province on a tender), exclusions
(−30), deadline (too close −15, within two weeks +5, passed → expired), recency (+5),
and question terms at ask time (+8 each). Every result carries its reasons.

Tenders and news are stored only above their `store_min_score`, and a tender also needs a
sector or UNSPSC signal, so the database is not flooded with irrelevant notices; programs
and events are always stored. Every scan and every profile change re-scores all open rows,
so a keyword or threshold edit takes effect without waiting for the sources to change.
The `funding-radar` autopilot alerts on a tender only when a named service matched, never
on a UNSPSC family alone.

## Daily operation

1. `launchd` job `com.gestionvelora.mailops.funding` runs `scripts/run_mailops.sh funding`
   at 07:30 → `funding-scan`. Each source run is logged in `funding_scan_runs`; failures
   never stop the other sources.
2. The hourly `autopilots` job runs the `funding-radar` routine (owner: operations
   manager, daily cadence). It reads the database only and raises review-only alerts for
   strong new matches, changed watch pages, and sources failing three scans in a row.
3. The operator asks: `funding-ask --question "…" --format text`, the MCP tool
   `funding_ask`, or the **Funding** view of the dashboard.
4. Decisions are recorded with `funding-review` (audited in `audit_events`).

## Commands

```bash
python3 -m velora_mailops --db var/mailops.db funding-sources --format text
python3 -m velora_mailops --db var/mailops.db funding-scan
python3 -m velora_mailops --db var/mailops.db funding-ask --question "subventions transformation numérique PME Montréal"
python3 -m velora_mailops --db var/mailops.db funding-ask --category tender --min-score 50
python3 -m velora_mailops --db var/mailops.db funding-review --id ID --status interested --by "Arnaud"
python3 -m velora_mailops --db var/mailops.db funding-profile --set founded_year=2024 --by "Arnaud"
```

## Schema

Migration 9 (`funding-opportunity-radar`): `funding_sources`, `funding_opportunities`,
`funding_scan_runs`, `funding_profiles`. Opportunity ids are a hash of source id and the
source's own identifier (OCID, CanadaBuys reference, feed guid, or URL), so a re-scan
updates in place and keeps the operator's review state.

## Limits

- SEAO open data is published weekly (and monthly); the live SEAO search API requires a
  login, so a notice can be up to a week old in the radar. Use the SEAO portal for the
  day's notices when a bid is time-critical.
- Revenu Québec and Evol block automated readers; canada.ca hub pages can time out for
  scripts. They are reference/watch entries, never silently skipped.
- Eligibility is never decided by the radar. Ownership and size facts marked `unknown`
  are reported as profile gaps in every answer.
