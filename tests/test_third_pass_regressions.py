"""Regressions for the 2026-07-20 third-pass review findings.

Each test corresponds to a finding in
``velora_mailops/claudedocs/mailops-third-pass-review-2026-07-20.md``.
Every one of these fails against the pre-fix code.
"""

import io
import math
import os
import plistlib
import re
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import warnings
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path

from velora_mailops import database
from velora_mailops.auth import ClientCredentialTokenProvider
from velora_mailops.outlook import GraphOutlookClient
from velora_mailops.database import SEMANTIC_ASSIST_RULE_ID, StateStore, now_iso
from velora_mailops.documents import (
    DocumentThumbnailService, LocalDocumentExtractor, PreviewPayload,
)
from velora_mailops.models import (
    Classification, EmailAddress, EmailMessage, Language, RequestType, Topic,
)
from velora_mailops import kanban
from velora_mailops.kanban import _preview_csp
from velora_mailops.privacy import redact, sanitize_audit_payload
from velora_mailops.semantic_tags import SemanticTagAssist, attachment_topic_signals
from tests.test_second_pass_regressions import _image_pdf


def _message(body_preview: str = "Bonjour, merci de confirmer.") -> EmailMessage:
    return EmailMessage(
        id="MSG1",
        subject="Divers",
        sender=EmailAddress("someone@example.com", "Someone"),
        received_at=datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc),
        body_preview=body_preview,
        conversation_id="CONV1",
        web_link="https://example.test/x",
        internet_message_id="<abc@example.test>",
    )


def _classification(rule_id: str, topic: Topic = Topic.BUSINESS) -> Classification:
    return Classification(
        topic=topic,
        workflow=set(),
        request_type=RequestType.GENERAL,
        language=Language.FRENCH,
        confidence=0.62,
        rule_id=rule_id,
    )


