"""Regressions for the 2026-07-19 second-pass review findings.

Each test corresponds to a finding in
``velora_mailops/claudedocs/mailops-second-pass-review-2026-07-19.md``.
"""

import json
import socket
import sqlite3
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch
from unittest import mock
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from http.server import ThreadingHTTPServer
from pathlib import Path

from velora_mailops.agents import AgentSupervisor
from velora_mailops.beads import _positional
from velora_mailops.callops import LIVE_CALL_STATUSES, _attested, _confidence
from velora_mailops.crm_capabilities import heuristic_tool_is_read_only
from velora_mailops.database import StateStore, amounts_differ
from velora_mailops.documents import (
    LocalDocumentExtractor, OllamaOCRAdapter, PreviewPayload, WordBox,
    extraction_is_citable,
)
from velora_mailops.intelligence import BusinessMemory
from velora_mailops.invoices import sender_domain
from velora_mailops.kanban import ALERT_STATUSES, KanbanHandler, KanbanService, allowed_hosts
from velora_mailops.models import (
    Classification, EmailAddress, EmailMessage, InvoiceEvent, InvoiceState,
    Language, RequestType, Topic, WorkflowState,
)
from velora_mailops.pipedrive_mcp import PipedriveClient, PipedriveMCPServer
from velora_mailops.privacy import redact, sanitize_audit_payload
from velora_mailops.retrieval import _pack_vector
from velora_mailops.sales_sync import SalesSyncService
from velora_mailops.semantic_tags import (
    SemanticTagAssist, apply_suggestions, evaluate_holdout,
)
from velora_mailops.tasks import due_date


class AmountParsingRegressionTest(unittest.TestCase):
    """N1: thousands-grouped amounts were divided by ~1000."""

    def test_thousands_separator_is_not_read_as_a_decimal_point(self):
        self.assertEqual(InvoiceEvent.amount_from_text("$12,000"), Decimal("12000"))
        self.assertEqual(InvoiceEvent.amount_from_text("$1,234"), Decimal("1234"))
        self.assertEqual(InvoiceEvent.amount_from_text("$2,000,000"), Decimal("2000000"))

    def test_decimal_amounts_still_parse(self):
        self.assertEqual(InvoiceEvent.amount_from_text("$1,234.50"), Decimal("1234.50"))
        self.assertEqual(InvoiceEvent.amount_from_text("$100.00"), Decimal("100.00"))
        self.assertEqual(InvoiceEvent.amount_from_text("$100"), Decimal("100"))
        self.assertEqual(InvoiceEvent.amount_from_text("$12,000.00"), Decimal("12000.00"))

    def test_european_grouping_and_decimal_comma(self):
        self.assertEqual(InvoiceEvent.amount_from_text("Total 1.234,56 $"), Decimal("1234.56"))
        self.assertEqual(InvoiceEvent.amount_from_text("$100,50"), Decimal("100.50"))

    def test_no_amount_returns_none(self):
        self.assertIsNone(InvoiceEvent.amount_from_text("no amount here"))
        self.assertIsNone(InvoiceEvent.amount_from_text(""))

    def test_trailing_dollar_amounts_without_cents(self):
        # The local convention puts the sign last; whole amounts were read as no
        # amount at all because the cents group was mandatory.
        self.assertEqual(InvoiceEvent.amount_from_text("1 234,50 $"), Decimal("1234.50"))
        self.assertEqual(InvoiceEvent.amount_from_text("12 000 $"), Decimal("12000"))
        self.assertEqual(InvoiceEvent.amount_from_text("12,000$"), Decimal("12000"))
        self.assertEqual(InvoiceEvent.amount_from_text("500 $"), Decimal("500"))
        self.assertEqual(InvoiceEvent.amount_from_text("2 000 000 $"), Decimal("2000000"))


