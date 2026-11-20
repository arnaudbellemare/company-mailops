"""Evidence-linked monthly verification packs and annual AGA roll-ups.

The pack is deliberately conservative: a missing accounting source is an
exception, never a zero and never a successful reconciliation.  MailOps can
derive operational evidence from its existing ledgers; deposits, condo fees,
and budgets enter through reviewed verification inputs until a canonical
accounting connector owns those records.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import textwrap
from calendar import monthrange
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from .database import StateStore, now_iso
from .obligations import ObligationsLedger, _amount, _evidence_list, fingerprint


CATEGORIES = (
    "deposits", "condo_fees", "upperbee", "insurance_claims",
    "maintenance", "budget_variance",
)
CATEGORY_LABELS = {
    "deposits": "Deposits and collections",
    "condo_fees": "Condo fees",
    "upperbee": "Invoices and UpperBee approvals",
    "insurance_claims": "Insurance and claims",
    "maintenance": "Maintenance closures",
    "budget_variance": "Budget variance",
}
INPUT_STATUSES = ("reconciled", "pending", "exception", "not_applicable", "source_missing")
PACK_TYPES = ("monthly", "annual")


def _period(value: str) -> str:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}", text):
        raise ValueError("period must be YYYY-MM")
    year, month = map(int, text.split("-"))
    if month < 1 or month > 12:
        raise ValueError("period must be YYYY-MM")
    return "{:04d}-{:02d}".format(year, month)


def previous_period(now: Optional[datetime] = None) -> str:
    current = now or datetime.now(timezone.utc)
    year, month = current.year, current.month - 1
    if month == 0:
        year, month = year - 1, 12
    return "{:04d}-{:02d}".format(year, month)


def _period_end(period: str) -> str:
    year, month = map(int, _period(period).split("-"))
    return "{:04d}-{:02d}-{:02d}T23:59:59+00:00".format(year, month, monthrange(year, month)[1])


def _safe_url(value: Any) -> str:
    text = str(value or "").strip()
    parsed = urlparse(text)
    return text[:2000] if parsed.scheme in ("http", "https") and parsed.netloc else ""


def _slug(value: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", value.lower())).strip("-") or "company"


def _money(value: Any) -> str:
    return "-" if value is None else "{:,.2f}".format(float(value))


def _source(label: str, ref: str = "", url: str = "", kind: str = "record") -> Dict[str, str]:
    return {"label": str(label or ref or "Source")[:300], "ref": str(ref or "")[:500], "url": _safe_url(url), "kind": kind[:40]}


class VerificationPackService:
    """Builds truthful monthly snapshots and immutable PDF pack receipts."""

    def __init__(self, state: StateStore, company_id: str = "gestion-velora") -> None:
        self.state = state
        self.company_id = company_id
        self.obligations = ObligationsLedger(state, company_id)

    def upsert_input(self, fields: Dict[str, Any], by: str) -> Dict[str, Any]:
        if not str(by or "").strip():
            raise ValueError("A reviewer name is required")
        period = _period(str(fields.get("period") or ""))
        category = str(fields.get("category") or "").strip()
        if category not in CATEGORIES:
            raise ValueError("Unsupported verification category: {}".format(category))
        property_key = str(fields.get("property_key") or "").strip()
        label = str(fields.get("label") or "").strip()
        if not property_key or not label:
            raise ValueError("property_key and label are required")
        expected = _amount(fields.get("expected_amount"))
        actual = _amount(fields.get("actual_amount"))
        evidence = _evidence_list(fields.get("evidence"))
        status = str(fields.get("status") or "").strip()
        if not status:
            status = "reconciled" if expected is not None and actual is not None and abs(expected - actual) <= 0.01 else "pending"
        if status not in INPUT_STATUSES:
            raise ValueError("Unsupported verification status: {}".format(status))
        if status == "reconciled" and not evidence:
            raise ValueError("A reconciled verification input needs source evidence")
        external_ref = str(fields.get("external_ref") or "").strip() or "verification:{}".format(
            fingerprint(property_key, period, category, label)
        )
        input_id = str(fields.get("input_id") or "").strip() or fingerprint(self.company_id, external_ref)
        timestamp = now_iso()
        payload = (
            self.company_id, input_id, external_ref, property_key, period, category, label[:300],
            expected, actual, str(fields.get("currency") or "CAD")[:12], status,
            json.dumps(evidence, ensure_ascii=False), str(fields.get("notes") or "")[:1000],
            str(by)[:160], timestamp, timestamp,
        )
        with self.state.connect(immediate=True) as connection:
            connection.execute(
                """INSERT INTO verification_inputs(
                company_id,input_id,external_ref,property_key,period,category,label,
                expected_amount,actual_amount,currency,status,evidence_json,notes,
                reviewed_by,reviewed_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(company_id,external_ref) DO UPDATE SET
                property_key=excluded.property_key,period=excluded.period,category=excluded.category,
                label=excluded.label,expected_amount=excluded.expected_amount,
                actual_amount=excluded.actual_amount,currency=excluded.currency,status=excluded.status,
                evidence_json=excluded.evidence_json,notes=excluded.notes,
                reviewed_by=excluded.reviewed_by,reviewed_at=excluded.reviewed_at,
                updated_at=excluded.updated_at""", payload,
            )
        row = self.state.rows(
            "SELECT * FROM verification_inputs WHERE company_id=? AND external_ref=?",
            (self.company_id, external_ref),
        )[0]
        row["evidence"] = json.loads(row.pop("evidence_json") or "[]")
        self.state.record_audit(
            "verification.input.upsert", "verification_input", row["input_id"], {},
            {"period": period, "category": category, "status": status, "property_key": property_key},
            actor=by, company_id=self.company_id,
        )
        return row

    def import_inputs(self, items: Iterable[Dict[str, Any]], by: str) -> Dict[str, Any]:
        imported, errors = 0, []
        for index, item in enumerate(items):
            try:
                if not isinstance(item, dict):
                    raise ValueError("item is not an object")
                self.upsert_input(item, by)
                imported += 1
            except ValueError as exc:
                errors.append("item {}: {}".format(index, exc))
        return {"imported": imported, "errors": errors}

    def inputs(self, period: str, property_key: str) -> List[Dict[str, Any]]:
        rows = self.state.rows(
            """SELECT * FROM verification_inputs
            WHERE company_id=? AND period=? AND property_key=? ORDER BY category,label""",
            (self.company_id, _period(period), property_key),
        )
        for row in rows:
            row["evidence"] = json.loads(row.pop("evidence_json") or "[]")
        return rows

    def _message_source(self, message_id: str, label: str) -> Dict[str, str]:
        rows = self.state.rows("SELECT subject,web_link FROM messages WHERE id=?", (message_id,))
        return _source(label if not rows else rows[0]["subject"], message_id, rows[0]["web_link"] if rows else "", "email")

    def _obligation_sources(self, row: Dict[str, Any]) -> List[Dict[str, str]]:
        result: List[Dict[str, str]] = []
        for evidence in row.get("evidence") or []:
            ref = str(evidence.get("ref") or "")
            result.append(_source(evidence.get("label") or row["title"], ref, ref, evidence.get("type") or "evidence"))
        if row["source_type"] == "invoice":
            values = self.state.rows("SELECT source_message_id FROM invoices WHERE invoice_key=?", (row["source_id"],))
            if values:
                result.append(self._message_source(values[0]["source_message_id"], row["title"]))
        elif row["source_type"] in ("case", "board"):
            values = self.state.rows("SELECT original_message_id FROM cases WHERE case_key=?", (row["source_id"],))
            if values:
                result.append(self._message_source(values[0]["original_message_id"], row["title"]))
        elif row["source_type"] in ("document", "contract"):
            values = self.state.rows(
                """SELECT m.subject,m.web_link FROM outlook_attachments a JOIN messages m ON m.id=a.message_id
                WHERE a.company_id=? AND a.document_id=?""", (self.company_id, row["source_id"]),
            )
            if values:
                result.append(_source(values[0]["subject"], row["source_id"], values[0]["web_link"], "document"))
        unique: Dict[Tuple[str, str, str], Dict[str, str]] = {}
        for item in result:
            unique[(item["label"], item["ref"], item["url"])] = item
        return list(unique.values())

    @staticmethod
    def _category_for_obligation(row: Dict[str, Any]) -> str:
        text = " ".join(str(row.get(key) or "") for key in ("title", "counterparty", "waiting_on", "notes", "consequence")).lower()
        if any(word in text for word in ("insurance", "assurance", "claim", "sinistre", "certificate", "certificat", "policy", "police", "bfl")):
            return "insurance_claims"
        if "upperbee" in text or row.get("kind") in ("payment", "decision"):
            return "upperbee"
        return "maintenance"

    def monthly(self, period: str, property_key: str, as_of: Optional[datetime] = None) -> Dict[str, Any]:
        target = _period(period)
        if not str(property_key or "").strip():
            raise ValueError("property_key is required")
        sections: Dict[str, Dict[str, Any]] = {
            key: {"category": key, "label": CATEGORY_LABELS[key], "items": []}
            for key in CATEGORIES
        }
        for row in self.inputs(target, property_key):
            expected, actual = row["expected_amount"], row["actual_amount"]
            sources = [_source(item.get("label") or row["label"], item.get("ref") or "", item.get("ref") or "", item.get("type") or "evidence") for item in row["evidence"]]
            sections[row["category"]]["items"].append({
                "id": row["input_id"], "label": row["label"], "status": row["status"],
                "expected_amount": expected, "actual_amount": actual,
                "variance": None if expected is None or actual is None else round(actual - expected, 2),
                "currency": row["currency"], "detail": row["notes"], "sources": sources,
                "source_type": "verification_input",
            })
        obligations = self.obligations.list(property_key=property_key, include_closed=True, limit=5000)
        for row in obligations:
            if row["status"] == "cancelled":
                continue
            due_in_period = str(row.get("due_at") or "").startswith(target)
            closed_in_period = str(row.get("satisfied_at") or "").startswith(target)
            still_open = row["status"] in ("open", "waiting", "at_risk", "breached")
            if not (due_in_period or closed_in_period or still_open):
                continue
            status = "reconciled" if row["status"] == "satisfied" and row["evidence"] else (
                "exception" if row["status"] in ("at_risk", "breached") else "pending"
            )
            expected = float(row["amount"]) if row.get("amount") is not None else None
            actual = expected if status == "reconciled" else None
            sections[self._category_for_obligation(row)]["items"].append({
                "id": row["obligation_id"], "label": row["title"], "status": status,
                "expected_amount": expected, "actual_amount": actual,
                "variance": 0.0 if actual is not None else None, "currency": row["currency"],
                "detail": "{}; owner {}; due {}".format(row["status"], row["owner"], row["due_at"] or "not recorded"),
                "sources": self._obligation_sources(row), "source_type": "obligation",
            })
        all_sources: List[Dict[str, str]] = []
        exceptions: List[Dict[str, str]] = []
        for key in CATEGORIES:
            section = sections[key]
            items = section["items"]
            if not items:
                items.append({
                    "id": "missing:{}:{}".format(target, key), "label": "Authoritative source not connected",
                    "status": "source_missing", "expected_amount": None, "actual_amount": None,
                    "variance": None, "currency": "CAD",
                    "detail": "No reviewed {} evidence was available for this period.".format(section["label"].lower()),
                    "sources": [], "source_type": "coverage",
                })
            section["expected_total"] = round(sum(float(item["expected_amount"] or 0) for item in items), 2)
            section["actual_total"] = round(sum(float(item["actual_amount"] or 0) for item in items), 2)
            section["variance_total"] = round(section["actual_total"] - section["expected_total"], 2)
            statuses = {item["status"] for item in items}
            section["status"] = "exception" if "exception" in statuses else "incomplete" if statuses.intersection({"pending", "source_missing"}) else "verified"
            for item in items:
                all_sources.extend(item["sources"])
                if item["status"] in ("exception", "pending", "source_missing"):
                    exceptions.append({"category": key, "label": item["label"], "status": item["status"], "detail": item["detail"]})
        unique_sources: List[Dict[str, str]] = []
        seen = set()
        for item in all_sources:
            marker = (item["label"], item["ref"], item["url"])
            if marker not in seen:
                seen.add(marker)
                source_item = dict(item)
                source_item["source_no"] = "S{:03d}".format(len(unique_sources) + 1)
                unique_sources.append(source_item)
        source_numbers = {(item["label"], item["ref"], item["url"]): item["source_no"] for item in unique_sources}
        for section in sections.values():
            for item in section["items"]:
                item["source_numbers"] = [source_numbers[(source["label"], source["ref"], source["url"])] for source in item["sources"]]
        section_values = [sections[key] for key in CATEGORIES]
        status = "exception" if any(section["status"] == "exception" for section in section_values) else "incomplete" if any(section["status"] == "incomplete" for section in section_values) else "verified"
        return {
            "pack_type": "monthly", "company_id": self.company_id, "property_key": property_key,
            "period": target, "period_end": _period_end(target), "as_of": (as_of or datetime.now(timezone.utc)).isoformat(),
            "status": status, "sections": section_values, "exceptions": exceptions, "sources": unique_sources,
            "control_statement": "Missing sources are exceptions, never zero balances. Paying, promising, notifying, and approving remain human actions.",
        }

    def annual(self, year: int, property_key: str) -> Dict[str, Any]:
        if year < 2000 or year > 2200:
            raise ValueError("year is out of range")
        rows = self.state.rows(
            """SELECT * FROM verification_packs WHERE company_id=? AND property_key=?
            AND pack_type='monthly' AND period LIKE ? ORDER BY period,generated_at DESC""",
            (self.company_id, property_key, "{:04d}-%".format(year)),
        )
        latest: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            latest.setdefault(row["period"], row)
        months, sources, exceptions = [], [], []
        for month in range(1, 13):
            period = "{:04d}-{:02d}".format(year, month)
            row = latest.get(period)
            if not row:
                months.append({"period": period, "status": "missing", "pack_id": "", "exceptions": None, "source_count": 0, "content_sha256": ""})
                exceptions.append({"category": "monthly_pack", "label": "{} pack missing".format(period), "status": "source_missing", "detail": "Generate and approve the monthly verification pack."})
                continue
            manifest = json.loads(row["manifest_json"])
            months.append({
                "period": period, "status": manifest["status"], "pack_id": row["pack_id"],
                "exceptions": len(manifest.get("exceptions") or []), "source_count": len(manifest.get("sources") or []),
                "content_sha256": row["content_sha256"],
            })
            sources.append(_source("Monthly pack {}".format(period), row["pack_id"], "", "verification_pack"))
        status = "verified" if len(latest) == 12 and all(item["status"] == "verified" for item in months) else "incomplete"
        return {
            "pack_type": "annual", "company_id": self.company_id, "property_key": property_key,
            "year": year, "period": str(year), "as_of": datetime.now(timezone.utc).isoformat(),
            "status": status, "months": months, "exceptions": exceptions, "sources": sources,
            "control_statement": "This AGA roll-up is an index of immutable monthly pack receipts; missing months remain visible exceptions.",
        }

    def generate_monthly(self, period: str, property_key: str, output_root: str, by: str) -> Dict[str, Any]:
        return self._generate(self.monthly(period, property_key), output_root, by)

    def generate_annual(self, year: int, property_key: str, output_root: str, by: str) -> Dict[str, Any]:
        return self._generate(self.annual(year, property_key), output_root, by)

    def _generate(self, model: Dict[str, Any], output_root: str, by: str) -> Dict[str, Any]:
        if not str(by or "").strip():
            raise ValueError("A generator identity is required")
        content = render_pack_pdf(model)
        digest = hashlib.sha256(content).hexdigest()
        pack_id = fingerprint(self.company_id, model["property_key"], model["pack_type"], model["period"], digest)
        root = Path(output_root).expanduser().resolve()
        directory = root / _slug(self.company_id) / _slug(model["property_key"])
        directory.mkdir(parents=True, exist_ok=True)
        name = "{}-verification-{}-{}.pdf".format(model["pack_type"], model["period"], digest[:10])
        target = directory / name
        temporary = directory / ("." + name + ".tmp")
        temporary.write_bytes(content)
        os.replace(str(temporary), str(target))
        timestamp = now_iso()
        with self.state.connect(immediate=True) as connection:
            connection.execute(
                """INSERT OR IGNORE INTO verification_packs(
                company_id,pack_id,pack_type,property_key,period,status,manifest_json,
                content_sha256,file_path,generated_by,generated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (self.company_id, pack_id, model["pack_type"], model["property_key"], str(model["period"]),
                 model["status"], json.dumps(model, ensure_ascii=False, sort_keys=True), digest,
                 str(target), str(by)[:160], timestamp),
            )
        self.state.record_audit(
            "verification.pack.generate", "verification_pack", pack_id, {},
            {"type": model["pack_type"], "period": model["period"], "status": model["status"], "sha256": digest},
            actor=by, company_id=self.company_id,
        )
        return {"pack_id": pack_id, "pack_type": model["pack_type"], "period": model["period"], "property_key": model["property_key"], "status": model["status"], "content_sha256": digest, "file_path": str(target), "bytes": len(content)}

    def list_packs(self, property_key: str = "", limit: int = 100) -> List[Dict[str, Any]]:
        if property_key:
            return self.state.rows(
                """SELECT company_id,pack_id,pack_type,property_key,period,status,content_sha256,file_path,generated_by,generated_at
                FROM verification_packs WHERE company_id=? AND property_key=? ORDER BY generated_at DESC LIMIT ?""",
                (self.company_id, property_key, max(1, min(int(limit), 1000))),
            )
        return self.state.rows(
            """SELECT company_id,pack_id,pack_type,property_key,period,status,content_sha256,file_path,generated_by,generated_at
            FROM verification_packs WHERE company_id=? ORDER BY generated_at DESC LIMIT ?""",
            (self.company_id, max(1, min(int(limit), 1000))),
        )


class _PDF:
    """Small deterministic PDF 1.4 writer with clickable source annotations."""

    width, height = 612.0, 792.0

    def __init__(self) -> None:
        self.pages: List[Dict[str, Any]] = []
        self.page()

    def page(self) -> None:
        self.pages.append({"commands": [], "links": []})

    @property
    def current(self) -> Dict[str, Any]:
        return self.pages[-1]

    @staticmethod
    def _escape(value: str) -> bytes:
        raw = str(value).encode("cp1252", errors="replace")
        return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")

    def text(self, x: float, y: float, value: str, size: float = 9, bold: bool = False, color: Tuple[float, float, float] = (0.12, 0.15, 0.19), url: str = "") -> None:
        font = "F2" if bold else "F1"
        command = b"BT /%s %.2f Tf %.3f %.3f %.3f rg 1 0 0 1 %.2f %.2f Tm (%s) Tj ET\n" % (
            font.encode(), size, color[0], color[1], color[2], x, y, self._escape(value),
        )
        self.current["commands"].append(command)
        if _safe_url(url):
            self.current["links"].append((x, y - 2, min(self.width - 42, x + max(24, len(value) * size * 0.49)), y + size + 2, _safe_url(url)))

    def line(self, x1: float, y1: float, x2: float, y2: float, color: Tuple[float, float, float] = (0.82, 0.84, 0.87), width: float = 0.7) -> None:
        self.current["commands"].append(b"%.3f %.3f %.3f RG %.2f w %.2f %.2f m %.2f %.2f l S\n" % (color[0], color[1], color[2], width, x1, y1, x2, y2))

    def box(self, x: float, y: float, width: float, height: float, fill: Tuple[float, float, float]) -> None:
        self.current["commands"].append(b"%.3f %.3f %.3f rg %.2f %.2f %.2f %.2f re f\n" % (fill[0], fill[1], fill[2], x, y, width, height))

    def wrapped(self, x: float, y: float, value: str, width: float, size: float = 9, leading: float = 12, bold: bool = False, color: Tuple[float, float, float] = (0.12, 0.15, 0.19), url: str = "") -> float:
        chars = max(12, int(width / (size * 0.52)))
        lines = textwrap.wrap(str(value), width=chars, break_long_words=False, replace_whitespace=True) or [""]
        for line in lines:
            self.text(x, y, line, size, bold, color, url)
            y -= leading
        return y

    def bytes(self) -> bytes:
        objects: List[bytes] = [b"", b""]
        regular_id = len(objects) + 1
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        bold_id = len(objects) + 1
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
        page_ids = []
        for page in self.pages:
            content = b"".join(page["commands"])
            content_id = len(objects) + 1
            objects.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream")
            annot_ids = []
            for x1, y1, x2, y2, url in page["links"]:
                annot_id = len(objects) + 1
                objects.append(b"<< /Type /Annot /Subtype /Link /Rect [%.2f %.2f %.2f %.2f] /Border [0 0 0] /A << /S /URI /URI (%s) >> >>" % (x1, y1, x2, y2, self._escape(url)))
                annot_ids.append(annot_id)
            page_id = len(objects) + 1
            annots = b" /Annots [" + b" ".join(b"%d 0 R" % value for value in annot_ids) + b"]" if annot_ids else b""
            objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 %d 0 R /F2 %d 0 R >> >> /Contents %d 0 R%s >>" % (regular_id, bold_id, content_id, annots))
            page_ids.append(page_id)
        objects[1] = b"<< /Type /Pages /Count %d /Kids [%s] >>" % (len(page_ids), b" ".join(b"%d 0 R" % value for value in page_ids))
        objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
        output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = [0]
        for number, body in enumerate(objects, start=1):
            offsets.append(len(output))
            output.extend(b"%d 0 obj\n" % number + body + b"\nendobj\n")
        xref = len(output)
        output.extend(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
        for offset in offsets[1:]:
            output.extend(b"%010d 00000 n \n" % offset)
        output.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
        return bytes(output)


def render_pack_pdf(model: Dict[str, Any]) -> bytes:
    pdf = _PDF()
    navy, blue, muted = (0.07, 0.16, 0.28), (0.08, 0.43, 0.68), (0.38, 0.43, 0.49)

    def header(title: str, subtitle: str) -> float:
        pdf.box(0, 724, 612, 68, navy)
        pdf.text(42, 758, title, 20, True, (1, 1, 1))
        pdf.text(42, 739, subtitle, 9, False, (0.78, 0.87, 0.94))
        return 700

    title = "Monthly Verification Pack" if model["pack_type"] == "monthly" else "AGA Annual Verification Roll-up"
    y = header(title, "{} | {} | generated {}".format(model["property_key"], model["period"], str(model["as_of"])[:10]))
    status_color = (0.10, 0.55, 0.34) if model["status"] == "verified" else (0.82, 0.28, 0.18) if model["status"] == "exception" else (0.86, 0.56, 0.12)
    pdf.text(42, y, "OVERALL STATUS", 8, True, muted)
    pdf.text(42, y - 22, model["status"].upper(), 18, True, status_color)
    y -= 58
    y = pdf.wrapped(42, y, model["control_statement"], 528, 9.5, 13, False, navy)
    y -= 14
    if model["pack_type"] == "monthly":
        pdf.text(42, y, "CONTROL SUMMARY", 10, True, blue)
        y -= 20
        for section in model["sections"]:
            if y < 120:
                pdf.page(); y = header(title, "{} | {} | continued".format(model["property_key"], model["period"]))
            pdf.line(42, y + 7, 570, y + 7)
            pdf.text(42, y - 6, section["label"], 10, True, navy)
            pdf.text(410, y - 6, section["status"].upper(), 8, True, status_color if section["status"] != "verified" else (0.10, 0.55, 0.34))
            y -= 25
            pdf.text(42, y, "Expected", 7.5, True, muted); pdf.text(112, y, _money(section["expected_total"]), 8.5, True)
            pdf.text(205, y, "Actual", 7.5, True, muted); pdf.text(258, y, _money(section["actual_total"]), 8.5, True)
            pdf.text(350, y, "Variance", 7.5, True, muted); pdf.text(414, y, _money(section["variance_total"]), 8.5, True)
            y -= 18
            for item in section["items"][:12]:
                if y < 82:
                    pdf.page(); y = header(title, "{} | {} | continued".format(model["property_key"], model["period"]))
                refs = " [{}]".format(", ".join(item["source_numbers"])) if item.get("source_numbers") else ""
                pdf.text(48, y, item["status"].replace("_", " ").upper(), 7, True, muted)
                y = pdf.wrapped(122, y, item["label"] + refs, 438, 8.5, 11, False, navy)
                if item.get("variance") is not None:
                    pdf.text(122, y, "Expected {} | actual {} | variance {} {}".format(_money(item["expected_amount"]), _money(item["actual_amount"]), _money(item["variance"]), item["currency"]), 7.5, False, muted)
                    y -= 12
                y -= 5
    else:
        pdf.text(42, y, "TWELVE-MONTH CONTROL INDEX", 10, True, blue); y -= 22
        for month in model["months"]:
            pdf.line(42, y + 6, 570, y + 6)
            pdf.text(42, y - 5, month["period"], 9, True, navy)
            pdf.text(142, y - 5, month["status"].upper(), 8, True, muted)
            detail = "pack {} | exceptions {} | sources {}".format(month["pack_id"] or "missing", month["exceptions"] if month["exceptions"] is not None else "-", month["source_count"])
            pdf.text(260, y - 5, detail, 7.5, False, muted)
            y -= 28
    if model.get("exceptions"):
        pdf.page(); y = header("Exceptions Requiring Human Judgment", "{} | {}".format(model["property_key"], model["period"]))
        for number, item in enumerate(model["exceptions"], start=1):
            if y < 84:
                pdf.page(); y = header("Exceptions Requiring Human Judgment", "continued")
            pdf.text(42, y, "{:02d}".format(number), 8, True, (0.82, 0.28, 0.18))
            y = pdf.wrapped(76, y, "{} - {}".format(CATEGORY_LABELS.get(item["category"], item["category"]), item["label"]), 484, 9, 12, True, navy)
            y = pdf.wrapped(76, y, item.get("detail") or item["status"], 484, 8, 11, False, muted) - 9
    sources = model.get("sources") or []
    pdf.page(); y = header("Evidence and Source Index", "Clickable links are shown in blue; record identifiers remain when a web link is unavailable.")
    if not sources:
        pdf.wrapped(42, y, "No source evidence was connected. This is an unresolved verification exception.", 528, 10, 14, True, (0.82, 0.28, 0.18))
    for index, source in enumerate(sources, start=1):
        if y < 76:
            pdf.page(); y = header("Evidence and Source Index", "continued")
        number = source.get("source_no") or "S{:03d}".format(index)
        pdf.text(42, y, number, 8, True, blue, source.get("url") or "")
        y = pdf.wrapped(90, y, source["label"], 470, 8.5, 11, False, blue if source.get("url") else navy, source.get("url") or "")
        if source.get("ref"):
            pdf.text(90, y, "Reference: {}".format(source["ref"]), 7, False, muted)
            y -= 12
        y -= 7
    for page_no, page in enumerate(pdf.pages, start=1):
        page["commands"].append(b"BT /F1 7 Tf 0.38 0.43 0.49 rg 1 0 0 1 42 28 Tm (%s) Tj ET\n" % _PDF._escape("Company OS verification pack | page {} of {}".format(page_no, len(pdf.pages))))
    return pdf.bytes()
