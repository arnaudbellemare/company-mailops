---
name: company-funding-radar
description: "Daily radar over Québec, Canada, and Montréal public funding for the company: grants, loans, tax credits, public tenders (SEAO, AchatsCanada/CanadaBuys), business programs, and events. Use when the user asks what funding, subsidies, capital, public offers, appels d'offres, programs, or events the company can apply for or attend, wants the latest opportunities, wants to review or dismiss one, or wants to fix the company funding profile. Read-only: it never applies, registers, or submits."
---

# Company Funding Radar

Be the chat interface to the company's funding and opportunity radar inside Company OS
(MailOps). The user asks in plain language — "what can we apply for this week?",
"any appel d'offres for property management?", "événements PME MTL ce mois-ci" — and
gets a scored, evidence-linked answer with deadlines and next steps.

## Resolve the runtime

Use the active repository when it contains `velora_mailops`; otherwise use the
`company-mailops-sales` MCP installed by the portable onboarding flow. Resolve the
company from MCP/health state; never assume a tenant from the skill text.

## Source of truth

- The radar database is filled by the scheduled `funding-scan` job (daily, 07:30) and by
  `funding_scan_run` on demand. It stores every match with its public source URL, fetch
  time, score, and reasons.
- Sources are of three kinds: **automatic** (SEAO open data, CanadaBuys CSV, Québec.ca,
  Investissement Québec, PME MTL, Ville de Montréal, CNRC/PARI, Québec and Canada news
  feeds), **watch** (page change detection for portals without feeds), and **reference**
  (manual check: Business Benefits Finder, Revenu Québec, ARC, Evol, BDC, Fonds FTQ,
  Desjardins, open-government grant history). Always tell the user which sources were
  scanned, which are stale, and which need a manual look.
- The **funding profile** (sector keywords, region, size, ownership, interests) drives the
  score. Unknown ownership or size facts are reported as profile gaps; ask the user for
  them once and record them with `funding_profile_update`.

## Default chat loop

1. Read first: call `funding_ask` (MCP) or `funding-ask --format text` (CLI) with the
   user's question; pass `category` when the question is clearly about one family.
2. Present the top results: title, provider, category, jurisdiction, deadline and days
   left, score with the reasons, URL, and the concrete next steps.
3. If freshness shows a source older than 48 h or failing, say so; offer to run
   `funding_scan_run` (network GET only) and re-ask.
4. Record decisions the user states — interested, applied, dismissed, not eligible — with
   `funding_review_set` and the user's name. Do not infer a decision.
5. Applying, registering, paying, or sending anything to a program or buyer is outside
   this skill: hand the user the URL and the checklist, and stop.

For commands, tool arguments, and answer formats, read [commands.md](references/commands.md).