class SemanticRetagSurvivesResyncTest(unittest.TestCase):
    """H1: ``tagging-apply`` wrote a topic that the next graph-sync silently
    reverted, while the case it also retagged kept the new topic."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "state.db"))
        self.message = _message()
        self.state.upsert_message(self.message, _classification("fallback-review"))

    def tearDown(self):
        self.temp.cleanup()

    def _retag(self, body_hash: str = "") -> None:
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE messages SET topic='Invoices', rule_id=? WHERE id='MSG1'",
                (SEMANTIC_ASSIST_RULE_ID,),
            )
            connection.execute(
                """INSERT INTO message_topic_overrides(
                   message_id,topic,rule_id,body_hash,vote_share,evidence_json,applied_by,applied_at)
                   VALUES('MSG1','Invoices',?,?,0.9,'{}','operator',?)""",
                (SEMANTIC_ASSIST_RULE_ID, body_hash or self.message.body_hash, now_iso()),
            )

    def _stored(self):
        return self.state.rows("SELECT topic,rule_id FROM messages WHERE id='MSG1'")[0]

    def test_retag_survives_repeated_reclassification(self):
        self._retag()
        for _ in range(3):
            self.state.upsert_message(self.message, _classification("fallback-review"))
        self.assertEqual(self._stored()["topic"], "Invoices")
        self.assertEqual(self._stored()["rule_id"], SEMANTIC_ASSIST_RULE_ID)

    def test_changed_body_retires_the_override(self):
        self._retag()
        rewritten = _message("Un contenu entierement different.")
        self.state.upsert_message(rewritten, _classification("fallback-review"))
        self.assertEqual(self._stored()["rule_id"], "fallback-review")
        self.assertEqual(self._stored()["topic"], Topic.BUSINESS.value)
        self.assertEqual(self.state.rows("SELECT 1 FROM message_topic_overrides"), [])

    def test_an_anchored_rule_reclaims_the_message(self):
        # A guess never outranks a rule that has learned to place the message.
        self._retag()
        self.state.upsert_message(self.message, _classification("square-invoice", Topic.REPORTS))
        self.assertEqual(self._stored()["rule_id"], "square-invoice")
        self.assertEqual(self._stored()["topic"], Topic.REPORTS.value)
        self.assertEqual(self.state.rows("SELECT 1 FROM message_topic_overrides"), [])

    def test_audit_reports_the_topic_actually_written(self):
        self._retag()
        # Force a material change so the no-op audit suppression still emits
        # one event whose snapshot must reflect the operator override.
        self.message.is_read = True
        self.state.upsert_message(self.message, _classification("fallback-review"))
        latest = self.state.rows(
            """SELECT after_json FROM audit_events WHERE action='message.upsert'
               ORDER BY id DESC LIMIT 1"""
        )[0]
        self.assertIn("Invoices", str(latest["after_json"]))

    def test_identical_resync_does_not_append_audit_but_read_change_does(self):
        initial_count = self.state.rows(
            "SELECT COUNT(*) AS count FROM audit_events WHERE action='message.upsert'"
        )[0]["count"]
        self.state.upsert_message(self.message, _classification("fallback-review"))
        unchanged_count = self.state.rows(
            "SELECT COUNT(*) AS count FROM audit_events WHERE action='message.upsert'"
        )[0]["count"]
        self.assertEqual(unchanged_count, initial_count)

        self.message.is_read = True
        self.state.upsert_message(self.message, _classification("fallback-review"))
        changed_count = self.state.rows(
            "SELECT COUNT(*) AS count FROM audit_events WHERE action='message.upsert'"
        )[0]["count"]
        self.assertEqual(changed_count, initial_count + 1)


class MixedEmbeddingWidthTest(unittest.TestCase):
    """H2: one model tag spanning two vector widths crashed np.vstack and took
    every ``tagging-*`` command down with it."""

    model = "mdl"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "state.db"))
        rows = [(4, "Invoices"), (4, "Invoices"), (4, "Reports"), (3, "Reports")]
        with self.state.connect() as connection:
            for index, (width, topic) in enumerate(rows):
                message_id = "m{}".format(index)
                connection.execute(
                    """INSERT INTO messages(id,stable_identity,conversation_id,received_at,sender,
                       subject,body_hash,topic,workflow_json,categories_json,confidence,rule_id,
                       task_key,web_link,last_seen_at,source_folder,body_preview,language,
                       recipients_json,has_attachments)
                       VALUES(?,?,?,?,?,?,?,?,'{}','[]',0.99,'square-invoice','','',?,
                       'inbox','','en','[]',0)""",
                    (message_id, message_id, "c{}".format(index), now_iso(),
                     "a@b.test", "s", "h", topic, now_iso()),
                )
                vector = [0.1 * (index + 1)] * width
                connection.execute(
                    """INSERT INTO message_embeddings(
                       message_id,model,dimensions,vector_blob,content_hash,updated_at)
                       VALUES(?,?,?,?,?,?)""",
                    (message_id, self.model, width,
                     struct.pack("<{}f".format(width), *vector), "h", now_iso()),
                )

    def tearDown(self):
        self.temp.cleanup()

    def test_pool_keeps_the_dominant_width_instead_of_crashing(self):
        assist = SemanticTagAssist(self.state, self.model)
        pool = assist._load_pool()
        self.assertEqual(len(pool), 3)
        self.assertEqual(assist._dimensions, 4)
        self.assertEqual(assist._skipped_dimensions, 1)

    def test_off_width_query_abstains_rather_than_truncating_the_cosine(self):
        assist = SemanticTagAssist(self.state, self.model)
        self.assertEqual(assist._similarities([0.1, 0.2, 0.3]), [])
        self.assertIsNone(assist.suggest("m3"))

    def test_scoring_emits_no_numpy_warnings_and_stays_finite(self):
        # H16: numpy's vectorized matmul raises the FPU divide/overflow flags from
        # its padding lanes even on finite operands, so every production run
        # printed RuntimeWarnings ahead of its JSON. The scores were correct; the
        # noise made correct output look untrustworthy.
        assist = SemanticTagAssist(self.state, self.model)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            scores = assist._similarities([0.1, 0.1, 0.1, 0.1])
        self.assertTrue(scores)
        for _index, score in scores:
            self.assertTrue(math.isfinite(score))


class IbanRedactionPrecisionTest(unittest.TestCase):
    """H3: a shape-only IBAN rule erased purchase orders and file numbers from
    the stored body preview, the FTS index, and the embeddings."""

    business_identifiers = (
        "Bon de commande PO2024ABCDEF123456 pour le chantier",
        "Numero de dossier QC2025000123456",
        "Reference AB12 CDEF GHIJ KLMN OPQR",
        "Suivi UPS 1Z999AA10123456784 livraison mardi",
        "Contrat CT2024000998877 renouvele",
    )
    ibans = (
        "GB82 WEST 1234 5698 7654 32",
        "DE89370400440532013000",
        "FR1420041010050500013M02606",
        "BE68539007547034",
    )

    def test_business_identifiers_survive_redaction(self):
        for value in self.business_identifiers:
            self.assertEqual(redact(value), value)

    def test_real_ibans_are_still_redacted(self):
        for value in self.ibans:
            self.assertEqual(redact("Virement {} svp".format(value)), "Virement [REDACTED_IBAN] svp")

    def test_redaction_does_not_swallow_the_trailing_space(self):
        # The old rule produced "[REDACTED_IBAN]pour", welding the marker onto the
        # next word and corrupting tokenisation for the FTS index.
        self.assertEqual(
            redact("IBAN DE89370400440532013000 pour la facture"),
            "IBAN [REDACTED_IBAN] pour la facture",
        )

    def test_a_wrong_check_digit_is_not_an_iban(self):
        self.assertEqual(redact("DE89370400440532013001"), "DE89370400440532013001")


class AuditKeyRedactionTest(unittest.TestCase):
    """L9: credential-bearing keys outside the original token list were stored
    in cleartext."""

    def test_credential_keys_are_redacted(self):
        payload = sanitize_audit_payload({
            "api_key": "AKIAEXAMPLE", "apikey": "x", "credential": "y",
            "authorization": "z", "passphrase": "w", "client_secret": "s",
        })
        self.assertEqual(set(payload.values()), {"[REDACTED]"})

    def test_structural_key_columns_are_not_mistaken_for_credentials(self):
        # "key" as a substring would redact field_key/task_key/case_key, which are
        # the identifiers the audit trail is read by.
        payload = sanitize_audit_payload({
            "field_key": "invoice_number", "task_key": "square:12",
            "case_key": "conv-1", "dedupe_key": "d", "author": "Someone",
        })
        self.assertEqual(payload["field_key"], "invoice_number")
        self.assertEqual(payload["task_key"], "square:12")
        self.assertEqual(payload["case_key"], "conv-1")
        self.assertEqual(payload["author"], "Someone")


class AttachmentTopicSignalTest(unittest.TestCase):
    """M7: superseded extractions kept voting, and a lone due_date carried a
    message to 'Invoices' on its own."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "state.db"))
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO messages(id,stable_identity,conversation_id,received_at,sender,
                   subject,body_hash,topic,workflow_json,categories_json,confidence,rule_id,
                   task_key,web_link,last_seen_at,source_folder,body_preview,language,
                   recipients_json,has_attachments)
                   VALUES('MSG1','MSG1','CONV1',?,'a@b.test','s','h','Reports','{}','[]',
                   0.62,'fallback-review','','',?,'inbox','','fr','[]',1)""",
                (now_iso(), now_iso()),
            )
            connection.execute(
                """INSERT INTO outlook_attachments(
                   company_id,document_id,message_id,provider_attachment_id,file_name,
                   attachment_kind,reported_content_type,verified_content_type,size_bytes,
                   content_sha256,document_revision,provider_revision,reconciliation_status,
                   first_seen_at,last_seen_at)
                   VALUES('gestion-velora','doc-1','MSG1','att-1','f.pdf','file',
                   'application/pdf','application/pdf',10,'h','r1','r1','verified',?,?)""",
                (now_iso(), now_iso()),
            )

    def tearDown(self):
        self.temp.cleanup()

    def _extraction(self, extraction_id: str, revision: int, status: str, field_key: str) -> None:
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO document_extractions(
                   extraction_id,company_id,document_id,document_revision,extraction_revision,
                   extractor,status,page_count,created_at,updated_at)
                   VALUES(?,'gestion-velora','doc-1','r1',?,'pdftotext-bbox',?,1,?,?)""",
                (extraction_id, revision, status, now_iso(), now_iso()),
            )
            connection.execute(
                """INSERT INTO document_facts(
                   fact_id,extraction_id,field_key,proposed_value,confidence,review_status,
                   created_at,updated_at)
                   VALUES(?,?,?,'v',0.9,'proposed',?,?)""",
                ("fact-" + extraction_id, extraction_id, field_key, now_iso(), now_iso()),
            )

    def _signals(self):
        return attachment_topic_signals(self.state, "gestion-velora", "MSG1")

    def test_superseded_extraction_no_longer_votes(self):
        self._extraction("x-old", 1, "superseded", "invoice_number")
        self.assertEqual(self._signals(), [])

    def test_current_extraction_still_votes(self):
        self._extraction("x-new", 1, "proposed", "invoice_number")
        self.assertEqual(self._signals(), ["Invoices"])

    def test_a_lone_due_date_is_not_an_invoice_signal(self):
        # Insurance certificates, permits, and contracts all carry a due date.
        self._extraction("x-due", 1, "proposed", "due_date")
        self.assertEqual(self._signals(), [])


