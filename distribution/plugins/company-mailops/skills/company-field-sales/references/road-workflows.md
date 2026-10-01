# Road workflows

## Morning brief

1. Read open deals in pages and due activities or Beads follow-ups.
2. Join the current calendar and unresolved email requests.
3. Rank by explicit deadline, safety or commitment risk, overdue state, deal value,
   inactivity, travel practicality, and evidence confidence.
4. Return a short Today / Waiting / Approval view. Do not manufacture urgency from
   deal value alone.

## Before a visit or call

1. Resolve the exact person, organization, deal, location, and appointment.
2. Read recent inbound and outbound correspondence and canonical provenance.
3. State the current stage, objective, last commitment, open questions, requested
   documents, and next likely decision.
4. Flag stale prices, contradictory dates, consent restrictions, and missing facts.

## After a visit or call

1. Capture the outcome in the speaker’s language; preserve the original meaning.
2. Confirm ambiguous names, dates, amounts, products, and commitments.
3. Propose one activity/outcome with evidence and a deduplicated next follow-up.
4. Prepare CRM, calendar, document, or email changes separately according to their
   capabilities and approval boundaries.
5. Re-read the deal and report what is completed versus merely proposed.

## New lead

1. Search canonical people, organizations, email, phone, and current provider records.
2. Merge only on authoritative identity evidence; surface possible duplicates.
3. Capture source and consent provenance.
4. Propose the person or lead record, qualification facts, owner/routing suggestion,
   and first follow-up.

## Deal progression

1. Read current pipeline/stage and required fields.
2. Verify the evidence supporting the requested stage.
3. Check CRM provider support and exact mapped operation.
4. Propose stage, value, probability, close date, owner, and next action explicitly.
5. Do not treat a sent proposal, scheduled visit, or completed task as a won deal.

## Waiting and follow-up

Record whom the company is waiting for, what response or artifact is expected, the
last verified contact time, and the review date. Deduplicate by real-world request and
deal rather than creating one task per message. Completion requires outcome evidence.

## The follow-up loop (real-estate road tools)

The MCP now carries the loop directly; the phone app, calendar, and sending are
the connectors' jobs, and these tools are the record-keeping half.

- `sales_followups_get` — every open deal with its health (`on_track` /
  `stale` / `overdue` / `rotting`), the reason, and the stage's suggested
  remedy. This is the morning brief's deal section; `rotting_only: true` is the
  "what am I dropping" view.
- `sales_inquiries_list` — Centris notifications and French/English visit
  requests, each with whether the sender is already a client, their open deals,
  and any availability offered in the message.
- `sales_client_file_get` — one call, everything on a client: deals with
  health, filed documents, cases, visit history.

Writes ride the standard exact-approval loop (`sales_write_propose` →
the person's approval in the Company OS Console inbox → `sales_approved_execute`) with three operations:

- `deal.next_action` — `{deal_id, action, due_at?, by}`. Schedule the one next
  action a deal carries.
- `visit.schedule` — `{deal_id, starts_at, address?, listing_ref?,
  external_ref?, by}`. Books the showing and makes holding it the deal's next
  action.
- `visit.outcome` — `{activity_id, outcome: liked|disliked|reschedule|no_show,
  notes?, availability_text?, by}`. Closes the visit and re-arms the deal from
  the outcome playbook; any availability text is parsed into candidates, never
  auto-booked.

### Choreography with the Outlook connector

- **Calendar**: create the event with the connector (its own approval flow),
  then pass the returned event id as `external_ref` in `visit.schedule` so the
  visit and the calendar entry can always find each other. This system never
  writes the calendar itself.
- **Sending**: this runtime cannot send mail by design. Draft with the
  connector, get the human's approval in its flow, send with the connector,
  then record the touch here (`record_communication` via the canonical write
  path) so follow-up state stays truthful.
- **Rescheduling**: when a client's reply offers new times, close the old visit
  with `visit.outcome: reschedule` and pass the reply text as
  `availability_text` — the candidates come back parsed for the human to pick
  from before any new event is created.

- `client.update` — `{person_ref (id or email), display_name?, email?, phone?,
  preferred_areas?, language?, by}`. Edits the client record. A changed email
  becomes the new primary while the old one stays as a secondary channel, so
  past and future mail from either address still resolves to this client.
  `preferred_areas` takes a comma-separated string ("Rosemont, Villeray") — the
  voice-note path for "she'd rather be near the Plateau".
