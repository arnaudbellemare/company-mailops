from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .database import StateStore, now_iso
from .outlook import OutlookClient
from .privacy import redact, sensitive_fingerprint


MAX_PREVIEW_BYTES = 15 * 1024 * 1024
PREVIEW_MIME_TYPES = {"application/pdf", "image/jpeg", "image/png", "image/webp"}


def _safe_filename(value: Any) -> str:
    text = str(value or "attachment").replace("\\", "/").replace("\x00", "")
    name = PurePath(text).name.strip() or "attachment"
    return redact("".join(character for character in name if ord(character) >= 32)[:240])


def _attachment_kind(value: Mapping[str, Any]) -> str:
    odata_type = str(value.get("@odata.type") or value.get("attachment_kind") or "")
    if "itemAttachment" in odata_type or odata_type == "item":
        return "item"
    if "referenceAttachment" in odata_type or odata_type == "reference":
        return "reference"
    return "file"


def document_id_for(company_id: str, message_id: str, provider_attachment_id: str) -> str:
    digest = hashlib.sha256(
        "\x1f".join((company_id, message_id, provider_attachment_id)).encode("utf-8")
    ).hexdigest()[:28]
    return "att_{}".format(digest)


def sniff_content_type(content: bytes) -> str:
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return ""


@dataclass(frozen=True)
class PreviewPayload:
    document_id: str
    file_name: str
    content_type: str
    content: bytes
    document_revision: str


@dataclass(frozen=True)
class WordBox:
    page: int
    text: str
    x: float
    y: float
    width: float
    height: float


#: Extractors whose output carries no page coordinates. Facts they produce cannot
#: support a citation, so they are leads that require human verification — the same
#: rule supervision.md applies to Loci answers without source-level citations.
#: The grounded vision lane ("unlimited-ocr-ollama") is NOT listed: its "ocr" task
#: prompt returns per-line boxes, which is real, operator-verifiable provenance.
#: Only its degraded no-boxes-parsed variant is uncitable.
UNCITABLE_EXTRACTORS = frozenset({"unlimited-ocr-ollama-text"})


def extraction_is_citable(extractor: str) -> bool:
    return str(extractor or "") not in UNCITABLE_EXTRACTORS