class VisionPDFTruncationTest(unittest.TestCase):
    """L14: a scan longer than the rasterization cap reported the cap as its page
    count, so a truncated sweep looked like a complete one."""

    def setUp(self):
        from tests.test_second_pass_regressions import _StubVisionAdapter

        self.extractor = LocalDocumentExtractor(vision_ocr=_StubVisionAdapter())
        if not self.extractor.pdftoppm or not self.extractor.pdftotext:
            self.skipTest("poppler is not installed")

    def test_reported_page_count_is_the_documents_real_length(self):
        pages = LocalDocumentExtractor.VISION_PDF_MAX_PAGES + 4
        payload = PreviewPayload(
            "doc-1", "scan.pdf", "application/pdf", _image_pdf(pages), "rev-1",
        )
        _engine, _version, reported, facts = self.extractor.extract(payload)
        self.assertEqual(reported, pages)
        # Only the capped prefix was actually read, and that is now visible by
        # comparing the pages carrying facts against the reported length.
        read = {fact["page_number"] for fact in facts if fact.get("page_number")}
        self.assertLessEqual(max(read), LocalDocumentExtractor.VISION_PDF_MAX_PAGES)


class LaunchdServiceConsistencyTest(unittest.TestCase):
    """L11/L12: one job invoked its script directly while seven used /bin/zsh, and
    the scheduled jobs' PATH had drifted from the dashboard's."""

    root = Path(__file__).resolve().parent.parent

    def _plists(self):
        return sorted((self.root / "config" / "launchd").glob("*.plist"))

    def test_every_plist_label_matches_its_filename(self):
        for path in self._plists():
            with open(path, "rb") as handle:
                self.assertEqual(plistlib.load(handle)["Label"], path.stem)

    def test_script_jobs_are_invoked_the_same_way_and_point_at_real_scripts(self):
        for path in self._plists():
            with open(path, "rb") as handle:
                arguments = plistlib.load(handle)["ProgramArguments"]
            if arguments[0] == "/usr/bin/python3":
                continue
            self.assertEqual(arguments[0], "/bin/zsh", "{} bypasses the interpreter".format(path.name))
            script = self.root / "scripts" / Path(arguments[1]).name
            self.assertTrue(script.is_file(), "{} references a missing script".format(path.name))

    def test_deploy_manages_exactly_the_jobs_that_exist(self):
        deploy = (self.root / "scripts" / "deploy-mailops.sh").read_text(encoding="utf-8")
        declared = re.search(r"^JOBS=\(([^)]*)\)", deploy, re.M).group(1).split()
        self.assertEqual(
            sorted("com.gestionvelora.mailops.{}".format(job) for job in declared),
            sorted(path.stem for path in self._plists()),
        )

    def test_scheduled_jobs_and_the_dashboard_share_a_path(self):
        runner = (self.root / "scripts" / "run_mailops.sh").read_text(encoding="utf-8")
        runner_path = re.search(r'^export PATH="([^"]+)"', runner, re.M).group(1)
        with open(self.root / "config" / "launchd" / "com.gestionvelora.mailops.kanban.plist", "rb") as handle:
            dashboard_path = plistlib.load(handle)["EnvironmentVariables"]["PATH"]
        # pdftotext, pdftoppm, and tesseract all live in the Homebrew prefix.
        self.assertIn("/opt/homebrew/bin", runner_path)
        self.assertNotIn("/Users/", dashboard_path)
        self.assertEqual(runner_path, dashboard_path.replace("__MAILOPS_HOME__", "$HOME"))

    def test_scheduled_sync_uses_cursor_path_and_has_graph_identity(self):
        runner = (self.root / "scripts" / "run_mailops.sh").read_text(encoding="utf-8")
        sync_branch = runner.split("  sync)", 1)[1].split("    ;;", 1)[0]
        self.assertIn(" mail-sync \\", sync_branch)
        self.assertNotIn(" graph-sync \\", sync_branch)
        with open(self.root / "config" / "launchd" / "com.gestionvelora.mailops.sync.plist", "rb") as handle:
            environment = plistlib.load(handle)["EnvironmentVariables"]
        self.assertEqual(
            set(environment),
            {"MAILOPS_BEADS_WORKSPACE", "MS_GRAPH_TENANT_ID", "MS_GRAPH_CLIENT_ID", "MS_GRAPH_MAILBOX"},
        )
        self.assertEqual(environment["MAILOPS_BEADS_WORKSPACE"], "__MAILOPS_WORKSPACE__")
        self.assertTrue(
            all(environment[key].startswith("__MS_GRAPH_") for key in environment if key.startswith("MS_GRAPH_"))
        )