class DocumentAmountPatternTest(unittest.TestCase):
    """The OCR amount pattern truncated grouped amounts and missed whole ones."""

    def setUp(self):
        self.pattern = next(
            pattern for key, pattern, _, _ in LocalDocumentExtractor.PATTERNS
            if key == "amount"
        )

    def _capture(self, text):
        match = self.pattern.search(text)
        return match.group(1).strip() if match else None

    def test_grouped_amounts_keep_every_digit(self):
        self.assertEqual(self._capture("total 12,000$"), "12,000$")
        self.assertEqual(self._capture("total 2,000,000$"), "2,000,000$")
        self.assertEqual(self._capture("total 12 000,50$"), "12 000,50$")

    def test_whole_and_ungrouped_amounts_are_found(self):
        self.assertEqual(self._capture("total 500$"), "500$")
        self.assertEqual(self._capture("total 12000$"), "12000$")

    def test_decimal_amounts_still_match(self):
        self.assertEqual(self._capture("total 1,234.50$"), "1,234.50$")
        self.assertEqual(self._capture("total 100.00$"), "100.00$")


class VisionOCRLaneTest(unittest.TestCase):
    """The optional local vision-OCR second lane."""

    def test_disabled_unless_a_model_is_configured(self):
        self.assertFalse(OllamaOCRAdapter().status()["available"])
        self.assertTrue(OllamaOCRAdapter(model="unlimited-ocr").status()["available"])

    def test_endpoint_must_be_loopback(self):
        OllamaOCRAdapter(model="m", endpoint="http://127.0.0.1:11434")
        OllamaOCRAdapter(model="m", endpoint="http://localhost:11434")
        for endpoint in ("https://api.example.com", "http://10.0.0.5:11434"):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(ValueError):
                    OllamaOCRAdapter(model="m", endpoint=endpoint)

    def test_only_ungrounded_output_is_uncitable(self):
        # Grounded output carries real line boxes, so the lane itself is citable;
        # only the degraded no-boxes variant is not.
        self.assertTrue(extraction_is_citable("unlimited-ocr-ollama"))
        self.assertFalse(extraction_is_citable("unlimited-ocr-ollama-text"))
        for engine in ("tesseract-tsv", "pdftotext-bbox", "frankenocr"):
            self.assertTrue(extraction_is_citable(engine))

    def test_grounded_lines_parse_into_real_boxes(self):
        words = OllamaOCRAdapter.parse_words(
            "text [47, 286, 157, 318]FACTURE no 2042\n"
            "text [47, 702, 154, 734]Montant 12,000$"
        )
        self.assertEqual(len(words), 5)
        first = words[0]
        self.assertAlmostEqual(first.x, 0.047)
        self.assertAlmostEqual(first.y, 0.286)
        self.assertAlmostEqual(first.width, 0.110)
        self.assertTrue(all(word.width > 0 and word.height > 0 for word in words))
        facts = LocalDocumentExtractor()._facts(words)
        self.assertTrue(facts)
        for fact in facts:
            self.assertTrue(fact["citable"])
            self.assertIn("x", fact["bbox"])

    def test_boxless_words_produce_uncitable_facts_with_no_bbox(self):
        words = OllamaOCRAdapter.parse_words("Invoice no 1001 total 12,000$")
        facts = LocalDocumentExtractor()._facts(words)
        self.assertTrue(facts)
        for fact in facts:
            self.assertFalse(fact["citable"])
            # A 0,0,0,0 box would read as "top-left corner" rather than "no provenance".
            self.assertEqual(fact["bbox"], {})

    def test_coordinate_lanes_stay_citable(self):
        words = [
            WordBox(1, "Invoice", 0.1, 0.1, 0.2, 0.05),
            WordBox(1, "no", 0.31, 0.1, 0.05, 0.05),
            WordBox(1, "1001", 0.37, 0.1, 0.1, 0.05),
        ]
        facts = LocalDocumentExtractor()._facts(words)
        self.assertTrue(facts)
        for fact in facts:
            self.assertTrue(fact["citable"])
            self.assertIn("x", fact["bbox"])