class OllamaOCRAdapter:
    """Optional local vision-model OCR through an already-running Ollama daemon.

    This is a *second lane* for scans and handwriting the classic extractors cannot
    read. DeepSeek-OCR-derived models answer the bare "ocr" task prompt with
    grounded lines — ``text [x1, y1, x2, y2]CONTENT`` in a 0–1000 normalized
    space — so their facts carry a real line-level box and stay citable. When a
    response contains no parseable boxes, the lane degrades to boxless words and
    the facts are marked uncitable.

    Disabled unless a model is explicitly configured. The endpoint is restricted to
    loopback, mirroring OllamaEmbeddingClient: document bytes never leave the host,
    and MailOps neither downloads models nor calls a hosted service.
    """

    GROUNDED_LINE = re.compile(r"text\s*\[(\d+),\s*(\d+),\s*(\d+),\s*(\d+)\]\s*(\S.*)")

    def __init__(
        self, model: str = "", endpoint: str = "http://127.0.0.1:11434",
        timeout: float = 180.0,
    ) -> None:
        self.model = str(model or "")
        self.endpoint = str(endpoint or "").rstrip("/")
        self.timeout = timeout
        if self.model and not self.endpoint.startswith(("http://127.0.0.1:", "http://localhost:")):
            raise ValueError("Document OCR endpoint must be loopback")

    def status(self) -> Dict[str, Any]:
        available = bool(self.model)
        return {
            "installed": available,
            "available": available,
            "mode": "local_optional_second_lane",
            "model_downloaded_by_mailops": False,
            "cloud_upload": False,
            "citable": "line_grounded",
            "model": self.model,
            "endpoint": self.endpoint if available else "",
            "reason": (
                "ready; grounded output carries line-level boxes, ungrounded output stays uncitable"
                if available
                else "No local OCR model is configured; coordinate-based extraction remains active"
            ),
        }

    def version(self) -> str:
        return self.model or "unavailable"

    def extract(self, payload: PreviewPayload) -> Tuple[str, str, int, List[WordBox]]:
        if not self.status()["available"]:
            raise ValueError("Local vision OCR is not configured")
        if not payload.content_type.startswith("image/"):
            raise ValueError("Local vision OCR accepts images only")
        request = urllib.request.Request(
            self.endpoint + "/api/generate",
            data=json.dumps({
                "model": self.model,
                # The bare task prompt puts DeepSeek-OCR derivatives in grounding
                # mode; instruction-style prompts yield empty or ungrounded output.
                "prompt": "ocr",
                "images": [base64.b64encode(payload.content).decode("ascii")],
                "stream": False,
                "options": {"temperature": 0},
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, socket.timeout, TimeoutError, json.JSONDecodeError) as exc:
            raise ValueError("Local vision OCR is unavailable: {}".format(exc)) from exc
        text = str(result.get("response") or "").strip()
        if not text:
            raise ValueError("Local vision OCR found no readable text")
        words = self.parse_words(text)
        if not words:
            raise ValueError("Local vision OCR found no readable text")
        grounded = any(word.width > 0.0 or word.height > 0.0 for word in words)
        engine = "unlimited-ocr-ollama" if grounded else "unlimited-ocr-ollama-text"
        return engine, self.model, 1, words

    @classmethod
    def parse_words(cls, text: str) -> List[WordBox]:
        """Parse grounded ``text [x1, y1, x2, y2]CONTENT`` lines into word boxes.

        Coordinates arrive in the model's 0–1000 normalized space and every word
        on a line shares the line's box — coarser than tesseract's per-word
        geometry, but genuine provenance an operator can check against the page.
        Output with no parseable boxes degrades to boxless words; geometry is
        zeroed rather than guessed, because a fabricated coordinate would look
        like provenance the model never provided.
        """
        boxed: List[WordBox] = []
        for line in str(text or "").splitlines():
            for match in cls.GROUNDED_LINE.finditer(line):
                x1, y1, x2, y2 = (min(1.0, max(0.0, int(match.group(i)) / 1000.0)) for i in range(1, 5))
                width = max(0.0, x2 - x1)
                height = max(0.0, y2 - y1)
                if width <= 0.0 or height <= 0.0:
                    continue
                for token in match.group(5).split():
                    boxed.append(WordBox(1, token, x1, y1, width, height))
        if boxed:
            return boxed[:20000]
        return [
            WordBox(1, token, 0.0, 0.0, 0.0, 0.0)
            for token in str(text or "").split()
            if token
        ][:20000]


class FrankenOCRAdapter:
    """Optional, offline OCR fallback for scanned PDFs and complex images.

    MailOps never downloads models or sends bytes to a service. The adapter is
    active only when a local ``focr`` binary is already installed. Input and
    run-state live in a private temporary directory that is removed after every
    invocation.
    """

    def __init__(self, binary: Optional[str] = None) -> None:
        if binary is None:
            binary = shutil.which("focr") or ""
        self.binary = str(binary)

    def status(self) -> Dict[str, Any]:
        installed = bool(self.binary and os.path.isfile(self.binary) and os.access(self.binary, os.X_OK))
        return {
            "installed": installed,
            "available": installed,
            "mode": "offline_optional_fallback",
            "model_downloaded_by_mailops": False,
            "cloud_upload": False,
            "reason": "ready" if installed else "FrankenOCR is not installed; local PDF/text extraction remains active",
        }

    def version(self) -> str:
        if not self.status()["installed"]:
            return "unavailable"
        try:
            process = subprocess.run(
                [self.binary, "--version"], capture_output=True, text=True,
                check=False, timeout=5,
            )
            return redact((process.stdout or process.stderr).splitlines()[0])[:120] or "local"
        except Exception:
            return "local"

    def extract(self, payload: PreviewPayload) -> Tuple[str, str, int, List[WordBox]]:
        if not self.status()["installed"]:
            raise ValueError("FrankenOCR fallback is not installed")
        suffix = {
            "application/pdf": ".pdf",
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/webp": ".webp",
        }.get(payload.content_type, ".bin")
        with tempfile.TemporaryDirectory(prefix="mailops-focr-") as directory:
            os.chmod(directory, 0o700)
            source = Path(directory) / ("source" + suffix)
            source.touch(mode=0o600, exist_ok=False)
            source.write_bytes(payload.content)
            os.chmod(source, 0o600)
            run_store = Path(directory) / "run-store"
            run_store.mkdir(mode=0o700)
            environment = os.environ.copy()
            environment["FOCR_RUN_STORE"] = str(run_store)
            try:
                process = subprocess.run(
                    [self.binary, "ocr", str(source), "--json"],
                    capture_output=True, check=False, timeout=240, env=environment,
                )
            except subprocess.TimeoutExpired as exc:
                raise ValueError("FrankenOCR local extraction failed") from exc
            if process.returncode:
                raise ValueError("FrankenOCR local extraction failed")
            try:
                result = json.loads(process.stdout.decode("utf-8", errors="strict"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("FrankenOCR returned invalid structured JSON") from exc
        words, pages = self.parse_words(result)
        if not words:
            raise ValueError("FrankenOCR found no readable text")
        return "frankenocr", self._reported_version(result), pages, words

    def _reported_version(self, result: Any) -> str:
        binary_version = self.version()
        model_version = ""
        if isinstance(result, Mapping):
            metadata = result.get("metadata") or result.get("meta") or {}
            if not isinstance(metadata, Mapping):
                metadata = {}
            model = result.get("model") or result.get("model_version") or metadata.get("model") or metadata.get("model_version")
            if isinstance(model, Mapping):
                model = model.get("version") or model.get("name") or ""
            model_version = redact(str(model or ""))[:80]
        return "{}{}".format(binary_version, " · model {}".format(model_version) if model_version else "")[:160]

    @classmethod
    def parse_words(cls, result: Any) -> Tuple[List[WordBox], int]:
        pages = cls._page_values(result)
        words: List[WordBox] = []
        for index, page in enumerate(pages, start=1):
            if not isinstance(page, Mapping):
                continue
            page_number = cls._int(page.get("page_number") or page.get("page") or page.get("index"), index)
            if page_number == index - 1:
                page_number += 1
            width, height = cls._page_size(page)
            for span in cls._span_values(page):
                if not isinstance(span, Mapping):
                    continue
                text = str(span.get("text") or span.get("content") or span.get("value") or "").strip()
                if not text:
                    continue
                box = span.get("bbox") or span.get("bounding_box") or span.get("box") or span.get("rect")
                normalized = cls._normalize_box(box, width, height)
                if normalized:
                    words.append(WordBox(page_number, text, *normalized))
        return words, len(pages)

    @staticmethod
    def _int(value: Any, default: int) -> int:
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return default

    @classmethod
    def _page_values(cls, value: Any) -> List[Any]:
        if isinstance(value, list):
            if value and all(isinstance(item, Mapping) for item in value):
                return value
            return []
        if not isinstance(value, Mapping):
            return []
        pages = value.get("pages")
        if isinstance(pages, list):
            return pages
        for key in ("document", "result", "output", "data"):
            nested = value.get(key)
            found = cls._page_values(nested)
            if found:
                return found
        # Some CLI versions return one page-shaped JSON object for images.
        if any(key in value for key in ("spans", "words", "blocks", "items", "lines")):
            return [value]
        return []

    @classmethod
    def _span_values(cls, page: Mapping[str, Any]) -> List[Any]:
        values: List[Any] = []
        for key in ("spans", "words", "items", "lines", "blocks", "paragraphs"):
            candidate = page.get(key)
            if not isinstance(candidate, list):
                continue
            for item in candidate:
                if isinstance(item, Mapping) and any(
                    isinstance(item.get(child), list)
                    for child in ("spans", "words", "items", "lines", "blocks", "paragraphs")
                ):
                    values.extend(cls._span_values(item))
                else:
                    values.append(item)
        return values

    @staticmethod
    def _page_size(page: Mapping[str, Any]) -> Tuple[float, float]:
        size = page.get("size") or page.get("dimensions") or {}
        if not isinstance(size, Mapping):
            size = {}
        try:
            width = float(page.get("width") or size.get("width") or 1)
            height = float(page.get("height") or size.get("height") or 1)
        except (TypeError, ValueError):
            return 1.0, 1.0
        return max(1.0, width), max(1.0, height)

    @staticmethod
    def _normalize_box(value: Any, page_width: float, page_height: float) -> Optional[Tuple[float, float, float, float]]:
        try:
            if isinstance(value, Mapping):
                x = float(value.get("x", value.get("x0", value.get("left", 0))))
                y = float(value.get("y", value.get("y0", value.get("top", 0))))
                if "width" in value or "w" in value:
                    width = float(value.get("width", value.get("w", 0)))
                    height = float(value.get("height", value.get("h", 0)))
                else:
                    width = float(value.get("x1", value.get("right", x))) - x
                    height = float(value.get("y1", value.get("bottom", y))) - y
            elif isinstance(value, (list, tuple)) and len(value) >= 4:
                x, y, x2, y2 = (float(part) for part in value[:4])
                width, height = x2 - x, y2 - y
            else:
                return None
        except (TypeError, ValueError):
            return None
        if max(abs(x), abs(y), abs(width), abs(height)) > 1.0:
            x, width = x / page_width, width / page_width
            y, height = y / page_height, height / page_height
        x, y = max(0.0, min(1.0, x)), max(0.0, min(1.0, y))
        width = max(0.0, min(1.0 - x, width))
        height = max(0.0, min(1.0 - y, height))
        if width <= 0 or height <= 0:
            return None
        return x, y, width, height


class DocumentRepository:
    def __init__(self, state: StateStore, company_id: str = "gestion-velora") -> None:
        self.state = state
        self.company_id = company_id

    def reconcile_message(self, message_id: str, attachments: Iterable[Mapping[str, Any]]) -> Dict[str, int]:
        timestamp = now_iso()
        seen: List[str] = []
        inserted = 0
        updated = 0
        with self.state.connect() as connection:
            message = connection.execute("SELECT id FROM messages WHERE id=?", (message_id,)).fetchone()
            if not message:
                raise ValueError("Attachment source message is not in the tenant store")
            for raw in attachments:
                provider_id = str(raw.get("id") or "")
                if not provider_id:
                    continue
                seen.append(provider_id)
                document_id = document_id_for(self.company_id, message_id, provider_id)
                metadata_digest = hashlib.sha256(json.dumps({
                    "name": str(raw.get("name") or ""),
                    "type": str(raw.get("contentType") or ""),
                    "size": int(raw.get("size") or 0),
                }, sort_keys=True).encode("utf-8")).hexdigest()
                # NOTE: when the provider supplies neither an etag nor a modified time,
                # the metadata digest is the only available signal, so replacing a file
                # with a different document of identical name/type/size is not detected
                # and previously extracted facts stand until a fresh preview re-inspects
                # it. Deliberately not "fixed" by randomising this value: that would make
                # every sync look changed and re-wipe reviewed extractions. A real fix
                # needs a content hash captured at download time.
                provider_revision = str(
                    raw.get("@odata.etag") or raw.get("lastModifiedDateTime") or "metadata:{}".format(metadata_digest)
                )[:240]
                metadata_revision = "provider:{}".format(provider_revision)
                existing = connection.execute(
                    "SELECT provider_revision FROM outlook_attachments WHERE company_id=? AND document_id=?",
                    (self.company_id, document_id),
                ).fetchone()
                changed = bool(existing and existing["provider_revision"] != provider_revision)
                connection.execute(
                    """INSERT INTO outlook_attachments(
                    company_id,document_id,message_id,provider_attachment_id,attachment_kind,
                    file_name,reported_content_type,size_bytes,is_inline,content_id,
                    provider_revision,document_revision,reconciliation_status,first_seen_at,last_seen_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(company_id,message_id,provider_attachment_id) DO UPDATE SET
                    attachment_kind=excluded.attachment_kind,file_name=excluded.file_name,
                    reported_content_type=excluded.reported_content_type,size_bytes=excluded.size_bytes,
                    is_inline=excluded.is_inline,content_id=excluded.content_id,
                    provider_revision=excluded.provider_revision,
                    document_revision=CASE
                      WHEN outlook_attachments.provider_revision=excluded.provider_revision
                        AND outlook_attachments.content_sha256!='' THEN outlook_attachments.document_revision
                      ELSE excluded.document_revision END,
                    verified_content_type=CASE
                      WHEN outlook_attachments.provider_revision=excluded.provider_revision
                        THEN outlook_attachments.verified_content_type ELSE '' END,
                    content_sha256=CASE
                      WHEN outlook_attachments.provider_revision=excluded.provider_revision
                        THEN outlook_attachments.content_sha256 ELSE '' END,
                    reconciliation_status=CASE
                      WHEN outlook_attachments.provider_revision=excluded.provider_revision
                        AND outlook_attachments.reconciliation_status='verified' THEN 'verified'
                      ELSE 'observed' END,
                    last_error='',last_seen_at=excluded.last_seen_at""",
                    (
                        self.company_id, document_id, message_id, provider_id, _attachment_kind(raw),
                        _safe_filename(raw.get("name")), str(raw.get("contentType") or "")[:160].lower(),
                        max(0, int(raw.get("size") or 0)), int(bool(raw.get("isInline"))),
                        str(raw.get("contentId") or "")[:500], provider_revision, metadata_revision,
                        "observed", timestamp, timestamp,
                    ),
                )
                if existing:
                    updated += 1
                else:
                    inserted += 1
                if changed:
                    connection.execute(
                        """UPDATE document_extractions SET status='superseded',updated_at=?
                        WHERE company_id=? AND document_id=? AND status!='superseded'""",
                        (timestamp, self.company_id, document_id),
                    )
                    connection.execute(
                        """UPDATE document_facts SET review_status='superseded',updated_at=?
                        WHERE extraction_id IN (SELECT extraction_id FROM document_extractions
                        WHERE company_id=? AND document_id=?)""",
                        (timestamp, self.company_id, document_id),
                    )
            if seen:
                placeholders = ",".join("?" for _ in seen)
                connection.execute(
                    """UPDATE outlook_attachments SET reconciliation_status='missing',last_seen_at=?
                    WHERE company_id=? AND message_id=?
                    AND provider_attachment_id NOT IN ({})""".format(placeholders),
                    (timestamp, self.company_id, message_id, *seen),
                )
            else:
                connection.execute(
                    """UPDATE outlook_attachments SET reconciliation_status='missing',last_seen_at=?
                    WHERE company_id=? AND message_id=?""",
                    (timestamp, self.company_id, message_id),
                )
            connection.execute(
                "UPDATE messages SET has_attachments=? WHERE id=?",
                (int(bool(seen)), message_id),
            )
        return {"observed": len(seen), "inserted": inserted, "updated": updated}

    def record_failure(self, message_id: str, detail: str) -> None:
        with self.state.connect() as connection:
            connection.execute(
                """UPDATE outlook_attachments SET reconciliation_status='failed',last_error=?
                WHERE company_id=? AND message_id=? AND reconciliation_status!='verified'""",
                (redact(detail)[:500], self.company_id, message_id),
            )

    def attachment(self, document_id: str) -> Dict[str, Any]:
        rows = self.state.rows(
            """SELECT a.*,m.subject,m.sender,m.source_folder,m.received_at,m.topic,m.web_link,
            m.task_key,tl.bead_id,tl.dedupe_key
            FROM outlook_attachments a JOIN messages m ON m.id=a.message_id
            LEFT JOIN task_links tl ON tl.dedupe_key=(
                SELECT MIN(dedupe_key) FROM task_links WHERE source_message_id=m.id)
            WHERE a.company_id=? AND a.document_id=?""",
            (self.company_id, document_id),
        )
        if not rows:
            raise ValueError("Document is unavailable in this company workspace")
        return rows[0]

    def list_attachments(self) -> List[Dict[str, Any]]:
        return self.state.rows(
            """SELECT a.*,m.subject,m.sender,m.source_folder,m.received_at,m.topic,m.web_link,
            m.task_key,tl.bead_id,tl.dedupe_key
            FROM outlook_attachments a JOIN messages m ON m.id=a.message_id
            LEFT JOIN task_links tl ON tl.dedupe_key=(
                SELECT MIN(dedupe_key) FROM task_links WHERE source_message_id=m.id)
            WHERE a.company_id=? AND a.is_inline=0 AND a.reconciliation_status!='missing'
            ORDER BY m.received_at DESC,a.file_name""",
            (self.company_id,),
        )

    def mark_inspected(self, document_id: str, content: bytes, content_type: str) -> str:
        digest = hashlib.sha256(content).hexdigest()
        revision = "sha256:{}".format(digest)
        timestamp = now_iso()
        with self.state.connect() as connection:
            prior = connection.execute(
                """SELECT document_revision FROM outlook_attachments
                WHERE company_id=? AND document_id=?""",
                (self.company_id, document_id),
            ).fetchone()
            if not prior:
                raise ValueError("Document is unavailable in this company workspace")
            if prior["document_revision"] != revision:
                connection.execute(
                    """UPDATE document_extractions SET status='superseded',updated_at=?
                    WHERE company_id=? AND document_id=? AND document_revision!=?""",
                    (timestamp, self.company_id, document_id, revision),
                )
                connection.execute(
                    """UPDATE document_facts SET review_status='superseded',updated_at=?
                    WHERE extraction_id IN (SELECT extraction_id FROM document_extractions
                    WHERE company_id=? AND document_id=? AND document_revision!=?)""",
                    (timestamp, self.company_id, document_id, revision),
                )
            connection.execute(
                """UPDATE outlook_attachments SET verified_content_type=?,content_sha256=?,
                document_revision=?,reconciliation_status='verified',last_error='',inspected_at=?
                WHERE company_id=? AND document_id=?""",
                (content_type, digest, revision, timestamp, self.company_id, document_id),
            )
        return revision

    def record_unsupported(self, document_id: str, detail: str) -> None:
        with self.state.connect() as connection:
            connection.execute(
                """UPDATE outlook_attachments SET reconciliation_status='unsupported',last_error=?,inspected_at=?
                WHERE company_id=? AND document_id=?""",
                (redact(detail)[:500], now_iso(), self.company_id, document_id),
            )

    def extraction(self, document_id: str) -> Dict[str, Any]:
        rows = self.state.rows(
            """SELECT * FROM document_extractions WHERE company_id=? AND document_id=?
            AND status!='superseded' ORDER BY extraction_revision DESC LIMIT 1""",
            (self.company_id, document_id),
        )
        if not rows:
            return {"status": "not_started", "facts": []}
        extraction = rows[0]
        facts = self.state.rows(
            """SELECT f.*,(SELECT selected_value FROM document_review_events r
            WHERE r.fact_id=f.fact_id ORDER BY r.reviewed_at DESC LIMIT 1) AS selected_value
            FROM document_facts f WHERE f.extraction_id=? ORDER BY f.page_number,f.field_key,f.fact_id""",
            (extraction["extraction_id"],),
        )
        for fact in facts:
            try:
                fact["bbox"] = json.loads(fact.pop("bbox_json") or "{}")
            except (TypeError, ValueError):
                fact["bbox"] = {}
            if fact.get("selected_value") == "__MAILOPS_NULL__":
                fact["selected_value"] = None
                fact["selected_is_null"] = True
            else:
                fact["selected_is_null"] = False
        return {
            "extraction_id": extraction["extraction_id"],
            "document_revision": extraction["document_revision"],
            "extraction_revision": extraction["extraction_revision"],
            "extractor": extraction["extractor"],
            "model_version": extraction["model_version"],
            "status": extraction["status"],
            "page_count": extraction["page_count"],
            "created_at": extraction["created_at"],
            "facts": facts,
        }

    def save_extraction(
        self,
        document_id: str,
        document_revision: str,
        extractor: str,
        model_version: str,
        page_count: int,
        facts: Sequence[Mapping[str, Any]],
    ) -> Dict[str, Any]:
        timestamp = now_iso()
        extraction_id = "ext_{}".format(uuid.uuid4().hex)
        with self.state.connect() as connection:
            current = connection.execute(
                """SELECT document_revision FROM outlook_attachments
                WHERE company_id=? AND document_id=?""",
                (self.company_id, document_id),
            ).fetchone()
            if not current or current["document_revision"] != document_revision:
                raise ValueError("Document revision changed before extraction could be saved")
            revision = int(connection.execute(
                """SELECT COALESCE(MAX(extraction_revision),0)+1 AS revision
                FROM document_extractions WHERE company_id=? AND document_id=?""",
                (self.company_id, document_id),
            ).fetchone()["revision"])
            connection.execute(
                """UPDATE document_extractions SET status='superseded',updated_at=?
                WHERE company_id=? AND document_id=? AND status!='superseded'""",
                (timestamp, self.company_id, document_id),
            )
            connection.execute(
                """UPDATE document_facts SET review_status='superseded',updated_at=?
                WHERE extraction_id IN (SELECT extraction_id FROM document_extractions
                WHERE company_id=? AND document_id=? AND status='superseded')""",
                (timestamp, self.company_id, document_id),
            )
            connection.execute(
                """INSERT INTO document_extractions(
                extraction_id,company_id,document_id,document_revision,extraction_revision,
                extractor,model_version,status,page_count,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,'proposed',?,?,?)""",
                (
                    extraction_id, self.company_id, document_id, document_revision, revision,
                    extractor, model_version, max(0, int(page_count)), timestamp, timestamp,
                ),
            )
            for fact in facts:
                connection.execute(
                    """INSERT INTO document_facts(
                    fact_id,extraction_id,field_key,proposed_value,normalized_value,confidence,
                    page_number,bbox_json,source_text,sensitivity,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        "fact_{}".format(uuid.uuid4().hex), extraction_id,
                        str(fact["field_key"])[:120], str(fact["proposed_value"])[:1000],
                        str(fact.get("normalized_value") or "")[:1000],
                        min(1.0, max(0.0, float(fact.get("confidence") or 0.0))),
                        int(fact["page_number"]) if fact.get("page_number") else None,
                        json.dumps(fact.get("bbox") or {}, sort_keys=True),
                        str(fact.get("source_text") or "")[:500],
                        str(fact.get("sensitivity") or "normal"), timestamp, timestamp,
                    ),
                )
        return self.extraction(document_id)

    def review_fact(
        self,
        document_id: str,
        fact_id: str,
        decision: str,
        selected_value: str,
        expected_document_revision: str,
        expected_extraction_revision: int,
        reviewer: str,
        selected_is_null: bool = False,
    ) -> Dict[str, Any]:
        if decision not in {"approved", "rejected"}:
            raise ValueError("Review decision must be approved or rejected")
        selected = str(selected_value or "").strip()
        if decision == "approved" and not selected and not selected_is_null:
            raise ValueError("An approved fact needs an exact selected value")
        if len(selected) > 1000:
            raise ValueError("Selected value is too long")
        timestamp = now_iso()
        review_id = "review_{}".format(uuid.uuid4().hex)
        with self.state.connect() as connection:
            row = connection.execute(
                """SELECT f.*,e.company_id,e.document_id,e.document_revision,e.extraction_revision,e.status
                FROM document_facts f JOIN document_extractions e ON e.extraction_id=f.extraction_id
                WHERE f.fact_id=? AND e.company_id=? AND e.document_id=?""",
                (fact_id, self.company_id, document_id),
            ).fetchone()
            if not row:
                raise ValueError("Proposed fact is unavailable in this company workspace")
            if row["status"] == "superseded" or row["review_status"] == "superseded":
                raise ValueError("The extraction was superseded and must be reviewed again")
            if row["document_revision"] != expected_document_revision:
                raise ValueError("Document revision changed; reopen the review before deciding")
            if int(row["extraction_revision"]) != int(expected_extraction_revision):
                raise ValueError("Extraction revision changed; reopen the review before deciding")
            connection.execute(
                """UPDATE document_facts SET review_status=?,reviewed_by=?,reviewed_at=?,updated_at=?
                WHERE fact_id=?""",
                (decision, redact(reviewer)[:160], timestamp, timestamp, fact_id),
            )
            connection.execute(
                """INSERT INTO document_review_events(
                review_id,company_id,document_id,document_revision,extraction_id,
                extraction_revision,fact_id,decision,selected_value,reviewer,reviewed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    review_id, self.company_id, document_id, expected_document_revision,
                    row["extraction_id"], int(expected_extraction_revision), fact_id, decision,
                    "__MAILOPS_NULL__" if selected_is_null else selected,
                    redact(reviewer)[:160], timestamp,
                ),
            )
            remaining = int(connection.execute(
                """SELECT COUNT(*) AS count FROM document_facts
                WHERE extraction_id=? AND review_status='proposed'""",
                (row["extraction_id"],),
            ).fetchone()["count"])
            if remaining == 0:
                connection.execute(
                    "UPDATE document_extractions SET status='reviewed',updated_at=? WHERE extraction_id=?",
                    (timestamp, row["extraction_id"]),
                )
        self.state.record_audit(
            "document.fact.review", "document_fact", fact_id,
            {"status": row["review_status"]},
            {
                "status": decision, "document_id": document_id,
                "document_revision": expected_document_revision,
                "extraction_revision": int(expected_extraction_revision),
                "selected_value_fingerprint": sensitive_fingerprint("null" if selected_is_null else selected),
                "selected_is_null": bool(selected_is_null),
            },
            actor=redact(reviewer)[:160], company_id=self.company_id,
        )
        return self.extraction(document_id)


class AttachmentSyncService:
    def __init__(
        self, state: StateStore, outlook: OutlookClient, company_id: str = "gestion-velora",
    ) -> None:
        self.state = state
        self.outlook = outlook
        self.repository = DocumentRepository(state, company_id)
        self.company_id = company_id

    def sync_messages(self, messages: Iterable[Any], limit_per_message: int = 500) -> Dict[str, Any]:
        results: List[Dict[str, Any]] = []
        failures = 0
        for message in messages:
            if not bool(getattr(message, "has_attachments", False)):
                continue
            try:
                values = self.outlook.list_attachments(str(message.id), limit=limit_per_message)
                result = self.repository.reconcile_message(str(message.id), values)
                results.append({"message_id": str(message.id), **result})
            except Exception as exc:
                failures += 1
                detail = redact(str(exc))
                self.repository.record_failure(str(message.id), detail)
                self.state.record_audit(
                    "outlook.attachments.sync.failed", "message", str(message.id), {},
                    {"error": detail[:500]}, company_id=self.company_id,
                )
        return {
            "messages": len(results),
            "attachments": sum(item["observed"] for item in results),
            "failures": failures,
        }


class DocumentPreviewService:
    def __init__(
        self, state: StateStore, outlook: OutlookClient, company_id: str = "gestion-velora",
        max_bytes: int = MAX_PREVIEW_BYTES,
    ) -> None:
        self.repository = DocumentRepository(state, company_id)
        self.outlook = outlook
        self.state = state
        self.company_id = company_id
        self.max_bytes = max_bytes

    def fetch_verified(
        self, document_id: str, record_failures: bool = True
    ) -> Tuple[Dict[str, Any], bytes, str]:
        """Fetch and validate the bytes without recording an inspection.

        Split out of ``load`` so a derived artefact — a thumbnail — can reuse the
        same size, sniffed-type and reported-vs-actual checks without calling
        ``mark_inspected``. That call rewrites ``document_revision``, and a
        revision change supersedes the extraction and any human-approved facts
        hanging off it; rendering a tile must never do that.
        """
        def reject(reason: str, message: str) -> None:
            if record_failures:
                self.repository.record_unsupported(document_id, reason)
            raise ValueError(message)

        item = self.repository.attachment(document_id)
        if item["attachment_kind"] != "file":
            reject("Only file attachments can be previewed",
                   "This Outlook attachment type cannot be safely previewed")
        if int(item["size_bytes"] or 0) > self.max_bytes:
            reject("Attachment exceeds the preview size limit",
                   "Attachment exceeds the 15 MB preview limit")
        content = self.outlook.get_attachment_content(
            str(item["message_id"]), str(item["provider_attachment_id"]), self.max_bytes,
        )
        if len(content) > self.max_bytes:
            reject("Attachment exceeds the preview size limit",
                   "Attachment exceeds the 15 MB preview limit")
        content_type = sniff_content_type(content)
        if content_type not in PREVIEW_MIME_TYPES:
            reject("Attachment bytes are not an approved preview type",
                   "Preview unavailable: only validated PDF, JPEG, PNG and WebP files are supported")
        reported = str(item["reported_content_type"] or "").split(";", 1)[0].strip().lower()
        if reported and reported not in {content_type, "application/octet-stream", "binary/octet-stream"}:
            reject("Reported and verified MIME types do not match",
                   "Preview blocked because the reported file type does not match its bytes")
        return dict(item), content, content_type

    def load(self, document_id: str) -> PreviewPayload:
        item, content, content_type = self.fetch_verified(document_id)
        revision = self.repository.mark_inspected(document_id, content, content_type)
        self.state.record_audit(
            "document.preview.read", "document", document_id, {},
            {"content_type": content_type, "size_bytes": len(content), "document_revision": revision},
            company_id=self.company_id,
        )
        return PreviewPayload(document_id, _safe_filename(item["file_name"]), content_type, content, revision)


#: Longest edge of a rendered tile thumbnail, in pixels.
THUMBNAIL_EDGE = 320
#: Longest edge of a readable page render in the evidence pane.
PAGE_EDGE = 1600


class DocumentThumbnailService:
    """First-page renders for the document grid, cached on disk.

    The grid shows 50+ documents and the bytes live in Outlook, so rendering on
    every visit would mean a Graph download per tile per page load. Renders are
    therefore cached, keyed by the document revision so a replaced attachment
    invalidates its own thumbnail.

    This is the one place MailOps keeps a picture of a document on disk. It is a
    deliberate trade for a usable grid: the render is low-resolution, the cache
    is 0700/0600, and it is derived from the same bytes whose extracted text and
    source excerpts the database already stores. Full-fidelity bytes are still
    never persisted — only the ticketed preview stream shows those.
    """

    def __init__(
        self, preview: DocumentPreviewService, cache_directory: str,
        edge: int = THUMBNAIL_EDGE,
    ) -> None:
        self.preview = preview
        self.directory = Path(cache_directory)
        self.edge = edge
        self.pdftoppm = shutil.which("pdftoppm") or (
            "/opt/homebrew/bin/pdftoppm" if os.path.isfile("/opt/homebrew/bin/pdftoppm") else ""
        )
        self.pdfinfo = shutil.which("pdfinfo") or (
            "/opt/homebrew/bin/pdfinfo" if os.path.isfile("/opt/homebrew/bin/pdfinfo") else ""
        )
        self.sips = shutil.which("sips") or ("/usr/bin/sips" if os.path.isfile("/usr/bin/sips") else "")

    def status(self) -> Dict[str, Any]:
        return {
            "pdf": bool(self.pdftoppm), "image": bool(self.sips),
            "page_count": bool(self.pdfinfo), "cache": str(self.directory),
        }

    # -- readable page renders --------------------------------------------

    def page(self, document_id: str, number: int) -> Tuple[bytes, int]:
        """One page of a PDF as a PNG, with the document's total page count.

        The browser's own PDF viewer will not display these documents inside the
        evidence pane — it loads and then paints nothing — while pdftoppm reads
        the very same bytes without complaint. Rendering server-side sidesteps
        the plugin entirely, works in any browser, and has a second payoff: a
        page image can carry the bbox highlight that proves where a fact came
        from, which an opaque PDF plugin never could.
        """
        number = max(1, int(number or 1))
        item = self.preview.repository.attachment(document_id)
        revision = str(item["document_revision"] or item["provider_revision"] or "")
        image_path = self._cache_path(document_id, "{}#page{}#{}".format(revision, number, PAGE_EDGE))
        count_path = self._cache_path(document_id, "{}#pages".format(revision)).with_suffix(".txt")
        if image_path.is_file() and count_path.is_file():
            try:
                return image_path.read_bytes(), int(count_path.read_text().strip() or 1)
            except ValueError:
                pass
        _item, content, content_type = self.preview.fetch_verified(document_id, record_failures=False)
        if content_type != "application/pdf":
            raise ValueError("Page rendering only applies to PDF documents")
        total = self._page_count(content)
        number = min(number, total) if total else number
        image_path = self._cache_path(document_id, "{}#page{}#{}".format(revision, number, PAGE_EDGE))
        rendered = self._render_pdf(content, edge=PAGE_EDGE, page=number)
        if not rendered:
            raise ValueError("This page could not be rendered locally")
        self._write(image_path, rendered)
        self._write(count_path, str(total).encode("ascii"))
        return rendered, total

    def _page_count(self, content: bytes) -> int:
        if not self.pdfinfo:
            return 0
        with tempfile.TemporaryDirectory(prefix="mailops-pages-") as directory:
            os.chmod(directory, 0o700)
            source = Path(directory) / "source.pdf"
            source.write_bytes(content)
            try:
                process = subprocess.run(
                    [self.pdfinfo, str(source)], capture_output=True, check=False,
                    timeout=30, text=True,
                )
            except subprocess.TimeoutExpired:
                return 0
        if process.returncode:
            return 0
        for line in (process.stdout or "").splitlines():
            if line.lower().startswith("pages:"):
                try:
                    return int(line.split(":", 1)[1].strip())
                except ValueError:
                    return 0
        return 0

    def _write(self, path: Path, payload: bytes) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        temporary = path.with_name(path.name + ".part")
        temporary.write_bytes(payload)
        os.chmod(temporary, 0o600)
        temporary.replace(path)

    def _cache_path(self, document_id: str, revision: str) -> Path:
        # The document id is provider-controlled, so it never touches the path:
        # the name is a digest of id and revision, which is both traversal-proof
        # and self-invalidating when the attachment is replaced.
        digest = hashlib.sha256("{}\x00{}".format(document_id, revision).encode("utf-8")).hexdigest()
        return self.directory / "{}.png".format(digest[:32])

    def thumbnail(self, document_id: str) -> bytes:
        item = self.preview.repository.attachment(document_id)
        revision = str(item["document_revision"] or item["provider_revision"] or "")
        path = self._cache_path(document_id, revision)
        if path.is_file():
            return path.read_bytes()
        # record_failures stays off: an unrenderable tile must not push the
        # attachment into an "unsupported" state that the review queue reacts to.
        _item, content, content_type = self.preview.fetch_verified(document_id, record_failures=False)
        rendered = self._render(content, content_type)
        if not rendered:
            raise ValueError("No local renderer is available for this file type")
        self._write(path, rendered)
        self.preview.state.record_audit(
            "document.thumbnail.render", "document", document_id, {},
            {"content_type": content_type, "bytes": len(rendered), "document_revision": revision},
            company_id=self.preview.company_id,
        )
        return rendered

    def _render(self, content: bytes, content_type: str) -> bytes:
        if content_type == "application/pdf":
            return self._render_pdf(content)
        return self._render_image(content)

    def _render_pdf(self, content: bytes, edge: int = 0, page: int = 1) -> bytes:
        if not self.pdftoppm:
            return b""
        with tempfile.TemporaryDirectory(prefix="mailops-thumb-") as directory:
            os.chmod(directory, 0o700)
            source = Path(directory) / "source.pdf"
            source.write_bytes(content)
            try:
                process = subprocess.run(
                    [self.pdftoppm, "-png", "-f", str(page), "-l", str(page),
                     "-scale-to", str(edge or self.edge), str(source), str(Path(directory) / "page")],
                    capture_output=True, check=False, timeout=60,
                )
            except subprocess.TimeoutExpired:
                return b""
            if process.returncode:
                return b""
            pages = sorted(Path(directory).glob("page-*.png"))
            return pages[0].read_bytes() if pages else b""

    def _render_image(self, content: bytes) -> bytes:
        if not self.sips:
            return b""
        with tempfile.TemporaryDirectory(prefix="mailops-thumb-") as directory:
            os.chmod(directory, 0o700)
            source = Path(directory) / "source"
            source.write_bytes(content)
            target = Path(directory) / "thumb.png"
            try:
                process = subprocess.run(
                    [self.sips, "-Z", str(self.edge), "-s", "format", "png",
                     str(source), "--out", str(target)],
                    capture_output=True, check=False, timeout=30,
                )
            except subprocess.TimeoutExpired:
                return b""
            if process.returncode or not target.is_file():
                return b""
            return target.read_bytes()


class LocalDocumentExtractor:
    PATTERNS: Sequence[Tuple[str, re.Pattern[str], float, str]] = (
        (
            "invoice_number",
            re.compile(r"(?:invoice|facture)\s*(?:no|n[o°.]|#|number|num(?:é|e)ro)?\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-/]{2,})", re.I),
            0.94,
            "financial",
        ),
        (
            "unit",
            re.compile(r"(?:unit|unité|apt|appartement|suite)\s*(?:no|n[o°.]|#)?\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-]{0,11})", re.I),
            0.90,
            "identity",
        ),
        (
            "amount",
            # The cents group must stay optional and thousands groups must be matched
            # whole: requiring a trailing [,.]\d{2} truncated "12,000" to "12,00" and
            # missed a whole-dollar "500" entirely.
            re.compile(
                r"(?:total|montant|amount|balance|solde)\s*[:\-]?\s*"
                r"((?:CAD|USD)?\s*\$?\s*(?:\d{1,3}(?:[ ,.]\d{3})+|\d+)(?:[,.]\d{2})?\s*\$?)",
                re.I,
            ),
            0.86,
            "financial",
        ),
        (
            "due_date",
            re.compile(r"(?:due date|payment due|échéance|date limite)\s*[:\-]?\s*([0-9]{1,4}[\-/][0-9]{1,2}[\-/][0-9]{1,4})", re.I),
            0.84,
            "commitment",
        ),
    )

    def __init__(
        self,
        frankenocr: Optional[FrankenOCRAdapter] = None,
        vision_ocr: Optional[OllamaOCRAdapter] = None,
    ) -> None:
        self.pdftotext = shutil.which("pdftotext") or (
            "/opt/homebrew/bin/pdftotext" if os.path.isfile("/opt/homebrew/bin/pdftotext") else ""
        )
        self.tesseract = shutil.which("tesseract") or (
            "/opt/homebrew/bin/tesseract" if os.path.isfile("/opt/homebrew/bin/tesseract") else ""
        )
        self.pdftoppm = shutil.which("pdftoppm") or (
            "/opt/homebrew/bin/pdftoppm" if os.path.isfile("/opt/homebrew/bin/pdftoppm") else ""
        )
        self.frankenocr = frankenocr or FrankenOCRAdapter()
        self.vision_ocr = vision_ocr or OllamaOCRAdapter()

    def status(self) -> Dict[str, Any]:
        return {
            "pdf_text": bool(self.pdftotext),
            "image_ocr": bool(self.tesseract),
            "pdf_raster": bool(self.pdftoppm),
            "frankenocr": self.frankenocr.status(),
            "vision_ocr": self.vision_ocr.status(),
        }

    def extract(self, payload: PreviewPayload) -> Tuple[str, str, int, List[Dict[str, Any]]]:
        primary_error = ""
        # pdftotext emits a <page> element per page even when a scan carries no
        # text layer, so the failed text pass still tells us how long the document
        # really is. Keeping it makes the vision lane's rasterization cap visible:
        # a 40-page scan reports 40 pages with facts only for the first ten.
        document_pages = 0
        try:
            if payload.content_type == "application/pdf":
                words, pages = self._pdf_words(payload.content)
                document_pages = pages
                engine = "pdftotext-bbox"
                version = self._binary_version(self.pdftotext)
            elif payload.content_type.startswith("image/"):
                words, pages = self._image_words(payload.content)
                engine = "tesseract-tsv"
                version = self._binary_version(self.tesseract)
            else:
                raise ValueError("No local extractor is available for this file type")
            if words:
                return engine, version, pages, self._facts(words)
            primary_error = "No machine-readable text was found"
        except ValueError as exc:
            primary_error = str(exc)
        if self.frankenocr.status()["available"]:
            engine, version, pages, words = self.frankenocr.extract(payload)
            return engine, version, pages, self._facts(words)
        # Last lane: a local vision model reads what the coordinate extractors cannot.
        # Scanned PDFs are rasterized page by page so they can take this lane too.
        if self.vision_ocr.status()["available"]:
            if payload.content_type == "application/pdf":
                engine, version, pages, words = self._vision_pdf(payload, document_pages)
            else:
                engine, version, pages, words = self.vision_ocr.extract(payload)
            return engine, version, pages, self._facts(words)
        raise ValueError(
            "{}; no OCR fallback is available, so the document remains for manual review".format(
                primary_error or "Local extraction failed"
            )
        )

    #: Rasterized-page cap for the vision lane. A bounded sweep keeps a hostile or
    #: enormous scan from pinning the machine; pages beyond the cap stay unread and
    #: the truncation is visible in the returned page count.
    VISION_PDF_MAX_PAGES = 10

    def _vision_pdf(
        self, payload: PreviewPayload, document_pages: int = 0
    ) -> Tuple[str, str, int, List[WordBox]]:
        """Rasterize a scanned PDF and run each page through the vision lane.

        ``document_pages`` is the document's real length, taken from the text pass
        that found nothing. It is reported as the page count so a truncated sweep
        is distinguishable from a document that genuinely ends at the cap.
        """
        if not self.pdftoppm:
            raise ValueError("Local PDF rasterization is not installed")
        page_images = self._pdf_page_images(payload.content, self.VISION_PDF_MAX_PAGES)
        if not page_images:
            raise ValueError("Local PDF rasterization produced no pages")
        words: List[WordBox] = []
        engine = "unlimited-ocr-ollama"
        version = self.vision_ocr.model
        for page_number, image in enumerate(page_images, start=1):
            page_payload = PreviewPayload(
                payload.document_id, "{}-page{}.png".format(payload.file_name, page_number),
                "image/png", image, payload.document_revision,
            )
            try:
                page_engine, version, _, page_words = self.vision_ocr.extract(page_payload)
            except ValueError:
                continue
            if page_engine.endswith("-text"):
                engine = page_engine
            words.extend(
                WordBox(page_number, word.text, word.x, word.y, word.width, word.height)
                for word in page_words
            )
        if not words:
            raise ValueError("Local vision OCR found no readable text in the PDF")
        return engine, version, max(document_pages, len(page_images)), words

    def _pdf_page_images(self, content: bytes, max_pages: int) -> List[bytes]:
        with tempfile.TemporaryDirectory(prefix="mailops-raster-") as directory:
            os.chmod(directory, 0o700)
            source = Path(directory) / "source.pdf"
            source.write_bytes(content)
            try:
                process = subprocess.run(
                    [
                        self.pdftoppm, "-png", "-r", "150",
                        "-f", "1", "-l", str(max_pages),
                        str(source), str(Path(directory) / "page"),
                    ],
                    capture_output=True, check=False, timeout=120,
                )
            except subprocess.TimeoutExpired as exc:
                raise ValueError("Local PDF rasterization failed") from exc
            if process.returncode:
                raise ValueError("Local PDF rasterization failed")
            return [
                path.read_bytes()
                for path in sorted(Path(directory).glob("page-*.png"))
            ]

    @staticmethod
    def _binary_version(path: str) -> str:
        if not path:
            return "unavailable"
        try:
            process = subprocess.run(
                [path, "-v"], capture_output=True, text=True, check=False, timeout=5,
            )
            return redact((process.stderr or process.stdout).splitlines()[0])[:120]
        except Exception:
            return "local"

    def _pdf_words(self, content: bytes) -> Tuple[List[WordBox], int]:
        if not self.pdftotext:
            raise ValueError("Local PDF text extraction is not installed")
        try:
            process = subprocess.run(
                [self.pdftotext, "-bbox", "-", "-"], input=content, capture_output=True,
                check=False, timeout=45,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("Local PDF text extraction failed") from exc
        if process.returncode:
            raise ValueError("Local PDF text extraction failed")
        try:
            root = ET.fromstring(process.stdout)
        except ET.ParseError as exc:
            raise ValueError("Local PDF text extraction returned invalid layout data") from exc
        words: List[WordBox] = []
        pages = list(root.iterfind(".//{*}page"))
        for page_number, page in enumerate(pages, start=1):
            page_width = max(1.0, float(page.attrib.get("width") or 1))
            page_height = max(1.0, float(page.attrib.get("height") or 1))
            for word in page.iterfind(".//{*}word"):
                text = "".join(word.itertext()).strip()
                if not text:
                    continue
                x_min = float(word.attrib.get("xMin") or 0)
                y_min = float(word.attrib.get("yMin") or 0)
                x_max = float(word.attrib.get("xMax") or x_min)
                y_max = float(word.attrib.get("yMax") or y_min)
                words.append(WordBox(
                    page_number, text, x_min / page_width, y_min / page_height,
                    max(0.0, x_max - x_min) / page_width,
                    max(0.0, y_max - y_min) / page_height,
                ))
        return words, len(pages)

    def _image_words(self, content: bytes) -> Tuple[List[WordBox], int]:
        if not self.tesseract:
            raise ValueError("Local image OCR is not installed")
        try:
            process = subprocess.run(
                [self.tesseract, "stdin", "stdout", "-l", "eng", "tsv"], input=content,
                capture_output=True, check=False, timeout=60,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("Local image OCR failed") from exc
        if process.returncode:
            raise ValueError("Local image OCR failed")
        lines = process.stdout.decode("utf-8", errors="replace").splitlines()
        if not lines:
            return [], 1
        rows = [line.split("\t") for line in lines[1:] if line.strip()]

        def _extent(near: int, size: int) -> int:
            # A single malformed geometry field must skip its row, exactly as the word
            # loop below does, rather than abort the whole document extraction.
            values = []
            for row in rows:
                if len(row) < 12:
                    continue
                try:
                    values.append(int(row[near]) + int(row[size]))
                except (TypeError, ValueError):
                    continue
            return max(values or [1])

        width = _extent(6, 8)
        height = _extent(7, 9)
        words: List[WordBox] = []
        for row in rows:
            if len(row) < 12 or not row[11].strip():
                continue
            try:
                confidence = float(row[10])
                if confidence < 0:
                    continue
                words.append(WordBox(
                    int(row[1] or 1), row[11].strip(), int(row[6]) / width,
                    int(row[7]) / height, int(row[8]) / width, int(row[9]) / height,
                ))
            except (TypeError, ValueError):
                continue
        return words, max([word.page for word in words] or [1])

    def _facts(self, words: Sequence[WordBox]) -> List[Dict[str, Any]]:
        facts: List[Dict[str, Any]] = []
        seen = set()
        pages = sorted({word.page for word in words})
        for page_number in pages:
            page_words = [word for word in words if word.page == page_number]
            text_parts: List[str] = []
            spans: List[Tuple[int, int, WordBox]] = []
            cursor = 0
            for word in page_words:
                if text_parts:
                    cursor += 1
                start = cursor
                text_parts.append(word.text)
                cursor += len(word.text)
                spans.append((start, cursor, word))
            page_text = " ".join(text_parts)
            for field_key, pattern, confidence, sensitivity in self.PATTERNS:
                for match in pattern.finditer(page_text):
                    value = match.group(1).strip(" :;,.\t\n")
                    if field_key in {"invoice_number", "unit"} and not re.search(r"\d", value):
                        continue
                    key = (field_key, value.lower())
                    if not value or key in seen:
                        continue
                    seen.add(key)
                    matched = [word for start, end, word in spans if end >= match.start(1) and start <= match.end(1)]
                    if not matched:
                        matched = [word for start, end, word in spans if end >= match.start() and start <= match.end()]
                    x = min([word.x for word in matched] or [0.0])
                    y = min([word.y for word in matched] or [0.0])
                    x2 = max([word.x + word.width for word in matched] or [0.0])
                    y2 = max([word.y + word.height for word in matched] or [0.0])
                    # A lane with no geometry (a vision model returning prose) must not
                    # be given a 0,0,0,0 box: that reads as "top-left corner" rather
                    # than "no provenance". Emit no box and mark the fact uncitable.
                    citable = any(
                        word.width > 0.0 or word.height > 0.0 for word in matched
                    )
                    facts.append({
                        "field_key": field_key,
                        "proposed_value": value,
                        "normalized_value": value,
                        "confidence": confidence,
                        "page_number": page_number,
                        "bbox": {
                            "x": round(max(0.0, min(1.0, x)), 6),
                            "y": round(max(0.0, min(1.0, y)), 6),
                            "width": round(max(0.0, min(1.0 - x, x2 - x)), 6),
                            "height": round(max(0.0, min(1.0 - y, y2 - y)), 6),
                        } if citable else {},
                        "citable": citable,
                        "source_text": redact(match.group(0))[:500],
                        "sensitivity": sensitivity,
                    })
        return facts


class DocumentExtractionService:
    def __init__(
        self, state: StateStore, outlook: OutlookClient, company_id: str = "gestion-velora",
    ) -> None:
        self.state = state
        self.company_id = company_id
        self.repository = DocumentRepository(state, company_id)
        self.preview = DocumentPreviewService(state, outlook, company_id)
        self.extractor = LocalDocumentExtractor(vision_ocr=self._vision_ocr())

    def _vision_ocr(self) -> OllamaOCRAdapter:
        """Build the optional vision-OCR lane from this company's settings.

        Off unless ``document_ocr_model`` is set, matching how the retrieval lane
        opts into local embeddings.
        """
        rows = self.state.rows(
            "SELECT settings_json FROM companies WHERE company_id=?", (self.company_id,)
        )
        settings = json.loads(rows[0]["settings_json"] or "{}") if rows else {}
        try:
            return OllamaOCRAdapter(
                model=str(settings.get("document_ocr_model") or ""),
                endpoint=str(settings.get("document_ocr_endpoint") or "http://127.0.0.1:11434"),
            )
        except ValueError:
            # A non-loopback endpoint is a configuration error, not a reason to fail
            # every extraction: fall back to the coordinate lanes with OCR disabled.
            return OllamaOCRAdapter()

    def status(self) -> Dict[str, Any]:
        return self.extractor.status()

    def extract(self, document_id: str) -> Dict[str, Any]:
        payload = self.preview.load(document_id)
        engine, version, page_count, facts = self.extractor.extract(payload)
        result = self.repository.save_extraction(
            document_id, payload.document_revision, engine, version, page_count, facts,
        )
        self.state.record_audit(
            "document.extraction.propose", "document", document_id, {},
            {
                "document_revision": payload.document_revision,
                "extraction_revision": result["extraction_revision"],
                "extractor": engine, "fact_count": len(facts),
            },
            company_id=self.company_id,
        )
        return result