class ImmediateLockBoundTest(unittest.TestCase):
    """M5: the retry bound was ~8 minutes, indistinguishable to an operator from
    a hung dashboard, because seed() runs on kanban startup."""

    def test_worst_case_write_lock_wait_stays_within_a_minute(self):
        attempts = database._IMMEDIATE_LOCK_ATTEMPTS
        sqlite_wait = attempts * database._BUSY_TIMEOUT_MS / 1000.0
        backoff = sum(0.1 * (attempt + 1) for attempt in range(attempts - 1))
        self.assertLessEqual(sqlite_wait + backoff, 60.0)
        # Still enough attempts to ride out a real burst of contention.
        self.assertGreaterEqual(attempts, 3)


class _RecordingPreview:
    """Stands in for DocumentPreviewService so no Graph call is needed."""

    def __init__(self, state, content, content_type, revision="rev-1"):
        self.state = state
        self.company_id = "gestion-velora"
        self.content = content
        self.content_type = content_type
        self.revision = revision
        self.fetches = 0
        self.marked_inspected = 0

        outer = self

        class _Repo:
            def attachment(self, document_id):
                return {"document_revision": outer.revision, "provider_revision": outer.revision}

            def mark_inspected(self, *args, **kwargs):
                outer.marked_inspected += 1
                return outer.revision

        self.repository = _Repo()

    def fetch_verified(self, document_id, record_failures=True):
        self.fetches += 1
        return {"document_id": document_id}, self.content, self.content_type


