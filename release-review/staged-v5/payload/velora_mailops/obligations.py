"""Obligations ledger and daily at-risk brief.

One ledger per company of every dated commitment the operator must not miss:
payments and instalments, documents owed to a third party, contract renewals,
insurance and certificate expiries, board decisions, contractor return dates,
funding applications, statutory dates. Each entry keeps its owner, due date,
counterparty, evidence, consequence, and a full event trail; a closing
requires evidence, so "paid" or "done" is never a status alone.

The daily brief ranks what is breached, due soon, waiting on someone past their
promise, or missing proof, and adds live signals from the rest of MailOps
(invoice states, waiting cases, funding deadlines) without copying them into
the ledger. Alerts are review-only; nothing here pays, sends, or promises.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .database import StateStore, now_iso


KINDS = ("payment", "document", "deadline", "renewal", "decision", "follow_up", "application", "statutory", "other")
STATUSES = ("open", "waiting", "at_risk", "satisfied", "breached", "cancelled")
OPEN_STATUSES = ("open", "waiting", "at_risk", "breached")
CLOSED_STATUSES = ("satisfied", "cancelled")
SOURCE_TYPES = ("manual", "import", "invoice", "case", "funding", "document", "board", "contract")
RISK_ORDER = {"breached": 0, "critical": 1, "high": 2, "waiting_overdue": 3, "watch": 4, "later": 5, "closed": 9}
DEFAULT_OWNER = "Arnaud Bellemare"
#: Text evidence shorter than this is a label, not proof.
MIN_EVIDENCE_CHARS = 6


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def parse_when(value: Any) -> Optional[datetime]:
    """ISO datetime or bare date; a bare date means end of that day in Montréal terms (23:59 UTC-4)."""
    text = str(value or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return datetime.strptime(text, "%Y-%m-%d").replace(hour=23, minute=59, tzinfo=timezone(timedelta(hours=-4)))
        except ValueError:
            return None
    try:
        return _utc(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except ValueError:
        return None


def fingerprint(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(part or "").strip().lower() for part in parts).encode("utf-8")).hexdigest()[:20]


def _amount(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace("$", "").replace(" ", "").replace(" ", "")
    if "," in text and "." not in text:
        text = text.replace(",", ".")
    else:
        text = text.replace(",", "")
    try:
        return float(text)
    except ValueError:
        raise ValueError("Amount is not a number: {}".format(value))


def _evidence_list(value: Any) -> List[Dict[str, str]]:
    """Normalise evidence into [{type, ref, label}]; strings become labels."""
    if value is None or value == "":
        return []
    items = value if isinstance(value, list) else [value]
    result: List[Dict[str, str]] = []
    for item in items:
        if isinstance(item, str):
            if len(item.strip()) < MIN_EVIDENCE_CHARS:
                raise ValueError("Evidence must describe the proof (message, document, receipt, photo), not a word")
            result.append({"type": "note", "ref": "", "label": item.strip()[:300]})
        elif isinstance(item, dict):
            kind = str(item.get("type") or "note")[:40]
            ref = str(item.get("ref") or item.get("id") or item.get("url") or "")[:400]
            label = str(item.get("label") or item.get("title") or ref or "")[:300]
            if not (ref or len(label) >= MIN_EVIDENCE_CHARS):
                raise ValueError("Evidence needs a reference or a descriptive label")
            result.append({"type": kind, "ref": ref, "label": label})
        else:
            raise ValueError("Evidence items must be strings or objects")
    return result


def assess(row: Dict[str, Any], now: datetime, soon_days: int = 7, watch_days: int = 30) -> Tuple[str, str]:
    """Risk level and reason for one obligation, from its status and dates."""
    status = row.get("status") or "open"
    if status in CLOSED_STATUSES:
        return "closed", status
    due = parse_when(row.get("due_at"))
    promised = parse_when(row.get("promised_at"))
    if status == "breached" or (due and due < now):
        days = int((now - due).total_seconds() // 86400) if due else 0
        return "breached", "due {}{}".format(due.date().isoformat() if due else "unknown", " · {} day(s) overdue".format(days) if days else "")
    if status == "waiting" and promised and promised < now:
        return "waiting_overdue", "waiting on {} since {}".format(row.get("waiting_on") or "a third party", promised.date().isoformat())
    if due:
        left = (due - now).total_seconds() / 86400.0
        if left <= 2:
            return "critical", "due {} ({} day(s) left)".format(due.date().isoformat(), max(0, int(left)))
        if left <= soon_days:
            return "high", "due {} ({} day(s) left)".format(due.date().isoformat(), int(left))
        if left <= watch_days:
            return "watch", "due {} ({} day(s) left)".format(due.date().isoformat(), int(left))
        return "later", "due {}".format(due.date().isoformat())
    if status == "at_risk":
        return "high", "flagged at risk, no due date"
    return "later", "no due date"


class ObligationsLedger:
    """Company-scoped ledger of dated commitments with evidence and a daily brief."""

    def __init__(self, state: StateStore, company_id: str = "gestion-velora") -> None:
        self.state = state
        self.company_id = company_id

    # -- rows ---------------------------------------------------------------------

    def _row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        row["evidence"] = json.loads(row.pop("evidence_json") or "[]")
        row["recurrence"] = json.loads(row.pop("recurrence_json") or "{}")
        return row

    def get(self, obligation_id: str) -> Optional[Dict[str, Any]]:
        rows = self.state.rows("SELECT * FROM obligations WHERE company_id=? AND obligation_id=?", (self.company_id, obligation_id))
        return self._row(rows[0]) if rows else None

    def find_by_ref(self, external_ref: str) -> Optional[Dict[str, Any]]:
        if not external_ref:
            return None
        rows = self.state.rows("SELECT * FROM obligations WHERE company_id=? AND external_ref=?", (self.company_id, external_ref))
        return self._row(rows[0]) if rows else None

    def list(
        self, status: str = "", kind: str = "", property_key: str = "", include_closed: bool = False,
        due_before: str = "", limit: int = 500,
    ) -> List[Dict[str, Any]]:
        clauses = ["company_id=?"]
        parameters: List[Any] = [self.company_id]
        if status:
            clauses.append("status=?")
            parameters.append(status)
        elif not include_closed:
            clauses.append("status IN ('open','waiting','at_risk','breached')")
        if kind:
            clauses.append("kind=?")
            parameters.append(kind)
        if property_key:
            clauses.append("property_key=?")
            parameters.append(property_key)
        if due_before:
            clauses.append("due_at!='' AND due_at<=?")
            parameters.append(due_before)
        parameters.append(max(1, min(int(limit), 5000)))
        rows = self.state.rows(
            "SELECT * FROM obligations WHERE {} ORDER BY CASE WHEN due_at='' THEN 1 ELSE 0 END, due_at, title LIMIT ?".format(" AND ".join(clauses)),
            parameters,
        )
        return [self._row(row) for row in rows]

    def events(self, obligation_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        return self.state.rows(
            "SELECT * FROM obligation_events WHERE company_id=? AND obligation_id=? ORDER BY id DESC LIMIT ?",
            (self.company_id, obligation_id, limit),
        )

    def _event(self, connection, obligation_id: str, event_type: str, detail: str, actor: str) -> None:
        connection.execute(
            "INSERT INTO obligation_events(company_id,obligation_id,event_type,detail,actor,created_at) VALUES(?,?,?,?,?,?)",
            (self.company_id, obligation_id, event_type, detail[:1000], actor[:120], now_iso()),
        )

    # -- writes -------------------------------------------------------------------

    @staticmethod
    def _validate(fields: Dict[str, Any], partial: bool = False) -> Dict[str, Any]:
        clean: Dict[str, Any] = {}
        if "title" in fields or not partial:
            title = str(fields.get("title") or "").strip()
            if not title:
                raise ValueError("An obligation needs a title")
            clean["title"] = title[:300]
        if "kind" in fields or not partial:
            kind = str(fields.get("kind") or "other").strip()
            if kind not in KINDS:
                raise ValueError("Unsupported obligation kind: {}".format(kind))
            clean["kind"] = kind
        if "status" in fields:
            status = str(fields.get("status") or "open").strip()
            if status not in STATUSES:
                raise ValueError("Unsupported obligation status: {}".format(status))
            clean["status"] = status
        for key in ("due_at", "promised_at"):
            if key in fields:
                value = str(fields.get(key) or "").strip()
                if value and not parse_when(value):
                    raise ValueError("{} must be an ISO date or datetime".format(key))
                clean[key] = value
        if "amount" in fields:
            clean["amount"] = _amount(fields.get("amount"))
        for key in ("counterparty", "property_key", "owner", "waiting_on", "consequence", "notes", "currency", "source_type", "source_id", "external_ref"):
            if key in fields:
                clean[key] = str(fields.get(key) or "").strip()[:600]
        if clean.get("source_type") and clean["source_type"] not in SOURCE_TYPES:
            raise ValueError("Unsupported source type: {}".format(clean["source_type"]))
        if "evidence" in fields:
            clean["evidence"] = _evidence_list(fields.get("evidence"))
        if "recurrence" in fields:
            recurrence = fields.get("recurrence") or {}
            if not isinstance(recurrence, dict):
                raise ValueError("recurrence must be an object such as {\"months\": 1} or {\"days\": 30}")
            if recurrence and not any(int(recurrence.get(key) or 0) > 0 for key in ("days", "months", "years")):
                raise ValueError("recurrence needs days, months, or years")
            clean["recurrence"] = recurrence
        return clean

    def add(self, fields: Dict[str, Any], by: str) -> Dict[str, Any]:
        if not (by or "").strip():
            raise ValueError("An operator name is required to add an obligation")
        clean = self._validate(fields)
        external_ref = clean.get("external_ref") or ""
        if external_ref and self.find_by_ref(external_ref):
            return self.update(self.find_by_ref(external_ref)["obligation_id"], fields, by)
        identifier = str(fields.get("obligation_id") or "").strip() or fingerprint(
            clean["title"], clean.get("due_at"), clean.get("counterparty"), external_ref or now_iso(),
        )
        status = clean.get("status") or "open"
        if status == "satisfied" and not clean.get("evidence"):
            raise ValueError("A satisfied obligation needs evidence")
        timestamp = now_iso()
        with self.state.connect(immediate=True) as connection:
            connection.execute(
                """INSERT INTO obligations(company_id,obligation_id,external_ref,kind,title,counterparty,property_key,amount,currency,
                due_at,promised_at,owner,status,waiting_on,source_type,source_id,evidence_json,consequence,notes,recurrence_json,
                satisfied_at,satisfied_by,parent_id,created_by,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (self.company_id, identifier, external_ref, clean["kind"], clean["title"], clean.get("counterparty") or "",
                 clean.get("property_key") or "", clean.get("amount"), clean.get("currency") or "CAD", clean.get("due_at") or "",
                 clean.get("promised_at") or "", clean.get("owner") or DEFAULT_OWNER, status, clean.get("waiting_on") or "",
                 clean.get("source_type") or "manual", clean.get("source_id") or "", json.dumps(clean.get("evidence") or [], ensure_ascii=False),
                 clean.get("consequence") or "", clean.get("notes") or "", json.dumps(clean.get("recurrence") or {}),
                 timestamp if status == "satisfied" else "", by if status == "satisfied" else "", str(fields.get("parent_id") or ""),
                 by, timestamp, timestamp),
            )
            self._event(connection, identifier, "created", "{} · {} · due {}".format(clean["kind"], clean["title"], clean.get("due_at") or "no date"), by)
        self.state.record_audit("obligation.create", "obligation", identifier, {}, {"title": clean["title"], "kind": clean["kind"], "due_at": clean.get("due_at") or ""}, actor=by, company_id=self.company_id)
        return self.get(identifier) or {}

    def update(self, obligation_id: str, changes: Dict[str, Any], by: str) -> Dict[str, Any]:
        if not (by or "").strip():
            raise ValueError("An operator name is required to update an obligation")
        current = self.get(obligation_id)
        if not current:
            raise ValueError("Unknown obligation: {}".format(obligation_id))
        clean = self._validate(changes, partial=True)
        clean.pop("external_ref", None)
        if "evidence" in clean:
            merged = list(current["evidence"])
            for item in clean["evidence"]:
                if item not in merged:
                    merged.append(item)
            clean["evidence"] = merged
        new_status = clean.get("status", current["status"])
        if new_status == "satisfied" and current["status"] != "satisfied":
            if not (clean.get("evidence") or current["evidence"]):
                raise ValueError("Closing an obligation needs evidence: attach the receipt, message, document, or photo reference")
            clean["satisfied_at"] = now_iso()
            clean["satisfied_by"] = by
        if new_status in OPEN_STATUSES and current["status"] == "satisfied":
            clean["satisfied_at"] = ""
            clean["satisfied_by"] = ""
        if not clean:
            return current
        timestamp = now_iso()
        assignments = ", ".join("{}=?".format("evidence_json" if key == "evidence" else "recurrence_json" if key == "recurrence" else key) for key in clean)
        values: List[Any] = []
        for key, value in clean.items():
            values.append(json.dumps(value, ensure_ascii=False) if key in ("evidence", "recurrence") else value)
        with self.state.connect(immediate=True) as connection:
            connection.execute(
                "UPDATE obligations SET {}, updated_at=? WHERE company_id=? AND obligation_id=?".format(assignments),
                values + [timestamp, self.company_id, obligation_id],
            )
            described = {key: value for key, value in clean.items() if key not in ("satisfied_at", "satisfied_by")}
            self._event(connection, obligation_id, "status" if "status" in clean else "updated", json.dumps(described, ensure_ascii=False, default=str), by)
        self.state.record_audit("obligation.update", "obligation", obligation_id,
                                {key: current.get(key) for key in clean}, {key: value for key, value in clean.items()}, actor=by, company_id=self.company_id)
        result = self.get(obligation_id) or {}
        if new_status == "satisfied" and current["status"] != "satisfied" and current.get("recurrence"):
            self._schedule_next(result, by)
        return result

    def _schedule_next(self, row: Dict[str, Any], by: str) -> Optional[Dict[str, Any]]:
        due = parse_when(row.get("due_at"))
        recurrence = row.get("recurrence") or {}
        if not due or not recurrence:
            return None
        months = int(recurrence.get("months") or 0) + 12 * int(recurrence.get("years") or 0)
        if months:
            month = due.month - 1 + months
            year = due.year + month // 12
            month = month % 12 + 1
            day = min(due.day, [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
            next_due = due.replace(year=year, month=month, day=day)
        else:
            next_due = due + timedelta(days=int(recurrence.get("days") or 0))
        until = parse_when(recurrence.get("until"))
        if until and next_due > until:
            return None
        return self.add({
            "title": row["title"], "kind": row["kind"], "due_at": next_due.date().isoformat(), "counterparty": row["counterparty"],
            "property_key": row["property_key"], "amount": row["amount"], "currency": row["currency"], "owner": row["owner"],
            "consequence": row["consequence"], "notes": row["notes"], "recurrence": recurrence, "source_type": row["source_type"],
            "source_id": row["source_id"], "parent_id": row["obligation_id"],
            "external_ref": "{}:{}".format(row["external_ref"], next_due.date().isoformat()) if row["external_ref"] else "",
        }, by)

    def attach_evidence(self, obligation_id: str, evidence: Any, by: str) -> Dict[str, Any]:
        return self.update(obligation_id, {"evidence": evidence}, by)

    def import_items(self, items: Iterable[Dict[str, Any]], by: str) -> Dict[str, Any]:
        created = updated = 0
        errors: List[str] = []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                errors.append("item {} is not an object".format(index))
                continue
            try:
                ref = str(item.get("external_ref") or "").strip() or "import:{}".format(fingerprint(item.get("title"), item.get("due_at"), item.get("counterparty")))
                payload = dict(item)
                payload["external_ref"] = ref
                payload.setdefault("source_type", "import")
                if self.find_by_ref(ref):
                    self.update(self.find_by_ref(ref)["obligation_id"], {key: value for key, value in payload.items() if key not in ("status",)}, by)
                    updated += 1
                else:
                    self.add(payload, by)
                    created += 1
            except ValueError as exc:
                errors.append("item {} ({}): {}".format(index, item.get("title") or "?", exc))
        return {"created": created, "updated": updated, "errors": errors}

    # -- derivation from the rest of MailOps -------------------------------------

    def _property_for_message(self, message_id: str, fallback_text: str = "") -> str:
        rows = self.state.rows(
            """SELECT b.display_name FROM message_entities me
            JOIN business_entities b ON b.entity_key=me.entity_key
            WHERE me.message_id=? AND b.entity_type='building'
            ORDER BY b.last_seen_at DESC LIMIT 1""", (message_id,),
        )
        if rows:
            return str(rows[0]["display_name"] or "").split(" — ", 1)[0].strip()
        text = str(fallback_text or "").lower()
        if "enticy" in text:
            return "SDC Enticy"
        return ""

    @staticmethod
    def _document_due(value: str) -> str:
        text = str(value or "").strip()
        for pattern in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
            try:
                return datetime.strptime(text[:10], pattern).date().isoformat()
            except ValueError:
                continue
        return ""

    def _sync_cases(self, current: datetime, by: str) -> int:
        created = 0
        # Only deadlines still ahead: a case whose triage SLA already passed is
        # not a commitment to backfill as "breached", it is a signal in the brief.
        for row in self.state.rows(
            """SELECT c.*,m.subject,m.body_preview,m.web_link FROM cases c
            JOIN messages m ON m.id=c.original_message_id
            WHERE c.deadline IS NOT NULL AND c.deadline!='' AND c.deadline>=?
            AND c.status NOT IN ('done','closed','cancelled')
            AND c.request_type IN ('contractor','board','report')""", (current.date().isoformat(),),
        ):
            property_key = self._property_for_message(
                row["original_message_id"], "{} {} {}".format(row["title"], row["subject"], row["body_preview"]),
            )
            if not property_key:
                continue
            ref = "case:{}".format(row["case_key"])
            if self.find_by_ref(ref):
                continue
            # Payment and legal cases are mostly platform notifications (UpperBee
            # receipts, notices); they stay signals rather than ledger rows.
            kind = {"contractor": "deadline", "board": "decision", "report": "document"}[row["request_type"]]
            self.add({
                "external_ref": ref, "kind": kind,
                "source_type": "board" if row["request_type"] == "board" else "case",
                "source_id": row["case_key"], "title": row["title"],
                "counterparty": row["waiting_for"] or "", "property_key": property_key,
                "owner": row["owner"] or DEFAULT_OWNER, "due_at": row["deadline"],
                "status": "waiting" if row["waiting_for"] else "open",
                "waiting_on": row["waiting_for"] or "",
                "consequence": "MailOps case follow-up deadline would be missed; confirm any external commitment before acting.",
                "notes": "Automatically derived from an explicit MailOps case deadline.",
                "evidence": [{"type": "message", "ref": row["web_link"] or row["original_message_id"], "label": row["subject"] or "Source email"}],
            }, by)
            created += 1
        return created

    def _sync_contract_documents(self, by: str) -> int:
        created = 0
        for row in self.state.rows(
            """SELECT document_id,document_type,title,status,expires_at,metadata_json,provenance_json,storage_ref
            FROM sales_documents WHERE company_id=? AND expires_at IS NOT NULL AND expires_at!=''
            AND status NOT IN ('expired','archived')""", (self.company_id,),
        ):
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
                provenance = json.loads(row["provenance_json"] or "{}")
            except (TypeError, ValueError):
                metadata, provenance = {}, {}
            property_key = str(metadata.get("building") or metadata.get("property_key") or provenance.get("building") or "").strip()
            if not property_key:
                property_key = "SDC Enticy" if "enticy" in str(row["title"]).lower() else ""
            if not property_key:
                continue
            ref = "contract:{}:{}".format(row["document_id"], str(row["expires_at"])[:10])
            if self.find_by_ref(ref):
                continue
            document_type = str(row["document_type"] or "").lower()
            text = "{} {}".format(document_type, row["title"]).lower()
            kind = "renewal" if any(word in text for word in ("contract", "insurance", "assurance", "certificate", "policy", "signature")) else "document"
            self.add({
                "external_ref": ref, "kind": kind,
                "source_type": "contract" if kind == "renewal" else "document",
                "source_id": row["document_id"], "title": "Review expiry: {}".format(row["title"]),
                "property_key": property_key, "due_at": row["expires_at"],
                "consequence": "Contract or document may lapse without reviewed renewal evidence.",
                "evidence": [{"type": "document", "ref": row["document_id"], "label": row["title"]}],
            }, by)
            created += 1
        return created

    def _sync_reviewed_document_facts(self, by: str) -> int:
        created = 0
        for row in self.state.rows(
            """SELECT f.fact_id,f.normalized_value,f.proposed_value,f.page_number,
            a.document_id,a.file_name,a.message_id,m.subject,m.body_preview,m.web_link
            FROM document_facts f JOIN document_extractions e ON e.extraction_id=f.extraction_id
            JOIN outlook_attachments a ON a.company_id=e.company_id AND a.document_id=e.document_id
            JOIN messages m ON m.id=a.message_id
            WHERE e.company_id=? AND e.status!='superseded' AND f.review_status='approved'
            AND f.field_key IN ('due_date','expiry_date','expiration_date','renewal_date')""", (self.company_id,),
        ):
            due = self._document_due(row["normalized_value"] or row["proposed_value"])
            if not due:
                continue
            text = "{} {} {}".format(row["file_name"], row["subject"], row["body_preview"])
            property_key = self._property_for_message(row["message_id"], text)
            if not property_key:
                continue
            ref = "document-fact:{}:{}".format(row["fact_id"], due)
            if self.find_by_ref(ref):
                continue
            lowered = text.lower()
            renewal = any(word in lowered for word in ("insurance", "assurance", "certificate", "certificat", "contract", "policy", "police"))
            self.add({
                "external_ref": ref, "kind": "renewal" if renewal else "document",
                "source_type": "document", "source_id": row["document_id"],
                "title": "{}: {}".format("Renew" if renewal else "Document deadline", row["file_name"] or row["subject"]),
                "property_key": property_key, "due_at": due,
                "consequence": "Reviewed document date would pass without closure evidence.",
                "evidence": [{"type": "document", "ref": row["web_link"] or row["document_id"], "label": "Reviewed fact {} on page {}".format(row["fact_id"], row["page_number"] or "?")}],
            }, by)
            created += 1
        return created

    def sync(self, now: Optional[datetime] = None, by: str = "MailOps ledger sync") -> Dict[str, Any]:
        """Derive reviewable obligations from structured MailOps evidence."""
        current = now or datetime.now(timezone.utc)
        created = closed = breached = 0
        sources = {"invoices": 0, "funding": 0, "cases": 0, "contracts": 0, "documents": 0}
        for row in self.state.rows(
            "SELECT * FROM invoices WHERE state IN ('overdue','unpaid','needs_review') AND occurred_at>=?",
            ((current - timedelta(days=365)).isoformat(),),
        ):
            ref = "invoice:{}".format(row["invoice_key"])
            if self.find_by_ref(ref):
                continue
            self.add({
                "external_ref": ref, "kind": "payment", "source_type": "invoice", "source_id": row["invoice_key"],
                "title": "Invoice {} · {}".format(row["invoice_number"] or "unknown", row["customer"] or "unknown party"),
                "counterparty": row["customer"] or "", "amount": row["amount"], "due_at": "",
                "status": "at_risk" if row["state"] == "overdue" else "open",
                "notes": "MailOps invoice state: {}. Confirm the due date and whether this is payable or receivable.".format(row["state"]),
                "evidence": [{"type": "message", "ref": row["source_message_id"], "label": "Invoice message"}],
            }, by)
            created += 1
            sources["invoices"] += 1
        for row in self.state.rows(
            """SELECT o.obligation_id,i.state FROM obligations o JOIN invoices i ON i.invoice_key=o.source_id
            WHERE o.company_id=? AND o.source_type='invoice' AND o.status IN ('open','waiting','at_risk','breached') AND i.state='paid'""",
            (self.company_id,),
        ):
            self.update(row["obligation_id"], {"status": "satisfied", "evidence": [{"type": "invoice", "ref": row["obligation_id"], "label": "MailOps invoice state changed to paid"}]}, by)
            closed += 1
        for row in self.state.rows(
            """SELECT opportunity_id,title,provider,deadline_at,url,review_status FROM funding_opportunities
            WHERE company_id=? AND review_status IN ('interested','applied') AND deadline_at!='' AND status='open'""",
            (self.company_id,),
        ):
            ref = "funding:{}".format(row["opportunity_id"])
            if self.find_by_ref(ref):
                continue
            self.add({
                "external_ref": ref, "kind": "application", "source_type": "funding", "source_id": row["opportunity_id"],
                "title": "Apply: {}".format(row["title"][:200]), "counterparty": row["provider"] or "", "due_at": row["deadline_at"],
                "status": "open", "consequence": "Missed application window",
                "evidence": [{"type": "url", "ref": row["url"], "label": "Funding radar source page"}],
            }, by)
            created += 1
            sources["funding"] += 1
        sources["cases"] = self._sync_cases(current, by)
        sources["contracts"] = self._sync_contract_documents(by)
        sources["documents"] = self._sync_reviewed_document_facts(by)
        created += sources["cases"] + sources["contracts"] + sources["documents"]
        for row in self.list(include_closed=False):
            level, _ = assess(row, current)
            if level == "breached" and row["status"] != "breached":
                self.update(row["obligation_id"], {"status": "breached"}, by)
                breached += 1
        return {"ran_at": current.isoformat(), "created": created, "closed": closed, "breached": breached, "created_by_source": sources}

    # -- brief --------------------------------------------------------------------

    def brief(self, now: Optional[datetime] = None, soon_days: int = 7, watch_days: int = 30) -> Dict[str, Any]:
        current = now or datetime.now(timezone.utc)
        rows = self.list(include_closed=False, limit=5000)
        sections: Dict[str, List[Dict[str, Any]]] = {key: [] for key in ("breached", "critical", "high", "waiting_overdue", "watch", "later")}
        for row in rows:
            level, reason = assess(row, current, soon_days, watch_days)
            row["risk"] = level
            row["risk_reason"] = reason
            row["missing_evidence"] = row["kind"] in ("payment", "document") and not row["evidence"]
            sections.setdefault(level, []).append(row)
        for level in sections:
            sections[level].sort(key=lambda item: (item.get("due_at") or "9999", item["title"]))
        since = (current - timedelta(days=7)).isoformat()
        satisfied = [self._row(row) for row in self.state.rows(
            "SELECT * FROM obligations WHERE company_id=? AND status='satisfied' AND satisfied_at>=? ORDER BY satisfied_at DESC LIMIT 20",
            (self.company_id, since),
        )]
        amounts_due = sum(float(row["amount"] or 0) for level in ("breached", "critical", "high") for row in sections[level] if row["kind"] == "payment")
        return {
            "as_of": current.isoformat(), "company_id": self.company_id,
            "counts": {level: len(items) for level, items in sections.items()},
            "open_total": len(rows), "payments_due_soon": round(amounts_due, 2),
            "sections": sections, "recently_satisfied": satisfied,
            "signals": self.signals(current),
            "boundaries": "Review-only brief. No payment, message, or commitment was made. Close an obligation only with evidence.",
        }

    def signals(self, now: datetime) -> Dict[str, Any]:
        """Live pointers from the rest of MailOps that are not ledger entries."""
        recent = (now - timedelta(days=30)).isoformat()
        waiting = self.state.rows(
            """SELECT case_key,title,waiting_for,deadline,updated_at FROM cases
            WHERE status='waiting' AND waiting_for!='' AND updated_at>=? ORDER BY updated_at DESC LIMIT 15""", (recent,),
        )
        invoices = self.state.rows(
            "SELECT invoice_number,customer,amount,state,occurred_at FROM invoices WHERE state IN ('overdue','unpaid','needs_review') ORDER BY occurred_at DESC LIMIT 15"
        )
        funding = self.state.rows(
            """SELECT opportunity_id,title,provider,deadline_at,match_score FROM funding_opportunities
            WHERE company_id=? AND status='open' AND review_status='new' AND deadline_at!='' AND deadline_at<=? AND match_score>=60
            ORDER BY deadline_at LIMIT 10""", (self.company_id, (now + timedelta(days=14)).isoformat()),
        )
        alerts = self.state.rows(
            "SELECT COUNT(*) AS value FROM autopilot_alerts WHERE status='open'"
        )[0]["value"]
        return {
            "waiting_cases": waiting, "invoice_exceptions": invoices, "funding_closing_soon": funding,
            "open_autopilot_alerts": int(alerts or 0),
        }

    # -- autopilot ----------------------------------------------------------------

    def radar_alerts(self, now: Optional[datetime] = None) -> Iterable[Dict[str, Any]]:
        current = now or datetime.now(timezone.utc)
        for row in self.list(include_closed=False, limit=5000):
            level, reason = assess(row, current)
            if level not in ("breached", "critical", "high", "waiting_overdue"):
                continue
            severity = {"breached": "critical", "critical": "high", "high": "medium", "waiting_overdue": "medium"}[level]
            amount = " · {:,.2f} {}".format(float(row["amount"]), row["currency"]) if row.get("amount") else ""
            yield {
                "case_key": row["source_id"] if row["source_type"] == "case" else "",
                "dedupe_key": "obligation:{}:{}".format(row["obligation_id"], level),
                "severity": severity,
                "title": "Obligation {}: {}".format(level.replace("_", " "), row["title"][:110]),
                "detail": "{} · {}{} · owner {} · {}{}. Review only; nothing has been paid or sent.".format(
                    row["kind"], row["counterparty"] or "no counterparty", amount, row["owner"], reason,
                    " · consequence: {}".format(row["consequence"]) if row["consequence"] else "",
                ),
            }

    # -- dashboard ----------------------------------------------------------------

    def workspace(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        current = now or datetime.now(timezone.utc)
        brief = self.brief(current)
        closed = [self._row(row) for row in self.state.rows(
            "SELECT * FROM obligations WHERE company_id=? AND status IN ('satisfied','cancelled') ORDER BY updated_at DESC LIMIT 100", (self.company_id,),
        )]
        for row in closed:
            row["risk"], row["risk_reason"] = assess(row, current)
        return {
            "company_id": self.company_id, "as_of": current.isoformat(), "counts": brief["counts"], "open_total": brief["open_total"],
            "payments_due_soon": brief["payments_due_soon"], "sections": brief["sections"], "closed": closed,
            "signals": brief["signals"], "kinds": list(KINDS), "statuses": list(STATUSES),
            "properties": sorted({row["property_key"] for level in brief["sections"].values() for row in level if row["property_key"]}),
        }


def format_brief_text(brief: Dict[str, Any]) -> str:
    lines = ["Obligations at-risk brief — {} — as of {}".format(brief["company_id"], brief["as_of"][:16].replace("T", " "))]
    counts = brief["counts"]
    lines.append("Open: {} · breached {} · due ≤2d {} · due ≤7d {} · waiting past promise {} · next 30d {}".format(
        brief["open_total"], counts.get("breached", 0), counts.get("critical", 0), counts.get("high", 0), counts.get("waiting_overdue", 0), counts.get("watch", 0)))
    if brief.get("payments_due_soon"):
        lines.append("Payments breached or due within 7 days: {:,.2f} CAD".format(brief["payments_due_soon"]))
    titles = {"breached": "BREACHED", "critical": "DUE IN 2 DAYS", "high": "DUE THIS WEEK", "waiting_overdue": "WAITING PAST PROMISE", "watch": "NEXT 30 DAYS"}
    for level in ("breached", "critical", "high", "waiting_overdue", "watch"):
        items = brief["sections"].get(level) or []
        if not items:
            continue
        lines.append("")
        lines.append("{} ({})".format(titles[level], len(items)))
        for row in items:
            amount = " · {:,.2f} {}".format(float(row["amount"]), row["currency"]) if row.get("amount") else ""
            lines.append("  - [{}] {}{} · {} · {}{}{}".format(
                row["kind"], row["title"], amount, row["counterparty"] or "no counterparty", row["risk_reason"],
                " · waiting on {}".format(row["waiting_on"]) if row.get("waiting_on") else "",
                " · NO EVIDENCE YET" if row.get("missing_evidence") else ""))
            if row.get("consequence"):
                lines.append("      consequence: {}".format(row["consequence"]))
    signals = brief.get("signals") or {}
    if signals.get("invoice_exceptions") or signals.get("waiting_cases") or signals.get("funding_closing_soon"):
        lines.append("")
        lines.append("SIGNALS FROM MAILOPS (not in the ledger)")
        for row in signals.get("invoice_exceptions") or []:
            lines.append("  - invoice {} · {} · {} · {}".format(row["invoice_number"] or "?", row["customer"] or "?", row["amount"] or "?", row["state"]))
        for row in signals.get("waiting_cases") or []:
            lines.append("  - waiting: {} · on {} · since {}".format(row["title"][:70], row["waiting_for"], str(row["updated_at"])[:10]))
        for row in signals.get("funding_closing_soon") or []:
            lines.append("  - funding closing {}: {} (score {})".format(str(row["deadline_at"])[:10], row["title"][:70], row["match_score"]))
    if brief.get("recently_satisfied"):
        lines.append("")
        lines.append("SATISFIED THIS WEEK ({})".format(len(brief["recently_satisfied"])))
        for row in brief["recently_satisfied"]:
            lines.append("  - {} · {}".format(row["title"], str(row.get("satisfied_at") or "")[:10]))
    lines.append("")
    lines.append(brief.get("boundaries") or "")
    return "\n".join(lines)