class AmountComparisonRegressionTest(unittest.TestCase):
    """N6: amounts were compared as strings, so 100 != 100.00."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "state.db"))

    def tearDown(self):
        self.temp.cleanup()

    def test_amounts_differ_compares_by_value(self):
        self.assertFalse(amounts_differ("100", Decimal("100.00")))
        self.assertFalse(amounts_differ("12000.0", Decimal("12000")))
        self.assertTrue(amounts_differ("100", Decimal("101")))

    def test_amounts_differ_falls_back_to_text_when_unparseable(self):
        self.assertTrue(amounts_differ("not-a-number", Decimal("100")))
        self.assertFalse(amounts_differ("not-a-number", "not-a-number"))

    def test_restating_the_same_amount_does_not_force_needs_review(self):
        def event(amount, number):
            return InvoiceEvent(
                key="acme:001", invoice_number="001", customer="Acme",
                amount=amount, state=InvoiceState.UNPAID,
                message_id="message-{}".format(number),
                occurred_at=datetime(2026, 7, number, tzinfo=timezone.utc),
            )

        self.state.upsert_invoice(event(Decimal("100"), 1))
        state = self.state.upsert_invoice(event(Decimal("100.00"), 2))
        self.assertNotEqual(state, InvoiceState.NEEDS_REVIEW)

    def test_a_genuinely_different_amount_still_needs_review(self):
        def event(amount, number):
            return InvoiceEvent(
                key="acme:002", invoice_number="002", customer="Acme",
                amount=amount, state=InvoiceState.UNPAID,
                message_id="message-{}".format(number),
                occurred_at=datetime(2026, 7, number, tzinfo=timezone.utc),
            )

        self.state.upsert_invoice(event(Decimal("100"), 1))
        state = self.state.upsert_invoice(event(Decimal("250"), 2))
        self.assertEqual(state, InvoiceState.NEEDS_REVIEW)


class BudgetRegressionTest(unittest.TestCase):
    """N2: a limit of 0 disabled the cap instead of blocking the role."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "state.db"))
        self.supervisor = AgentSupervisor(self.state)

    def tearDown(self):
        self.temp.cleanup()

    def test_zero_run_budget_blocks_the_role(self):
        self.supervisor.set_budget("finance-controller", 0, 0, 0, "operator")
        with self.assertRaises(ValueError):
            self.supervisor.record_run("finance-controller", "completed", 1, [], {})

    def test_zero_external_call_budget_blocks_external_calls(self):
        self.supervisor.set_budget("finance-controller", 10, 0, 100, "operator")
        with self.assertRaises(ValueError):
            self.supervisor.record_run(
                "finance-controller", "completed", 1, [], {}, external_calls=1,
            )

    def test_a_positive_budget_still_permits_runs(self):
        self.supervisor.set_budget("finance-controller", 5, 5, 500, "operator")
        run_id = self.supervisor.record_run("finance-controller", "completed", 1, [], {})
        self.assertTrue(run_id.startswith("run-"))