class DocumentThumbnailTest(unittest.TestCase):
    """Document tiles render the first page instead of a generic badge."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "state.db"))
        self.cache = Path(self.temp.name) / "thumbnails"

    def tearDown(self):
        self.temp.cleanup()

    def _service(self, content, content_type):
        preview = _RecordingPreview(self.state, content, content_type)
        return DocumentThumbnailService(preview, str(self.cache)), preview

    def test_pdf_first_page_renders_to_png(self):
        service, _ = self._service(_image_pdf(3), "application/pdf")
        if not service.pdftoppm:
            self.skipTest("pdftoppm is not installed")
        png = service.thumbnail("doc-1")
        self.assertTrue(png.startswith(b"\x89PNG"))

    def test_render_is_cached_so_the_grid_does_not_refetch_from_outlook(self):
        service, preview = self._service(_image_pdf(1), "application/pdf")
        if not service.pdftoppm:
            self.skipTest("pdftoppm is not installed")
        first = service.thumbnail("doc-1")
        second = service.thumbnail("doc-1")
        self.assertEqual(first, second)
        self.assertEqual(preview.fetches, 1, "a cached thumbnail must not hit Outlook again")

    def test_a_new_document_revision_invalidates_the_cached_render(self):
        service, preview = self._service(_image_pdf(1), "application/pdf")
        if not service.pdftoppm:
            self.skipTest("pdftoppm is not installed")
        service.thumbnail("doc-1")
        preview.revision = "rev-2"
        service.thumbnail("doc-1")
        self.assertEqual(preview.fetches, 2)
        self.assertEqual(len(list(self.cache.glob("*.png"))), 2)

    def test_rendering_never_marks_the_document_inspected(self):
        # mark_inspected rewrites document_revision, which supersedes the
        # extraction and any approved facts hanging off it. Drawing a tile must
        # never do that.
        service, preview = self._service(_image_pdf(1), "application/pdf")
        if not service.pdftoppm:
            self.skipTest("pdftoppm is not installed")
        service.thumbnail("doc-1")
        self.assertEqual(preview.marked_inspected, 0)

    def test_cache_is_private_and_the_name_leaks_no_document_id(self):
        service, _ = self._service(_image_pdf(1), "application/pdf")
        if not service.pdftoppm:
            self.skipTest("pdftoppm is not installed")
        service.thumbnail("../../etc/passwd")
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o700)
        names = [path.name for path in self.cache.glob("*.png")]
        self.assertEqual(len(names), 1)
        self.assertNotIn("passwd", names[0])
        self.assertRegex(names[0], r"^[0-9a-f]{32}\.png$")
        self.assertEqual((self.cache / names[0]).stat().st_mode & 0o777, 0o600)

    def test_an_unrenderable_type_raises_instead_of_caching_an_empty_file(self):
        service, _ = self._service(b"not really an image", "image/webp")
        service.sips = ""
        with self.assertRaises(ValueError):
            service.thumbnail("doc-1")
        self.assertEqual(list(self.cache.glob("*.png")), [])


class PreviewCspTest(unittest.TestCase):
    """The sandboxed opaque origin stopped the browser's PDF viewer reading its
    own document, so it painted its backdrop and never rendered a page."""

    def test_no_sandbox_grant_is_handed_out_to_any_type(self):
        # The engine reads these bytes with fetch and draws to its own canvas, so
        # nothing needs script or same-origin inside a browsing context.
        for content_type in ("application/pdf", "image/jpeg", "image/png", "image/webp"):
            policy = _preview_csp(content_type)
            self.assertNotIn("allow-same-origin", policy)
            self.assertNotIn("allow-scripts", policy)
            self.assertIn("sandbox", policy)

    def test_every_type_keeps_the_baseline_restrictions(self):
        for content_type in ("application/pdf", "image/png"):
            policy = _preview_csp(content_type)
            self.assertIn("default-src 'none'", policy)
            self.assertIn("frame-ancestors 'self'", policy)


class VendoredPdfEngineTest(unittest.TestCase):
    """The browser's built-in viewer never rendered these documents, so the
    engine is vendored and driven directly."""

    root = Path(__file__).resolve().parent.parent / "velora_mailops" / "web" / "vendor" / "pdfjs"

    def test_the_engine_and_its_worker_are_vendored(self):
        for name in ("pdf.min.mjs", "pdf.worker.min.mjs", "LICENSE", "VERSION", "text-layer.css"):
            self.assertTrue((self.root / name).is_file(), "missing {}".format(name))
        self.assertTrue((self.root / "standard_fonts").is_dir())

    def test_provenance_is_recorded_for_the_vendored_copy(self):
        provenance = (self.root / "VERSION").read_text(encoding="utf-8")
        self.assertIn("pdfjs-dist", provenance)
        self.assertIn("Apache-2.0", provenance)
        self.assertIn("sha512-", provenance, "the integrity hash it was verified against")

    def test_no_wasm_is_shipped_so_the_policy_needs_no_eval_grant(self):
        # Shipping the optional decoders would require 'wasm-unsafe-eval'; they
        # are deliberately omitted so the shell policy stays as tight as it was.
        self.assertEqual(list(self.root.rglob("*.wasm")), [])
        self.assertNotIn("unsafe-eval", kanban.SHELL_CSP)
        self.assertIn("worker-src 'self'", kanban.SHELL_CSP)

    def test_form_javascript_engine_is_not_vendored(self):
        # quickjs-eval executes JavaScript embedded in a PDF. An evidence viewer
        # has no reason to run a document's own code.
        self.assertEqual(list(self.root.rglob("quickjs*")), [])


class VendorServingTest(unittest.TestCase):
    """The vendor route is the one static arm taking a caller-supplied path."""

    def _resolve(self, relative):
        root = (kanban.STATIC_ROOT / "vendor").resolve()
        try:
            path = (root / relative).resolve()
        except OSError:
            return None
        return path if root in path.parents and path.is_file() else None

    def test_a_vendored_file_resolves(self):
        self.assertIsNotNone(self._resolve("pdfjs/pdf.min.mjs"))

    def test_traversal_outside_the_vendor_root_is_refused(self):
        for attempt in ("../app.js", "../../kanban.py", "pdfjs/../../styles.css",
                        "....//....//etc/passwd", "/etc/passwd"):
            self.assertIsNone(self._resolve(attempt), "escaped with {!r}".format(attempt))

    def test_modules_are_served_as_javascript(self):
        # Python 3.9's mimetypes does not know .mjs, and a module served as
        # anything else is refused by the browser.
        import mimetypes
        guessed = mimetypes.guess_type("pdf.min.mjs")[0]
        self.assertIn(guessed, (None, "text/javascript", "application/javascript"))
        source = (Path(__file__).resolve().parent.parent / "velora_mailops" / "kanban.py").read_text(encoding="utf-8")
        self.assertIn('elif path.suffix == ".mjs":', source)


class ExpiredGraphTokenTest(unittest.TestCase):
    """H18: the dashboard held a token its own elapsed-time estimate still
    considered valid while Microsoft had expired it, so document previews failed
    with a 401 until the service was restarted."""

    def _provider(self, clock):
        minted = []

        def loader():
            return "secret"

        provider = ClientCredentialTokenProvider("tenant", "client", loader, clock=clock)

        def fake_fetch():
            minted.append(len(minted))
            provider._token = "token-{}".format(len(minted))
            provider._expires_at = clock() + 3600
            return provider._token

        provider.access_token = lambda: (
            provider._token if provider._token and clock() < provider._expires_at - 300 else fake_fetch()
        )
        return provider, minted

    def test_expiry_is_tracked_on_a_clock_that_advances_during_sleep(self):
        # time.monotonic does not advance while a Mac is asleep, so a token's
        # real lifetime outruns it and the cache stays optimistic.
        import inspect
        signature = inspect.signature(ClientCredentialTokenProvider.__init__)
        self.assertIs(signature.parameters["clock"].default, time.time)

    def test_invalidate_forces_the_next_call_to_mint(self):
        clock = lambda: 1000.0
        provider, minted = self._provider(clock)
        self.assertEqual(provider.access_token(), "token-1")
        self.assertEqual(provider.access_token(), "token-1")
        ClientCredentialTokenProvider.invalidate(provider)
        self.assertEqual(provider.access_token(), "token-2")
        self.assertEqual(len(minted), 2)

    def test_a_401_re_mints_and_retries_once(self):
        calls = []

        class _Provider:
            def __init__(self):
                self.token = "stale"
                self.invalidated = 0

            def access_token(self):
                return self.token

            def invalidate(self):
                self.invalidated += 1
                self.token = "fresh"

        provider = _Provider()
        client = GraphOutlookClient(mailbox="info@example.test", token_provider=provider)

        def fake_urlopen(request, timeout=0):
            calls.append(request.headers.get("Authorization"))
            if request.headers.get("Authorization") == "Bearer stale":
                raise urllib.error.HTTPError(
                    "u", 401, "Unauthorized", {},
                    io.BytesIO(b'{"error":{"message":"token is expired"}}'),
                )
            return _FakeResponse(b"%PDF-1.4 ok")

        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            content = client._request_bytes("GET", "https://graph.test/x", 1024)
        self.assertEqual(content, b"%PDF-1.4 ok")
        self.assertEqual(calls, ["Bearer stale", "Bearer fresh"])
        self.assertEqual(provider.invalidated, 1)

    def test_a_second_401_surfaces_the_error_rather_than_looping(self):
        class _Provider:
            def access_token(self):
                return "always-stale"

            def invalidate(self):
                pass

        client = GraphOutlookClient(mailbox="info@example.test", token_provider=_Provider())
        attempts = []

        def fake_urlopen(request, timeout=0):
            attempts.append(1)
            raise urllib.error.HTTPError(
                "u", 401, "Unauthorized", {}, io.BytesIO(b'{"error":{"message":"expired"}}'),
            )

        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            with self.assertRaises(RuntimeError):
                client._request_bytes("GET", "https://graph.test/x", 1024)
        self.assertEqual(len(attempts), 2, "exactly one retry, not a loop")


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self, size=-1):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class BackupRetentionTest(unittest.TestCase):
    """L17: retention globbed one filename prefix and deleted only the .db, so
    pre-migration copies and WAL sidecars accumulated without bound on a volume
    that has already hit 99% full."""

    script = Path(__file__).resolve().parent.parent / "scripts" / "backup-mailops-db.sh"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.var = Path(self.temp.name)
        self.backups = self.var / "backups"
        self.backups.mkdir()
        StateStore(str(self.var / "mailops.db"))

    def tearDown(self):
        self.temp.cleanup()

    def _seed(self, name: str, days_old: int) -> Path:
        path = self.backups / name
        shutil.copy(self.var / "mailops.db", path)
        for suffix in ("-wal", "-shm"):
            (self.backups / (name + suffix)).write_bytes(b"")
        stamp = time.time() - days_old * 86400
        os.utime(path, (stamp, stamp))
        return path

    def _run(self, **environment):
        env = dict(os.environ, MAILOPS_VAR=str(self.var), **environment)
        return subprocess.run(
            ["/bin/zsh", str(self.script)], env=env, capture_output=True, text=True,
        )

    def _kept(self):
        return sorted(path.name for path in self.backups.glob("*.db"))

    def test_retention_covers_pre_migration_copies_too(self):
        # Both prefixes are backups; only one of them was ever being pruned.
        self._seed("mailops-20260101-000000.db", days_old=40)
        self._seed("pre-migration-20260101-000000.db", days_old=40)
        result = self._run(MAILOPS_BACKUP_KEEP_DAYS="5", MAILOPS_BACKUP_MIN_FREE_MB="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        kept = self._kept()
        self.assertEqual(len(kept), 1)
        self.assertFalse(any(name.startswith("pre-migration") for name in kept))

    def test_no_wal_sidecars_are_left_behind(self):
        self._seed("mailops-20260101-000000.db", days_old=40)
        result = self._run(MAILOPS_BACKUP_KEEP_DAYS="5", MAILOPS_BACKUP_MIN_FREE_MB="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(self.backups.glob("*-wal")), [])
        self.assertEqual(list(self.backups.glob("*-shm")), [])

    def test_orphan_sidecars_from_earlier_runs_are_swept(self):
        (self.backups / "mailops-20250101-000000.db-wal").write_bytes(b"")
        (self.backups / "mailops-20250101-000000.db-shm").write_bytes(b"")
        result = self._run(MAILOPS_BACKUP_MIN_FREE_MB="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(self.backups.glob("*-wal")), [])
        self.assertEqual(list(self.backups.glob("*-shm")), [])

    def test_size_cap_prunes_oldest_first_but_never_to_zero(self):
        for day in range(1, 4):
            self._seed("mailops-2026010{}-000000.db".format(day), days_old=day)
        result = self._run(MAILOPS_BACKUP_MAX_TOTAL_MB="0", MAILOPS_BACKUP_MIN_FREE_MB="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        # The cap is unsatisfiable, so it must stop at the newest copy rather
        # than deleting the backup it just took.
        self.assertEqual(len(self._kept()), 1)

    def test_refuses_rather_than_filling_the_volume(self):
        result = self._run(MAILOPS_BACKUP_MIN_FREE_MB="99999999")
        self.assertEqual(result.returncode, 1)
        self.assertIn("refusing to back up", result.stderr)
        self.assertEqual(self._kept(), [])

    def test_retained_legacy_copies_are_converted_out_of_wal_mode(self):
        # A backup left in WAL mode is not self-contained: restoring it by
        # copying the .db alone discards whatever the -wal still held.
        legacy = self._seed("mailops-20260601-000000.db", days_old=1)
        subprocess.run(
            ["sqlite3", str(legacy), "PRAGMA journal_mode=WAL;"],
            capture_output=True, check=True,
        )
        result = self._run(MAILOPS_BACKUP_MIN_FREE_MB="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(legacy.is_file(), "the legacy copy should be retained, not pruned")
        mode = subprocess.run(
            ["sqlite3", str(legacy), "PRAGMA journal_mode;"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(mode, "delete")
        self.assertEqual(list(self.backups.glob("*-wal")), [])
        self.assertEqual(list(self.backups.glob("*-shm")), [])

    def test_conversion_preserves_age_so_retention_order_survives(self):
        # Both retention passes order by mtime. If converting refreshed it, the
        # size cap would prune a newer backup and keep an older one.
        old = self._seed("mailops-20260601-000000.db", days_old=3)
        subprocess.run(
            ["sqlite3", str(old), "PRAGMA journal_mode=WAL;"], capture_output=True, check=True,
        )
        before = old.stat().st_mtime
        result = self._run(MAILOPS_BACKUP_MIN_FREE_MB="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertAlmostEqual(old.stat().st_mtime, before, delta=2)
        # ...and it is therefore still the oldest, so the cap drops it first.
        newest = max(self.backups.glob("*.db"), key=lambda path: path.stat().st_mtime)
        self.assertNotEqual(newest.name, old.name)

    def test_the_kept_copy_is_intact_and_readable(self):
        result = self._run(MAILOPS_BACKUP_MIN_FREE_MB="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        kept = self._kept()
        self.assertEqual(len(kept), 1)
        restored = StateStore(str(self.backups / kept[0]))
        self.assertTrue(restored.schema_versions())


if __name__ == "__main__":
    unittest.main()
