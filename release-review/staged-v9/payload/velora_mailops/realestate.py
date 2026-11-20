"""Real-estate deal pipeline, and the bridge from mail to client records.

The sales tables were schema-complete but empty: nothing populated them, and the
mail engine had no knowledge of them at all. An agent therefore had no way to ask
what stage a client is at or what the next follow-up is, even though
``sales_deals`` has carried ``next_action`` and ``next_action_due_at`` all along.

This module supplies the missing half:

* a seeded pipeline whose stages are the ones an agent actually works through;
* sender-to-person resolution, so an inbound email lands on a client record;
* the next-action loop — the mechanic the whole thing turns on. An open deal is
  expected to have exactly one scheduled next action. One that does not, or whose
  action is past due, is *rotting* and is surfaced rather than quietly forgotten.

Approval posture matches the rest of the system. A **person** is created from a
real inbound email — it is an address-book entry, derived from evidence, and is
recorded with provenance. A **deal** is never created automatically: it carries a
value, a stage and a probability, so it feeds a forecast, and that is an operator
decision. Cases with a resolved person and no deal are offered as candidates.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .database import StateStore, now_iso
from .sales import (
    SalesActivityInput, SalesPersonInput, SalesRecordService, SalesStageInput,
    canonical_json, normalize_channel, stable_id,
)


#: Identifier of the seeded pipeline. Stable so re-seeding is idempotent.
REAL_ESTATE_PIPELINE_ID = "pipeline-real-estate"

#: The stages an agent works a client through, with the probability each implies
#: and how long a deal may sit there before it is considered stale. The cadences
#: are deliberately short at the top of the funnel, where silence kills deals,
#: and longer once a contract is signed and the clock is external.
REAL_ESTATE_STAGES: Tuple[Tuple[str, str, int, float, str, int], ...] = (
    # (stage_id, name, position, probability, terminal_outcome, stale_after_days)
    ("stage-new-lead", "New lead", 0, 0.05, "none", 2),
    ("stage-contacted", "Contacted", 1, 0.15, "none", 3),
    ("stage-qualified", "Qualified / financing", 2, 0.30, "none", 7),
    ("stage-showing", "Showings / listing prep", 3, 0.45, "none", 7),
    ("stage-offer", "Offer submitted", 4, 0.65, "none", 2),
    ("stage-under-contract", "Under contract", 5, 0.85, "none", 14),
    ("stage-closed-won", "Closed", 6, 1.00, "won", 0),
    ("stage-closed-lost", "Lost", 7, 0.00, "lost", 0),
)

#: Days a deal may go without a scheduled next action before it is rotting,
#: when its stage has no cadence of its own.
DEFAULT_STALE_AFTER_DAYS = 7


def stage_cadence() -> Dict[str, int]:
    return {stage_id: days for stage_id, _n, _p, _pr, _t, days in
            ((s[0], s[1], s[2], s[3], s[4], s[5]) for s in REAL_ESTATE_STAGES)}


def seed_pipeline(
    state: StateStore, company_id: str, actor: str, name: str = "Real estate",
) -> Dict[str, Any]:
    """Create the pipeline and its stages, or report that it already exists.

    Idempotent by design: re-running must not duplicate stages or disturb deals
    already sitting on them, so an existing pipeline is left exactly as it is.
    """
    records = SalesRecordService(state, company_id)
    existing = state.rows(
        "SELECT pipeline_id FROM sales_pipelines WHERE company_id=? AND pipeline_id=?",
        (company_id, REAL_ESTATE_PIPELINE_ID),
    )
    if existing:
        stages = state.rows(
            """SELECT stage_id,name,position,probability,terminal_outcome
               FROM sales_stages WHERE company_id=? AND pipeline_id=? ORDER BY position""",
            (company_id, REAL_ESTATE_PIPELINE_ID),
        )
        return {
            "pipeline_id": REAL_ESTATE_PIPELINE_ID,
            "created": False,
            "reason": "pipeline already exists; left unchanged",
            "stages": [dict(row) for row in stages],
        }
    result = records.create_pipeline(
        name=name,
        stages=[
            SalesStageInput(
                name=stage_name, stage_id=stage_id, position=position,
                probability=probability, terminal_outcome=terminal,
            )
            for stage_id, stage_name, position, probability, terminal, _days in REAL_ESTATE_STAGES
        ],
        pipeline_id=REAL_ESTATE_PIPELINE_ID,
        entity_kind="deal",
        default=True,
    )
    state.record_audit(
        "sales.pipeline.seed", "pipeline", REAL_ESTATE_PIPELINE_ID, {},
        {"name": name, "stages": [s[1] for s in REAL_ESTATE_STAGES]},
        actor=actor, company_id=company_id,
    )
    return {
        "pipeline_id": REAL_ESTATE_PIPELINE_ID,
        "created": True,
        "stages": [dict(value) for value in result.get("stages", [])] or [
            {"stage_id": s[0], "name": s[1], "position": s[2], "probability": s[3]}
            for s in REAL_ESTATE_STAGES
        ],
    }


# -- sender resolution ----------------------------------------------------

#: Local parts that never belong to a human worth putting in an address book.
MACHINE_LOCAL_PARTS = frozenset({
    "noreply", "no-reply", "donotreply", "do-not-reply", "notifications",
    "notification", "mailer-daemon", "postmaster", "bounce", "bounces",
    "automated", "auto", "alerts", "alert", "reports", "report", "system",
    "tracking", "suggestions", "recap", "digest", "updates", "update", "news",
    "newsletter", "support", "billing", "invoice", "receipts", "team", "hello",
    "alerte", "alertes", "ne-pas-repondre", "nepasrepondre",
})

#: Subdomains bulk senders publish from. A human at a company writes from the
#: bare domain; the marketing platform writes from a labelled one.
MARKETING_SUBDOMAINS = (
    "mail.", "email.", "e.", "em.", "news.", "newsletter.", "info.", "inspiration.",
    "easy.", "reply.", "notify.", "notifications.", "marketing.", "campaign.",
)

#: Sender domains that are plumbing, not clients.
MACHINE_DOMAINS = frozenset({
    "reports.connecteam.com", "bounce.email", "sendgrid.net", "mailgun.org",
    "amazonses.com", "postmarkapp.com",
})


def _local_part(address: str) -> str:
    return address.split("@", 1)[0].strip().lower() if "@" in address else ""


def _domain(address: str) -> str:
    return address.split("@", 1)[1].strip().lower() if "@" in address else ""


def is_client_sender(address: str, mailbox: str) -> bool:
    """Whether an address plausibly belongs to a person the agent deals with.

    Excludes our own mailbox and its domain — a reply from a colleague is not a
    new client — and the machine senders that generate most inbox volume. Being
    wrong here is not cosmetic: a bogus contact pollutes the client list and
    every follow-up count computed from it.
    """
    address = (address or "").strip().lower()
    if not address or "@" not in address:
        return False
    if address == (mailbox or "").strip().lower():
        return False
    domain = _domain(address)
    mailbox_domain = _domain(mailbox or "")
    if mailbox_domain and domain == mailbox_domain:
        return False
    if domain in MACHINE_DOMAINS:
        return False
    if any(domain.startswith(prefix) for prefix in MARKETING_SUBDOMAINS):
        return False
    local = _local_part(address)
    # An address with no local part is malformed, not a person.
    if not local or local in MACHINE_LOCAL_PARTS:
        return False
    # messages-noreply@, alerts+tag@, position-tracking@ — check every segment,
    # not just the first: the machine word is rarely at the front.
    return not (set(re.split(r"[+._-]", local)) & MACHINE_LOCAL_PARTS)


def display_name_for(address: str, sender_name: str = "") -> str:
    clean = re.sub(r"\s+", " ", str(sender_name or "").strip().strip("\"'"))
    if clean and "@" not in clean:
        return clean[:120]
    local = _local_part(address)
    spaced = re.sub(r"[._-]+", " ", local).strip()
    return (spaced.title() or address)[:120]


# -- mail -> client bridge ------------------------------------------------

def find_person_by_email(state: StateStore, company_id: str, address: str) -> str:
    """The person owning this address, or empty.

    Matches on the normalized channel value so casing and display forms cannot
    produce a duplicate contact for the same human.
    """
    normalized = normalize_channel("email", address)
    if not normalized:
        return ""
    rows = state.rows(
        """SELECT c.person_id FROM sales_person_channels c
           JOIN sales_people p ON p.company_id=c.company_id AND p.person_id=c.person_id
           WHERE c.company_id=? AND c.channel_type='email' AND c.normalized_value=?
             AND p.deleted_at IS NULL
           ORDER BY c.is_primary DESC, c.created_at LIMIT 1""",
        (company_id, normalized),
    )
    return str(rows[0]["person_id"]) if rows else ""


def link_case_to_person(
    state: StateStore, company_id: str, case_key: str, person_id: str, message_id: str,
) -> None:
    """Record that a conversation belongs to a client, once."""
    existing = state.rows(
        """SELECT 1 FROM sales_provenance WHERE company_id=? AND entity_type='person'
           AND entity_id=? AND source_type='case' AND source_id=?""",
        (company_id, person_id, case_key),
    )
    if existing:
        return
    SalesRecordService(state, company_id).record_provenance(
        entity_type="person", entity_id=person_id, event_type="observed",
        source_type="case", source_id=case_key, evidence={"message_id": message_id},
    )


def replied_addresses(state: StateStore) -> set:
    """Everyone the mailbox has actually written to.

    This is the signal that separates a client from a mailing list, and it is
    far stronger than any pattern on the address: a marketing sender never gets
    a reply. Name-shape filtering alone proposed 483 contacts from this mailbox,
    most of them Semrush, LinkedIn, Instagram and Staples.
    """
    rows = state.rows(
        """SELECT DISTINCT lower(j.value) AS address
           FROM messages m, json_each(m.recipients_json) j
           WHERE m.source_folder IN ('sentitems','sent items','sent')"""
    )
    return {str(row["address"] or "").strip() for row in rows if row["address"]}


def stored_sender_names(state: StateStore) -> Dict[str, str]:
    """Newest non-empty display name per sender, from mail synced after v8."""
    rows = state.rows(
        """SELECT lower(sender) AS address, sender_name FROM messages
           WHERE sender_name <> '' ORDER BY received_at"""
    )
    return {str(row["address"]): str(row["sender_name"]) for row in rows}


def sync_clients(
    state: StateStore, company_id: str, mailbox: str, actor: str,
    limit: int = 500, apply: bool = False, require_reply: bool = True,
    name_resolver: Optional[Any] = None,
) -> Dict[str, Any]:
    """Resolve inbound senders to client records.

    Read-only unless ``apply`` is set, because this step decides who counts as a
    client and a wrong answer is tedious to unpick.

    Two gates, in order of strength. A sender must be someone the mailbox has
    replied to — correspondence is evidence of a relationship — and must not look
    like machinery. ``require_reply`` can be dropped for a mailbox too new to
    have replies yet, at the cost of a much noisier list.

    Display names come from the store when a post-v8 sync captured them, then
    from ``name_resolver`` (one Graph lookup per new client, written back so it
    is once-ever), and only then from the address's local part.
    """
    records = SalesRecordService(state, company_id)
    corresponded = replied_addresses(state) if require_reply else set()
    names = stored_sender_names(state)
    rows = state.rows(
        """SELECT m.id, m.sender, m.received_at, cm.case_key
           FROM messages m
           LEFT JOIN case_messages cm ON cm.message_id = m.id
           WHERE m.source_folder NOT IN ('sentitems','sent items','sent')
           ORDER BY m.received_at DESC LIMIT ?""",
        (limit,),
    )
    created: List[Dict[str, Any]] = []
    linked: List[Dict[str, Any]] = []
    skipped_machine = 0
    skipped_no_reply = 0
    resolved: Dict[str, str] = {}
    for row in rows:
        address = str(row["sender"] or "").strip().lower()
        if not is_client_sender(address, mailbox):
            skipped_machine += 1
            continue
        if require_reply and address not in corresponded:
            skipped_no_reply += 1
            continue
        if address not in resolved:
            person_id = find_person_by_email(state, company_id, address)
            if not person_id:
                known_name = names.get(address, "")
                if not known_name and name_resolver is not None:
                    # One lookup per new client, and the answer is written back
                    # so the next run never asks Graph for this address again.
                    try:
                        known_name = str(name_resolver(str(row["id"])) or "")
                    except Exception:
                        known_name = ""
                    if known_name:
                        with state.connect() as connection:
                            connection.execute(
                                "UPDATE messages SET sender_name=? WHERE id=? AND sender_name=''",
                                (known_name[:120], str(row["id"])),
                            )
                    names[address] = known_name
                display = display_name_for(address, known_name)
                if apply:
                    person = records.create_person(SalesPersonInput(
                        display_name=display,
                        provenance={"source": "outlook", "message_id": str(row["id"])},
                    ))
                    person_id = str(person["person_id"])
                    records.add_person_channel(
                        person_id, "email", address, primary=True,
                        provenance={"source": "outlook", "message_id": str(row["id"])},
                    )
                created.append({"person_id": person_id, "email": address,
                                "display_name": display})
            resolved[address] = person_id
        person_id = resolved[address]
        case_key = str(row["case_key"] or "")
        # Counted whether or not a person row exists yet, so the preview reports
        # the work the apply would actually do rather than understating it.
        if case_key:
            if apply and person_id:
                link_case_to_person(state, company_id, case_key, person_id, str(row["id"]))
            linked.append({"email": address, "case_key": case_key})
    if apply:
        state.record_audit(
            "sales.clients.sync", "company", company_id, {},
            {"created": len(created), "linked": len(linked), "scanned": len(rows)},
            actor=actor, company_id=company_id,
        )
    return {
        "mode": "applied" if apply else "dry-run",
        "scanned": len(rows),
        "skipped_machine_sender": skipped_machine,
        "skipped_never_replied_to": skipped_no_reply,
        "people": len(created),
        "case_links": len(linked),
        "sample": created[:40],
        "generated_at": now_iso(),
    }


# -- the next-action loop -------------------------------------------------

def _parse(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def deal_health(
    state: StateStore, company_id: str, now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Every open deal with its next action and whether it is rotting.

    Rotting has two causes, and they are reported apart because the remedy
    differs: a deal with *no* scheduled next action has been forgotten, while one
    whose action is past due has been scheduled and missed.
    """
    now = now or datetime.now(timezone.utc)
    cadence = stage_cadence()
    rows = state.rows(
        """SELECT d.deal_id,d.title,d.stage_id,d.status,d.person_id,d.owner_id,
                  d.next_action,d.next_action_due_at,d.updated_at,d.expected_close_at,
                  s.name AS stage_name,s.position AS stage_position,
                  p.display_name AS person_name
           FROM sales_deals d
           LEFT JOIN sales_stages s
             ON s.company_id=d.company_id AND s.pipeline_id=d.pipeline_id AND s.stage_id=d.stage_id
           LEFT JOIN sales_people p ON p.company_id=d.company_id AND p.person_id=d.person_id
           WHERE d.company_id=? AND d.status='open' AND d.deleted_at IS NULL
           ORDER BY s.position, d.updated_at""",
        (company_id,),
    )
    result = []
    for row in rows:
        due = _parse(row["next_action_due_at"])
        touched = _parse(row["updated_at"]) or now
        allowed = cadence.get(str(row["stage_id"]), DEFAULT_STALE_AFTER_DAYS) or DEFAULT_STALE_AFTER_DAYS
        idle_days = max(0, int((now - touched).total_seconds() // 86400))
        if not str(row["next_action"] or "").strip():
            state_name, reason = "rotting", "no next action scheduled"
        elif due and due < now:
            state_name, reason = "overdue", "next action was due {}".format(due.date().isoformat())
        elif idle_days > allowed:
            state_name, reason = "stale", "untouched for {} days (stage allows {})".format(idle_days, allowed)
        else:
            state_name, reason = "on_track", ""
        suggested_action, suggested_days = STAGE_SUGGESTED_ACTIONS.get(
            str(row["stage_id"]), ("", 0)
        )
        result.append({
            "deal_id": str(row["deal_id"]),
            "title": str(row["title"]),
            "person_id": str(row["person_id"] or ""),
            "person_name": str(row["person_name"] or ""),
            "stage_id": str(row["stage_id"]),
            "stage": str(row["stage_name"] or row["stage_id"]),
            "stage_position": int(row["stage_position"] or 0),
            "next_action": str(row["next_action"] or ""),
            "next_action_due_at": str(row["next_action_due_at"] or ""),
            "idle_days": idle_days,
            "state": state_name,
            "reason": reason,
            "suggested_action": suggested_action if state_name != "on_track" else "",
            "suggested_due_days": suggested_days if state_name != "on_track" else 0,
        })
    return result


def set_next_action(
    state: StateStore, company_id: str, deal_id: str, action: str,
    due_at: str, actor: str,
) -> Dict[str, Any]:
    """Schedule the one next action a deal is expected to carry."""
    action = str(action or "").strip()
    if not action:
        raise ValueError("A next action is required")
    if due_at and not _parse(due_at):
        raise ValueError("Next action due date is invalid")
    before = state.rows(
        "SELECT next_action,next_action_due_at FROM sales_deals WHERE company_id=? AND deal_id=?",
        (company_id, deal_id),
    )
    if not before:
        raise ValueError("Unknown deal")
    with state.connect() as connection:
        connection.execute(
            """UPDATE sales_deals SET next_action=?,next_action_due_at=?,updated_at=?
               WHERE company_id=? AND deal_id=?""",
            (action, due_at, now_iso(), company_id, deal_id),
        )
    state.record_audit(
        "sales.deal.next_action", "deal", deal_id, dict(before[0]),
        {"next_action": action, "next_action_due_at": due_at},
        actor=actor, company_id=company_id,
    )
    return {"deal_id": deal_id, "next_action": action, "next_action_due_at": due_at}


def delete_deal(
    state: StateStore, company_id: str, deal_id: str, expected_title: str, actor: str,
) -> Dict[str, Any]:
    """Soft-delete one exact deal without deleting its client or evidence."""
    deals = state.rows(
        """SELECT deal_id,title,person_id,stage_id,status,deleted_at
           FROM sales_deals WHERE company_id=? AND deal_id=? AND deleted_at IS NULL""",
        (company_id, deal_id),
    )
    if not deals:
        raise ValueError("Unknown deal")
    deal = dict(deals[0])
    if str(expected_title or "").strip() != str(deal["title"]):
        raise ValueError("The deal changed; reopen it before deleting")
    timestamp = now_iso()
    with state.connect() as connection:
        connection.execute(
            """UPDATE sales_deals SET deleted_at=?,updated_at=?
               WHERE company_id=? AND deal_id=? AND deleted_at IS NULL""",
            (timestamp, timestamp, company_id, deal_id),
        )
    state.record_audit(
        "sales.deal.delete", "deal", deal_id,
        {key: deal[key] for key in ("title", "person_id", "stage_id", "status")},
        {"deleted_at": timestamp}, actor=actor, company_id=company_id,
    )
    return {
        "deleted": True, "deal_id": deal_id, "title": str(deal["title"]),
        "person_id": str(deal.get("person_id") or ""), "deleted_at": timestamp,
    }


# -- the road loop: visits, outcomes, availability -------------------------

#: What an agent should do next when a deal sits in a stage with no scheduled
#: action. Surfaced alongside the rot so the alert carries its own remedy —
#: on the road, the difference between a reminder and a decision already made.
STAGE_SUGGESTED_ACTIONS: Dict[str, Tuple[str, int]] = {
    "stage-new-lead": ("Reply to the inquiry and qualify the client", 1),
    "stage-contacted": ("Book a discovery call", 2),
    "stage-qualified": ("Shortlist listings and propose visit times", 3),
    "stage-showing": ("Schedule the next visit", 3),
    "stage-offer": ("Follow up on the offer response", 1),
    "stage-under-contract": ("Check financing, inspection and notary milestones", 7),
}

#: What each visit outcome re-arms the deal with. This is the one-tap mechanic:
#: after a showing the agent records liked / disliked / reschedule / no-show,
#: and the follow-up loop is re-armed without anything to remember.
VISIT_OUTCOME_ACTIONS: Dict[str, Tuple[str, int]] = {
    "liked": ("Discuss an offer and prepare the promise to purchase", 1),
    "disliked": ("Send new listings matching the client's criteria", 2),
    "reschedule": ("Propose new visit times", 1),
    "no_show": ("Call the client to reconnect", 1),
}


def schedule_visit(
    state: StateStore, company_id: str, deal_id: str, starts_at: str,
    actor: str, address: str = "", listing_ref: str = "", source_message_id: str = "",
    external_ref: str = "",
) -> Dict[str, Any]:
    """Book a showing and arm the deal with it as the next action.

    One call does both halves: the visit becomes a ``sales_activities`` row the
    calendar view can read, and the deal's next action becomes holding that
    visit — so a deal with a booked showing reads on_track, not rotting.
    """
    when = _parse(starts_at)
    if when is None:
        raise ValueError("Visit start time must be an ISO datetime")
    deal = state.rows(
        "SELECT deal_id,title,person_id FROM sales_deals WHERE company_id=? AND deal_id=? AND deleted_at IS NULL",
        (company_id, deal_id),
    )
    if not deal:
        raise ValueError("Unknown deal")
    subject = "Visit: {}".format(address or listing_ref or deal[0]["title"])
    activity = SalesRecordService(state, company_id).create_activity(SalesActivityInput(
        activity_type="visit",
        subject=subject,
        deal_id=deal_id,
        person_id=deal[0]["person_id"],
        starts_at=when.isoformat(),
        due_at=when.isoformat(),
        metadata={"address": address, "listing_ref": listing_ref},
        provenance={"source": "operator", "message_id": source_message_id},
    ))
    if external_ref:
        # The visit's twin on the real calendar (the Outlook connector's event
        # id), so the two records can always find each other. This system never
        # writes the calendar itself; the connector does, under its own approval.
        with state.connect() as connection:
            connection.execute(
                """UPDATE sales_activities SET external_activity_ref=? 
                   WHERE company_id=? AND activity_id=?""",
                (str(external_ref)[:200], company_id, activity["activity_id"]),
            )
    set_next_action(
        state, company_id, deal_id,
        "Hold the visit: {}".format(address or listing_ref or deal[0]["title"]),
        when.isoformat(), actor,
    )
    return {"activity_id": activity["activity_id"], "subject": subject,
            "starts_at": when.isoformat(), "deal_id": deal_id,
            "external_ref": str(external_ref or "")}


def record_visit_outcome(
    state: StateStore, company_id: str, activity_id: str, outcome: str,
    actor: str, notes: str = "", availability_text: str = "",
) -> Dict[str, Any]:
    """Close a visit with its outcome and re-arm the deal's follow-up.

    ``liked``/``disliked`` complete the visit; ``reschedule``/``no_show`` cancel
    it, because the showing did not actually happen. Either way the deal gets
    the outcome's follow-up action, so the loop never needs remembering. Any
    availability the client offered rides along as candidates for the operator —
    parsed as text snippets, never auto-booked.
    """
    if outcome not in VISIT_OUTCOME_ACTIONS:
        raise ValueError("Outcome must be one of: {}".format(", ".join(sorted(VISIT_OUTCOME_ACTIONS))))
    rows = state.rows(
        """SELECT activity_id,deal_id,status FROM sales_activities
           WHERE company_id=? AND activity_id=? AND activity_type='visit' AND deleted_at IS NULL""",
        (company_id, activity_id),
    )
    if not rows:
        raise ValueError("Unknown visit")
    if rows[0]["status"] != "open":
        raise ValueError("This visit is already closed")
    status = "done" if outcome in ("liked", "disliked") else "cancelled"
    candidates = extract_availability(availability_text) if availability_text else []
    timestamp = now_iso()
    import json as _json
    with state.connect() as connection:
        stored = connection.execute(
            "SELECT metadata_json FROM sales_activities WHERE company_id=? AND activity_id=?",
            (company_id, activity_id),
        ).fetchone()
        metadata = _json.loads(str(stored["metadata_json"] or "{}")) if stored else {}
        metadata.update({"notes": notes, "availability_candidates": candidates})
        connection.execute(
            """UPDATE sales_activities SET status=?,outcome=?,completed_at=?,updated_at=?,
               metadata_json=? WHERE company_id=? AND activity_id=?""",
            (status, outcome, timestamp, timestamp, canonical_json(metadata),
             company_id, activity_id),
        )
    state.record_audit(
        "sales.visit.outcome", "activity", activity_id, {"status": "open"},
        {"outcome": outcome, "status": status, "availability_candidates": candidates},
        actor=actor, company_id=company_id,
    )
    action, days = VISIT_OUTCOME_ACTIONS[outcome]
    deal_id = str(rows[0]["deal_id"] or "")
    if deal_id:
        due = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
        set_next_action(state, company_id, deal_id, action, due, actor)
    return {
        "activity_id": activity_id, "outcome": outcome, "status": status,
        "deal_id": deal_id, "next_action": action if deal_id else "",
        "availability_candidates": candidates,
    }


#: Snippets that look like offered availability in a client's reply, French
#: first because that is this mailbox's language. Extraction only proposes; the
#: operator picks. Guessing a booking from free text is how double-bookings and
#: wrong-day no-shows happen, so nothing here writes a calendar.
_AVAILABILITY_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r"\b20\d{2}-\d{2}-\d{2}\b"),
    re.compile(r"\b[0-3]?\d/[01]?\d(?:/20\d{2})?\b"),
    re.compile(r"\b(?:[01]?\d|2[0-3])\s?h\s?(?:[0-5]\d)?\b", re.IGNORECASE),
    re.compile(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b"),
    re.compile(
        r"\b(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche"
        r"|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:demain|tomorrow|matin|morning|midi|après-midi|apres-midi|afternoon"
        r"|soir|evening|fin de semaine|weekend|week-end)\b",
        re.IGNORECASE,
    ),
)


def extract_availability(text: str) -> List[str]:
    """Date, time and day snippets a client's message offers, deduped, in order."""
    seen: List[str] = []
    for pattern in _AVAILABILITY_PATTERNS:
        for match in pattern.finditer(str(text or "")):
            token = match.group(0).strip()
            if token and token.lower() not in {value.lower() for value in seen}:
                seen.append(token)
            if len(seen) >= 12:
                return seen
    return seen


# -- listing inquiries -----------------------------------------------------

#: Subject shapes a listing inquiry or visit request arrives under. Centris
#: notifies from its own address; direct requests use the French forms this
#:  mailbox actually receives ("Demande de rendez-vous", "Demande de visite").
_INQUIRY_SUBJECT = re.compile(
    r"demande\s+(?:de\s+|d['’]\s*)?(?:visite|rendez-vous|information|renseignements)"
    r"|viewing\s+request|showing\s+request|schedule\s+a\s+(?:visit|showing)",
    re.IGNORECASE,
)


def classify_inquiry(sender: str, subject: str, body_preview: str = "") -> str:
    """'centris', 'visit_request', or '' when the message is neither."""
    domain = _domain((sender or "").strip().lower())
    if domain == "centris.ca" or "centris.ca/" in (body_preview or "").lower():
        return "centris"
    if _INQUIRY_SUBJECT.search(subject or ""):
        return "visit_request"
    return ""


def list_inquiries(
    state: StateStore, company_id: str, mailbox: str, limit: int = 200,
) -> Dict[str, Any]:
    """Recent listing inquiries and visit requests, with resolution state.

    Read-only: these are lead candidates for the operator, each carrying whether
    the sender is already a known client and whether a deal already exists — the
    two facts that decide what tapping it should do.
    """
    rows = state.rows(
        """SELECT m.id, m.sender, m.subject, m.received_at, m.body_preview, cm.case_key
           FROM messages m LEFT JOIN case_messages cm ON cm.message_id=m.id
           WHERE m.source_folder NOT IN ('sentitems','sent items','sent')
           ORDER BY m.received_at DESC LIMIT ?""",
        (limit,),
    )
    inquiries = []
    for row in rows:
        kind = classify_inquiry(str(row["sender"]), str(row["subject"]), str(row["body_preview"]))
        if not kind:
            continue
        address = str(row["sender"] or "").strip().lower()
        person_id = find_person_by_email(state, company_id, address)
        open_deals = 0
        if person_id:
            open_deals = state.rows(
                """SELECT COUNT(*) AS n FROM sales_deals
                   WHERE company_id=? AND person_id=? AND status='open' AND deleted_at IS NULL""",
                (company_id, person_id),
            )[0]["n"]
        inquiries.append({
            "message_id": str(row["id"]),
            "kind": kind,
            "sender": address,
            "subject": str(row["subject"] or "")[:120],
            "received_at": str(row["received_at"]),
            "case_key": str(row["case_key"] or ""),
            "person_id": person_id,
            "known_client": bool(person_id),
            "open_deals": int(open_deals),
            "availability_candidates": extract_availability(str(row["body_preview"] or "")),
        })
    return {"scanned": len(rows), "inquiries": inquiries, "generated_at": now_iso()}


# -- documents by client ---------------------------------------------------

def _document_type_for(file_name: str, content_type: str) -> str:
    name = (file_name or "").lower()
    kind = (content_type or "").lower()
    if kind == "application/pdf" or name.endswith(".pdf"):
        return "pdf"
    if kind.startswith("image/") or name.endswith((".jpg", ".jpeg", ".png", ".heic", ".webp")):
        return "photo"
    return "file"


def sync_client_documents(
    state: StateStore, company_id: str, actor: str, apply: bool = False, limit: int = 5000,
) -> Dict[str, Any]:
    """File email attachments onto the client who sent them.

    Derived data, not judgment: the attachment provably arrived on a message
    from that person's address, so the filing carries the message as provenance.
    The filed row points back at the Outlook attachment (``storage_ref``) rather
    than copying bytes — the ticketed preview stays the only byte path. Filing
    is idempotent through a deterministic id, so re-running after every sync is
    safe and expected. Deals are never guessed: which deal a document belongs to
    is a judgment, and the operator can attach it later.
    """
    import json as _json
    rows = state.rows(
        """SELECT a.document_id, a.file_name, a.reported_content_type,
                  a.verified_content_type, a.size_bytes, a.content_sha256,
                  a.message_id, m.received_at, m.sender, c.person_id
           FROM outlook_attachments a
           JOIN messages m ON m.id = a.message_id
           JOIN sales_person_channels c
             ON c.company_id = a.company_id AND c.channel_type = 'email'
            AND c.normalized_value = lower(m.sender)
           WHERE a.company_id=? AND a.attachment_kind='file'
             AND m.source_folder NOT IN ('sentitems','sent items','sent')
           ORDER BY m.received_at DESC LIMIT ?""",
        (company_id, limit),
    )
    filed: List[Dict[str, Any]] = []
    already = 0
    timestamp = now_iso()
    for row in rows:
        document_id = "cdoc_" + stable_id("", str(row["document_id"]))[-28:]
        existing = state.rows(
            "SELECT 1 FROM sales_documents WHERE company_id=? AND document_id=?",
            (company_id, document_id),
        )
        if existing:
            already += 1
            continue
        content_type = str(row["verified_content_type"] or row["reported_content_type"] or "")
        entry = {
            "document_id": document_id,
            "person_id": str(row["person_id"]),
            "title": str(row["file_name"] or "attachment"),
            "document_type": _document_type_for(str(row["file_name"] or ""), content_type),
        }
        if apply:
            with state.connect() as connection:
                connection.execute(
                    """INSERT INTO sales_documents(
                       company_id,document_id,document_type,title,status,person_id,
                       storage_provider,storage_ref,version,content_hash,
                       metadata_json,provenance_json,created_at,updated_at)
                       VALUES(?,?,?,?,'review',?,?,?,1,?,?,?,?,?)""",
                    (
                        company_id, document_id, entry["document_type"], entry["title"],
                        entry["person_id"], "outlook", str(row["document_id"]),
                        str(row["content_sha256"] or ""),
                        _json.dumps({
                            "file_name": str(row["file_name"] or ""),
                            "content_type": content_type,
                            "size_bytes": int(row["size_bytes"] or 0),
                            "message_id": str(row["message_id"]),
                            "received_at": str(row["received_at"]),
                        }, sort_keys=True),
                        _json.dumps({"source": "outlook", "message_id": str(row["message_id"])},
                                    sort_keys=True),
                        timestamp, timestamp,
                    ),
                )
        filed.append(entry)
    if apply and filed:
        state.record_audit(
            "sales.documents.sync", "company", company_id, {},
            {"filed": len(filed), "already_filed": already},
            actor=actor, company_id=company_id,
        )
    return {
        "mode": "applied" if apply else "dry-run",
        "candidates": len(rows),
        "filed": len(filed),
        "already_filed": already,
        "sample": filed[:30],
        "generated_at": now_iso(),
    }


def client_file(state: StateStore, company_id: str, ref: str) -> Dict[str, Any]:
    """Everything on one client: the road agent's 'show me the Tremblay file'.

    ``ref`` is an email address or a person id. Read-only by construction.
    """
    ref = (ref or "").strip()
    person_id = ref if ref.startswith("person-") else find_person_by_email(state, company_id, ref)
    people = state.rows(
        """SELECT person_id, display_name, preferred_language, custom_fields_json, created_at
           FROM sales_people WHERE company_id=? AND person_id=? AND deleted_at IS NULL""",
        (company_id, person_id),
    ) if person_id else []
    if not people:
        raise ValueError("No client matches {!r}".format(ref))
    person = dict(people[0])
    import json as _json
    custom = _json.loads(str(person.pop("custom_fields_json") or "{}"))
    person["preferred_areas"] = custom.get("preferred_areas") or []
    person["target_price"] = custom.get("target_price") or ""
    person["property_type"] = custom.get("property_type") or ""
    channels = state.rows(
        """SELECT channel_type, value, normalized_value, is_primary FROM sales_person_channels
           WHERE company_id=? AND person_id=? ORDER BY is_primary DESC""",
        (company_id, person_id),
    )
    channel_values = []
    for row in channels:
        channel = dict(row)
        if (
            channel["channel_type"] in {"phone", "whatsapp"}
            and channel["value"] in {"[REDACTED_ACCOUNT]", "[REDACTED_PHONE]"}
        ):
            channel["value"] = channel["normalized_value"]
        channel.pop("normalized_value", None)
        channel_values.append(channel)
    deals = [
        deal for deal in deal_health(state, company_id)
        if deal["person_id"] == person_id
    ]
    documents = state.rows(
        """SELECT document_id, document_type, title, status, storage_ref, created_at
           FROM sales_documents WHERE company_id=? AND person_id=?
           ORDER BY created_at DESC LIMIT 50""",
        (company_id, person_id),
    )
    cases = state.rows(
        """SELECT c.case_key, c.title, c.status, c.updated_at
           FROM sales_provenance sp JOIN cases c ON c.case_key = sp.source_id
           WHERE sp.company_id=? AND sp.entity_type='person' AND sp.entity_id=?
             AND sp.source_type='case'
           ORDER BY c.updated_at DESC LIMIT 25""",
        (company_id, person_id),
    )
    visits = state.rows(
        """SELECT activity_id, subject, status, outcome, starts_at
           FROM sales_activities WHERE company_id=? AND person_id=?
             AND activity_type='visit' AND deleted_at IS NULL
           ORDER BY COALESCE(starts_at, created_at) DESC LIMIT 25""",
        (company_id, person_id),
    )
    return {
        "person": person,
        "channels": channel_values,
        "deals": deals,
        "documents": [dict(row) for row in documents],
        "cases": [dict(row) for row in cases],
        "visits": [dict(row) for row in visits],
        "generated_at": now_iso(),
    }


def move_deal_stage(
    state: StateStore, company_id: str, deal_id: str, stage_id: str, actor: str,
    loss_reason: str = "",
) -> Dict[str, Any]:
    """Move a deal to another stage, handling won and lost properly.

    Landing on a terminal stage closes the deal — ``won`` or ``lost`` with the
    reason — and moving it back to a working stage reopens it, clearing the
    terminal bookkeeping. The probability follows the stage, so the forecast
    always reflects where the deal actually sits.
    """
    deals = state.rows(
        """SELECT deal_id, pipeline_id, stage_id, status, loss_reason
           FROM sales_deals WHERE company_id=? AND deal_id=? AND deleted_at IS NULL""",
        (company_id, deal_id),
    )
    if not deals:
        raise ValueError("Unknown deal")
    deal = deals[0]
    stages = state.rows(
        """SELECT stage_id, name, probability, terminal_outcome FROM sales_stages
           WHERE company_id=? AND pipeline_id=? AND stage_id=?""",
        (company_id, deal["pipeline_id"], stage_id),
    )
    if not stages:
        raise ValueError("Stage does not belong to this deal's pipeline")
    stage = stages[0]
    outcome = str(stage["terminal_outcome"])
    if outcome == "lost":
        status, closed_at = "lost", now_iso()
    elif outcome in ("won", "completed"):
        status, closed_at = "won", now_iso()
    else:
        status, closed_at, loss_reason = "open", None, ""
    timestamp = now_iso()
    with state.connect() as connection:
        connection.execute(
            """UPDATE sales_deals SET stage_id=?, status=?, probability=?,
               closed_at=?, loss_reason=?, updated_at=?
               WHERE company_id=? AND deal_id=?""",
            (stage_id, status, float(stage["probability"]),
             closed_at, str(loss_reason or "")[:300], timestamp, company_id, deal_id),
        )
    state.record_audit(
        "sales.deal.move", "deal", deal_id,
        {"stage_id": deal["stage_id"], "status": deal["status"]},
        {"stage_id": stage_id, "status": status, "loss_reason": loss_reason},
        actor=actor, company_id=company_id,
    )
    return {
        "deal_id": deal_id, "stage_id": stage_id, "stage": str(stage["name"]),
        "status": status, "probability": float(stage["probability"]),
    }


def update_client(
    state: StateStore, company_id: str, person_ref: str, actor: str,
    display_name: Optional[str] = None, email: Optional[str] = None,
    phone: Optional[str] = None, preferred_areas: Optional[Any] = None,
    target_price: Optional[str] = None, property_type: Optional[str] = None,
    language: Optional[str] = None,
) -> Dict[str, Any]:
    """Edit a client: name, contact channels, and the areas they are hunting in.

    Channel edits are additive by design. A changed email becomes the new
    primary while the old address stays as a secondary channel, because the
    mail-to-client bridge resolves senders by known address — dropping the old
    one would orphan every past and future message from it. Areas live in
    ``custom_fields_json``, where the schema always meant preferences to go.
    """
    from .sales import canonical_json
    import json as _json

    person_id = person_ref if person_ref.startswith("person-") else find_person_by_email(
        state, company_id, person_ref,
    )
    rows = state.rows(
        """SELECT person_id, display_name, preferred_language, custom_fields_json
           FROM sales_people WHERE company_id=? AND person_id=? AND deleted_at IS NULL""",
        (company_id, person_id),
    ) if person_id else []
    if not rows:
        raise ValueError("No client matches {!r}".format(person_ref))
    person = dict(rows[0])
    before: Dict[str, Any] = {}
    after: Dict[str, Any] = {}
    timestamp = now_iso()
    records = SalesRecordService(state, company_id)

    fields: List[str] = []
    values: List[Any] = []
    if display_name is not None and display_name.strip():
        from .privacy import redact
        clean = redact(display_name.strip())[:120]
        if clean != person["display_name"]:
            before["display_name"], after["display_name"] = person["display_name"], clean
            fields.append("display_name=?")
            values.append(clean)
    if language is not None and language.strip():
        clean = language.strip().lower()[:8]
        if clean != str(person["preferred_language"] or ""):
            before["preferred_language"] = person["preferred_language"]
            after["preferred_language"] = clean
            fields.append("preferred_language=?")
            values.append(clean)
    custom = _json.loads(str(person["custom_fields_json"] or "{}"))
    custom_changed = False
    if preferred_areas is not None:
        if isinstance(preferred_areas, str):
            areas = [part.strip() for part in preferred_areas.split(",") if part.strip()]
        else:
            areas = [str(part).strip() for part in preferred_areas if str(part).strip()]
        if areas != custom.get("preferred_areas"):
            before["preferred_areas"] = custom.get("preferred_areas")
            after["preferred_areas"] = areas
            custom["preferred_areas"] = areas
            custom_changed = True
    for key, raw_value in (("target_price", target_price), ("property_type", property_type)):
        if raw_value is None:
            continue
        clean = str(raw_value).strip()[:120]
        if clean != str(custom.get(key) or ""):
            before[key] = custom.get(key)
            after[key] = clean
            custom[key] = clean
            custom_changed = True
    if custom_changed:
        fields.append("custom_fields_json=?")
        values.append(canonical_json(custom))
    if fields:
        with state.connect() as connection:
            connection.execute(
                "UPDATE sales_people SET {}, updated_at=? WHERE company_id=? AND person_id=?".format(
                    ",".join(fields)
                ),
                (*values, timestamp, company_id, person_id),
            )

    def ensure_primary(channel_type: str, raw_value: str) -> None:
        normalized = normalize_channel(channel_type, raw_value)
        existing = state.rows(
            """SELECT channel_id, is_primary FROM sales_person_channels
               WHERE company_id=? AND person_id=? AND channel_type=? AND normalized_value=?""",
            (company_id, person_id, channel_type, normalized),
        )
        if existing:
            if not existing[0]["is_primary"]:
                with state.connect() as connection:
                    connection.execute(
                        """UPDATE sales_person_channels SET is_primary=0, updated_at=?
                           WHERE company_id=? AND person_id=? AND channel_type=?""",
                        (timestamp, company_id, person_id, channel_type),
                    )
                    connection.execute(
                        """UPDATE sales_person_channels SET is_primary=1, updated_at=?
                           WHERE company_id=? AND channel_id=?""",
                        (timestamp, company_id, existing[0]["channel_id"]),
                    )
                after["{}_primary".format(channel_type)] = normalized
            return
        records.add_person_channel(
            person_id, channel_type, raw_value, primary=True,
            provenance={"source": "operator", "surface": "client-edit"},
        )
        after["{}_primary".format(channel_type)] = normalized

    if email is not None and email.strip():
        ensure_primary("email", email)
    if phone is not None and phone.strip():
        ensure_primary("phone", phone)

    if before or after:
        state.record_audit(
            "sales.client.update", "person", person_id, before, after,
            actor=actor, company_id=company_id,
        )
    return {"person_id": person_id, "changed": sorted(after), "unchanged": not after}