class TenantScopingRegressionTest(unittest.TestCase):
    """N3: the tenant was hard-coded to gestion-velora."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "state.db"))

    def tearDown(self):
        self.temp.cleanup()

    def test_business_memory_keeps_the_company_it_was_given(self):
        memory = BusinessMemory(self.state, seed_playbooks=False, company_id="acme")
        self.assertEqual(memory.company_id, "acme")

    def test_business_memory_defaults_to_the_installed_company(self):
        memory = BusinessMemory(self.state, seed_playbooks=False)
        self.assertEqual(memory.company_id, "gestion-velora")


class SyncConflictRegressionTest(unittest.TestCase):
    """N4: an unchanged remote redelivery overwrote local edits."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "state.db"))
        self.sync = SalesSyncService(self.state)

    def tearDown(self):
        self.temp.cleanup()

    def _reference(self, local_record):
        return {
            "payload_hash": "remote-hash-1",
            "metadata_json": '{"local_hash": "%s"}' % self.sync._local_hash(local_record),
        }

    def test_unchanged_remote_does_not_overwrite_a_diverged_local_record(self):
        synced = {"deal_id": "deal-1", "owner_id": "owner-a"}
        reference = self._reference(synced)
        edited = {"deal_id": "deal-1", "owner_id": "owner-b"}
        # Remote is byte-identical to what we last stored, so it carries no new
        # information; the local edit must be surfaced rather than silently lost.
        self.assertTrue(self.sync._has_conflict(reference, edited, "remote-hash-1"))

    def test_unchanged_remote_and_unchanged_local_is_not_a_conflict(self):
        synced = {"deal_id": "deal-1", "owner_id": "owner-a"}
        reference = self._reference(synced)
        self.assertFalse(self.sync._has_conflict(reference, synced, "remote-hash-1"))

    def test_changed_remote_against_unchanged_local_is_not_a_conflict(self):
        synced = {"deal_id": "deal-1", "owner_id": "owner-a"}
        reference = self._reference(synced)
        self.assertFalse(self.sync._has_conflict(reference, synced, "remote-hash-2"))

    def test_changed_remote_against_diverged_local_is_a_conflict(self):
        synced = {"deal_id": "deal-1", "owner_id": "owner-a"}
        reference = self._reference(synced)
        edited = {"deal_id": "deal-1", "owner_id": "owner-b"}
        self.assertTrue(self.sync._has_conflict(reference, edited, "remote-hash-2"))

    def test_missing_payload_hash_is_never_a_conflict(self):
        self.assertFalse(self.sync._has_conflict({}, {"deal_id": "deal-1"}, "remote-hash-1"))


class RedactionRegressionTest(unittest.TestCase):
    """W2/W5: redact() missed separated and alphanumeric secrets; lists were skipped."""

    def test_separated_and_alphanumeric_secrets_are_redacted(self):
        for value in (
            "Wire to IBAN FR7630006000011234567890189",
            "card 4111-1111-1111-1111",
            "card 4111 1111 1111 1111",
            "SIN 123 456 789",
            "SIN 123-456-789",
            "SSN 123-45-6789",
            "token ghp_ABCdef1234567890abcdef",
            "Authorization: Bearer abcdef1234567890XYZ",
        ):
            with self.subTest(value=value):
                self.assertNotEqual(redact(value), value)

    def test_ordinary_business_text_is_not_over_redacted(self):
        for value in (
            "Invoice 1001 for $12,000 due 2026-07-20",
            "Unit 4B roof leak",
            "Meeting at 2pm with Acme Corp",
        ):
            with self.subTest(value=value):
                self.assertEqual(redact(value), value)

    def test_audit_payload_redacts_inside_lists(self):
        payload = {"evidence": [{"note": "acct 12345678901234"}, "ghp_ABCdef1234567890abcdef"]}
        sanitized = sanitize_audit_payload(payload)
        self.assertNotIn("12345678901234", json.dumps(sanitized))
        self.assertNotIn("ghp_ABCdef1234567890abcdef", json.dumps(sanitized))


class DashboardOriginGuardTest(unittest.TestCase):
    """W1: the local dashboard accepted rebound/cross-site requests."""

    def test_loopback_names_are_interchangeable(self):
        hosts = allowed_hosts("127.0.0.1", 8765)
        self.assertIn("127.0.0.1:8765", hosts)
        self.assertIn("localhost:8765", hosts)

    def test_a_named_bind_does_not_accept_other_names(self):
        hosts = allowed_hosts("dash.internal", 8765)
        self.assertIn("dash.internal:8765", hosts)
        self.assertNotIn("evil.com:8765", hosts)

    def test_rebound_and_cross_site_requests_are_refused(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        service = KanbanService(
            str(Path(temp.name) / "state.db"), str(Path(temp.name) / "ws"), "gestion-velora",
        )
        # Liveness should not build the potentially expensive supervisor overview.
        overview = patch.object(service.supervisor, "overview", side_effect=AssertionError("health built full overview"))
        overview.start()
        self.addCleanup(overview.stop)
        handler = type("TestKanbanHandler", (KanbanHandler,), {
            "service": service,
            "mutation_token": "test-token",
            "allowed_hosts": allowed_hosts("127.0.0.1", port),
        })
        server = ThreadingHTTPServer(("127.0.0.1", port), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        time.sleep(0.2)

        def status(host, sec_fetch_site=None, path="/api/health"):
            request = urllib.request.Request("http://127.0.0.1:{}{}".format(port, path))
            request.add_header("Host", host)
            if sec_fetch_site:
                request.add_header("Sec-Fetch-Site", sec_fetch_site)
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    return response.status
            except urllib.error.HTTPError as exc:
                return exc.code

        self.assertEqual(status("127.0.0.1:{}".format(port)), 200)
        self.assertEqual(status("localhost:{}".format(port)), 200)
        # A page that rebound a hostname to this socket must not read data, and must
        # not be able to collect the mutation token.
        self.assertEqual(status("evil.com:{}".format(port)), 403)
        self.assertEqual(status("evil.com:{}".format(port), path="/api/session"), 403)
        self.assertEqual(status("127.0.0.1:{}".format(port), "cross-site", "/api/board"), 403)


class _StubVisionAdapter(OllamaOCRAdapter):
    """Grounded-output stand-in so rasterization plumbing tests need no model."""

    def __init__(self):
        super().__init__(model="stub-vision")
        self.calls = []

    def extract(self, payload):
        self.calls.append(payload.file_name)
        words = self.parse_words("text [100, 100, 300, 140]FACTURE no 77{}".format(len(self.calls)))
        return "unlimited-ocr-ollama", self.model, 1, words


def _image_pdf(pages):
    from PIL import Image

    import io
    frames = [Image.new("RGB", (300, 200), "white") for _ in range(pages)]
    buffer = io.BytesIO()
    frames[0].save(buffer, format="PDF", save_all=True, append_images=frames[1:])
    return buffer.getvalue()


class VisionPDFRasterizationTest(unittest.TestCase):
    """Scanned PDFs are rasterized page by page into the vision lane."""

    def setUp(self):
        self.extractor = LocalDocumentExtractor(vision_ocr=_StubVisionAdapter())
        if not self.extractor.pdftoppm:
            self.skipTest("pdftoppm is not installed")

    def test_page_images_are_produced_per_page(self):
        images = self.extractor._pdf_page_images(_image_pdf(2), max_pages=10)
        self.assertEqual(len(images), 2)
        for image in images:
            self.assertTrue(image.startswith(b"\x89PNG"))

    def test_the_page_cap_is_honoured(self):
        images = self.extractor._pdf_page_images(_image_pdf(3), max_pages=2)
        self.assertEqual(len(images), 2)

    def test_a_scanned_pdf_reaches_the_vision_lane_with_page_numbers(self):
        payload = PreviewPayload(
            "doc-1", "scan.pdf", "application/pdf", _image_pdf(2), "rev-1",
        )
        engine, version, pages, facts = self.extractor.extract(payload)
        self.assertEqual(engine, "unlimited-ocr-ollama")
        self.assertEqual(pages, 2)
        page_numbers = sorted({fact["page_number"] for fact in facts})
        self.assertEqual(page_numbers, [1, 2])
        for fact in facts:
            self.assertTrue(fact["citable"])

    def test_garbage_bytes_fail_rasterization_cleanly(self):
        with self.assertRaises(ValueError):
            self.extractor._pdf_page_images(b"not a pdf", max_pages=2)


class RemainingFindingsTest(unittest.TestCase):
    """Batch fixes for the remaining medium/low findings."""

    def test_zero_padded_attestation_strings_are_not_truthy(self):
        self.assertFalse(_attested("false"))
        self.assertFalse(_attested("0"))
        self.assertFalse(_attested(""))
        self.assertFalse(_attested(None))
        self.assertTrue(_attested("true"))
        self.assertTrue(_attested(True))

    def test_transcript_confidence_tolerates_null(self):
        self.assertEqual(_confidence(None), 1.0)
        self.assertEqual(_confidence("nonsense"), 1.0)
        self.assertEqual(_confidence(0.5), 0.5)

    def test_finished_calls_are_not_live(self):
        for status in ("completed", "cancelled", "failed", "proposed", "approved"):
            self.assertNotIn(status, LIVE_CALL_STATUSES)
        for status in ("media_ready", "ringing", "active"):
            self.assertIn(status, LIVE_CALL_STATUSES)

    def test_money_verbs_are_classified_as_writes(self):
        for name in (
            "get_invoice_and_charge", "fetch_and_confirm_order", "list_and_refund",
            "get_quote_and_sign",
        ):
            with self.subTest(name=name):
                self.assertFalse(heuristic_tool_is_read_only(name))
        self.assertTrue(heuristic_tool_is_read_only("get_deal"))
        self.assertTrue(heuristic_tool_is_read_only("list_persons"))

    def test_pipedrive_adapter_refuses_write_tools(self):
        server = PipedriveMCPServer.__new__(PipedriveMCPServer)
        server.client = None
        for name in ("pipedrive_create_deal", "pipedrive_update_person", "pipedrive_delete_webhook"):
            with self.subTest(name=name):
                response = server.dispatch({
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": {}},
                })
                self.assertIn("is a write tool", response["error"]["message"])

    def test_download_redirect_rejects_private_and_plaintext_targets(self):
        client = PipedriveClient.__new__(PipedriveClient)
        client._require_safe_download_host("https://api.pipedrive.com/file.pdf")
        for url in (
            "http://169.254.169.254/latest/meta-data/",
            "https://127.0.0.1/x",
            "https://localhost/x",
            "https://10.0.0.5/x",
        ):
            with self.subTest(url=url):
                with self.assertRaises(RuntimeError):
                    client._require_safe_download_host(url)

    def test_a_bare_due_date_is_not_already_overdue(self):
        received = datetime(2026, 7, 19, 15, 0, tzinfo=timezone.utc)
        message = EmailMessage(
            id="m-1", subject="Please confirm by 2026-07-19",
            sender=EmailAddress("vendor@example.test"), received_at=received,
            body_preview="Please confirm by 2026-07-19",
        )
        classification = Classification(
            topic=Topic.CONTRACTORS, workflow={WorkflowState.ACTION_NEEDED},
            request_type=RequestType.CONTRACTOR, language=Language.ENGLISH,
            confidence=0.9, rule_id="test",
        )
        self.assertGreaterEqual(due_date(message, classification), received)

    def test_beads_title_cannot_become_an_option(self):
        self.assertEqual(_positional("--dry-run: roof leak"), "dry-run: roof leak")
        self.assertEqual(_positional("  -x"), "x")
        self.assertEqual(_positional("---"), "Untitled task")
        self.assertEqual(_positional("Roof leak"), "Roof leak")

    def test_invoice_customer_falls_back_to_the_sender_domain(self):
        message = EmailMessage(
            id="m-2", subject="Facture no 1001",
            sender=EmailAddress("billing@vendor-a.test"),
            received_at=datetime(2026, 7, 19, tzinfo=timezone.utc),
            body_preview="Facture no 1001",
        )
        self.assertEqual(sender_domain(message), "vendor-a.test")

    def test_alert_status_values_are_bounded(self):
        self.assertIn("resolved", ALERT_STATUSES)
        self.assertNotIn("arbitrary-status", ALERT_STATUSES)


class SemanticTagAssistTest(unittest.TestCase):
    """Embedding-kNN tag assist: pool weighting, corroboration, and abstention."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "state.db"))
        self.model = "test-embed"
        now = datetime(2026, 7, 19, tzinfo=timezone.utc).isoformat()
        with self.state.connect() as connection:
            def add(mid, topic, rule, conf, sender, vector, folder="inbox"):
                connection.execute(
                    """INSERT INTO messages(id,stable_identity,conversation_id,received_at,sender,
                    subject,body_hash,topic,workflow_json,categories_json,confidence,rule_id,
                    task_key,web_link,last_seen_at,source_folder,body_preview,language,
                    recipients_json,has_attachments)
                    VALUES(?,?,?,?,?,?,?,?,'[]','[]',?,?,'','',?,?,?,'en','[]',0)""",
                    (mid, mid, "cv-" + mid, now, sender, mid, mid, topic, conf, rule, now, folder, mid),
                )
                connection.execute(
                    """INSERT INTO message_embeddings(message_id,model,dimensions,vector_blob,
                    content_hash,updated_at) VALUES(?,?,?,?,?,?)""",
                    (mid, self.model, len(vector), _pack_vector(vector), mid, now),
                )
            # Anchored pool: a dominant Reports cluster and a small Invoices cluster.
            for index in range(8):
                add("report-{}".format(index), "Reports", "connecteam-report", 0.99,
                    "noreply@reports.example", [1.0, 0.0, 0.05 * index])
            for index in range(2):
                add("invoice-{}".format(index), "Invoices", "square-invoice-created", 0.99,
                    "billing@squareup.example", [0.0, 1.0, 0.05 * index])
            # Fallback message semantically near the invoice cluster, sent from the
            # invoice cluster's domain.
            add("target-corroborated", "Business / Partnerships", "fallback-review", 0.62,
                "billing@squareup.example", [0.02, 0.98, 0.0])
            # Fallback message genuinely between the clusters, from an unknown
            # human domain: neither cluster wins a clear vote and no signal
            # corroborates, so the assist must abstain.
            add("target-uncorroborated", "Tenants / Leasing", "fallback-review", 0.62,
                "someone@tenant.example", [0.45, 0.62, 0.64])

    def tearDown(self):
        self.temp.cleanup()

    def _assist(self):
        return SemanticTagAssist(self.state, self.model, neighbours=6, vote_threshold=0.55)

    def test_corroborated_suggestion_is_made_with_evidence(self):
        suggestion = self._assist().suggest("target-corroborated")
        self.assertIsNotNone(suggestion)
        self.assertEqual(suggestion.suggested_topic, "Invoices")
        self.assertTrue(any("sender_domain_in_topic" in s for s in suggestion.signals))
        self.assertTrue(suggestion.neighbours)

    def test_uncorroborated_ambiguous_message_abstains(self):
        # Near the cluster but from an unknown domain and below the strict
        # similarity bar: the assist must stay silent rather than guess.
        suggestion = self._assist().suggest("target-uncorroborated")
        self.assertIsNone(suggestion)

    def test_attachment_facts_count_as_corroboration(self):
        suggestion = self._assist().suggest(
            "target-uncorroborated", attachment_topics=["Invoices"],
        )
        self.assertIsNotNone(suggestion)
        self.assertIn("attachment_fact:Invoices", suggestion.signals)

    def test_anchored_messages_are_never_second_guessed(self):
        self.assertIsNone(self._assist().suggest("report-0"))
        # report-0 is not fallback-classified, so apply must never touch it —
        # suggest() returning None is what guarantees that upstream.

    def test_holdout_recovers_anchored_labels(self):
        report = evaluate_holdout(self.state, self.model, limit=50, neighbours=6, vote_threshold=0.55)
        self.assertEqual(report["pool_size"], 10)
        self.assertIsNotNone(report["precision_when_deciding"])
        self.assertGreaterEqual(report["precision_when_deciding"], 0.9)

    def test_apply_only_touches_fallback_and_audits(self):
        report = apply_suggestions(
            self.state, "gestion-velora", self.model, actor="operator",
            limit=50, neighbours=6, vote_threshold=0.55,
        )
        applied_ids = {item["message_id"] for item in report["applied"]}
        self.assertIn("target-corroborated", applied_ids)
        row = self.state.rows("SELECT topic, rule_id FROM messages WHERE id='target-corroborated'")[0]
        self.assertEqual(row["topic"], "Invoices")
        self.assertEqual(row["rule_id"], "semantic-assist")
        untouched = self.state.rows("SELECT topic FROM messages WHERE id='report-0'")[0]
        self.assertEqual(untouched["topic"], "Reports")
        audits = self.state.rows(
            "SELECT COUNT(*) AS count FROM audit_events WHERE action='tagging.semantic.apply'"
        )[0]["count"]
        self.assertEqual(audits, len(applied_ids))


class ImmediateTransactionTest(unittest.TestCase):
    """Startup seed takes the write lock up front so a WAL snapshot-upgrade busy
    failure cannot crash a booting process under contention."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "state.db"))

    def tearDown(self):
        self.temp.cleanup()

    def test_immediate_option_acquires_the_write_lock_at_begin(self):
        # A second immediate transaction cannot start while the first holds the
        # write lock — proving the lock is taken at BEGIN, not on first write.
        import sqlite3 as _sqlite

        with self.state.connect(immediate=True):
            blocker = _sqlite.connect(str(self.state.path), timeout=0.2)
            try:
                with self.assertRaises(_sqlite.OperationalError):
                    blocker.execute("BEGIN IMMEDIATE")
            finally:
                blocker.close()

    def test_agent_supervisor_seed_is_idempotent_under_immediate(self):
        from velora_mailops.agents import AgentSupervisor

        first = AgentSupervisor(self.state)
        second = AgentSupervisor(self.state)  # re-seeds; must not error or duplicate
        roles = self.state.rows("SELECT COUNT(*) AS count FROM agent_roles")[0]["count"]
        self.assertEqual(roles, 3)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)

    def test_initialize_on_current_db_performs_no_writes(self):
        # A second construction on an already-current database must not write — that
        # is what removes the per-startup lock contention across every process.
        marker = self.state.rows("SELECT COUNT(*) AS c FROM companies")[0]["c"]
        with mock.patch.object(StateStore, "_apply_schema_migrations") as verify:
            reopened = StateStore(str(self.state.path))
            # The read-only checksum verification still runs (tamper detection kept).
            self.assertTrue(verify.called)
        # And no schema rebuild happened: the company row count is unchanged.
        self.assertEqual(
            reopened.rows("SELECT COUNT(*) AS c FROM companies")[0]["c"], marker,
        )

    def test_tampered_migration_checksum_still_raises_on_current_db(self):
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE schema_migrations SET checksum='tampered' WHERE version=1"
            )
        with self.assertRaises(RuntimeError):
            StateStore(str(self.state.path))


class KanbanStartupRetryTest(unittest.TestCase):
    """Startup must ride over a transient DB lock instead of crashing (and rotating
    the mutation token, which surfaced to operators as a failed document preview)."""

    def test_retries_on_locked_database_then_succeeds(self):
        import velora_mailops.kanban as kanban

        calls = {"n": 0}
        sentinel = object()

        def flaky(db, workspace, company, outlook=None):
            calls["n"] += 1
            if calls["n"] < 3:
                raise sqlite3.OperationalError("database is locked")
            return sentinel

        args = types.SimpleNamespace(db="x", workspace="y", company="z")
        with mock.patch.object(kanban, "KanbanService", flaky):
            result = kanban._build_service_with_retry(args, None, attempts=5, delay=0.0)
        self.assertIs(result, sentinel)
        self.assertEqual(calls["n"], 3)

    def test_non_lock_errors_are_not_swallowed(self):
        import velora_mailops.kanban as kanban

        def broken(db, workspace, company, outlook=None):
            raise sqlite3.OperationalError("no such table: cases")

        args = types.SimpleNamespace(db="x", workspace="y", company="z")
        with mock.patch.object(kanban, "KanbanService", broken):
            with self.assertRaises(sqlite3.OperationalError):
                kanban._build_service_with_retry(args, None, attempts=3, delay=0.0)

    def test_gives_up_after_exhausting_attempts(self):
        import velora_mailops.kanban as kanban

        def always_locked(db, workspace, company, outlook=None):
            raise sqlite3.OperationalError("database is locked")

        args = types.SimpleNamespace(db="x", workspace="y", company="z")
        with mock.patch.object(kanban, "KanbanService", always_locked):
            with self.assertRaises(RuntimeError):
                kanban._build_service_with_retry(args, None, attempts=2, delay=0.0)


if __name__ == "__main__":
    unittest.main()
