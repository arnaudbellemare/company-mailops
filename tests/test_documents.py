import tempfile
import io
import unittest
import urllib.parse
from pathlib import Path

from velora_mailops.beads import MemoryTaskStore
from velora_mailops.database import StateStore
from velora_mailops.documents import (
    DocumentPreviewService,
    DocumentRepository,
    FrankenOCRAdapter,
    LocalDocumentExtractor,
    WordBox,
)
from velora_mailops.engine import MailOperationsEngine
from velora_mailops.kanban import KanbanHandler, KanbanService
from velora_mailops.outlook import FixtureOutlookClient, GraphOutlookClient
from velora_mailops.rules import RuleEngine


ROOT = Path(__file__).resolve().parents[1]


def message_fixture(message_id="message-doc", attachment=True):
    return {
        "id": message_id,
        "subject": "Facture INV-42 pour unité 2207",
        "from": {"emailAddress": {"address": "supplier@example.test", "name": "Supplier"}},
        "receivedDateTime": "2026-07-18T12:00:00Z",
        "bodyPreview": "Veuillez vérifier le montant.",
        "categories": [],
        "conversationId": "conversation-doc",
        "internetMessageId": "<{}@example.test>".format(message_id),
        "hasAttachments": attachment,
        "webLink": "https://outlook.office.com/mail/id/{}".format(message_id),
    }


def pdf_attachment(attachment_id="attachment-1", **changes):
    value = {
        "id": attachment_id,
        "@odata.type": "#microsoft.graph.fileAttachment",
        "name": "../invoice-2207.pdf",
        "contentType": "application/pdf",
        "size": 15,
        "isInline": False,
        "@odata.etag": '"revision-1"',
        "_content": b"%PDF-1.4\n%%EOF\n",
    }
    value.update(changes)
    return value


class DocumentEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "mailops.db"
        self.state = StateStore(str(self.db))
        self.rules = RuleEngine(str(ROOT / "config" / "inbox-rules.json"))

    def tearDown(self):
        self.temp.cleanup()

    def synchronize(self, attachment=None):
        raw = message_fixture()
        attachment = attachment or pdf_attachment()
        outlook = FixtureOutlookClient([raw], {raw["id"]: [attachment]})
        engine = MailOperationsEngine(outlook, MemoryTaskStore(), self.state, self.rules)
        engine.run()
        return outlook, DocumentRepository(self.state), engine.last_attachment_sync

    def test_attachment_sync_is_metadata_only_idempotent_and_opaque(self):
        outlook, repository, report = self.synchronize()
        self.assertEqual(report, {"messages": 1, "attachments": 1, "failures": 0})
        first = repository.list_attachments()
        self.assertEqual(len(first), 1)
        self.assertTrue(first[0]["document_id"].startswith("att_"))
        self.assertEqual(first[0]["file_name"], "invoice-2207.pdf")
        self.assertNotIn("_content", first[0])
        self.assertEqual(first[0]["content_sha256"], "")

        # A replay updates the reconciliation watermark without making a duplicate.
        MailOperationsEngine(outlook, MemoryTaskStore(), self.state, self.rules).run()
        self.assertEqual(len(repository.list_attachments()), 1)
        self.assertEqual(len(self.state.rows("SELECT * FROM outlook_attachments")), 1)

    def test_preview_validates_bytes_hashes_content_and_never_exposes_provider_id(self):
        outlook, repository, _ = self.synchronize()
        item = repository.list_attachments()[0]
        payload = DocumentPreviewService(self.state, outlook).load(item["document_id"])
        self.assertEqual(payload.content_type, "application/pdf")
        self.assertEqual(payload.content, b"%PDF-1.4\n%%EOF\n")
        verified = repository.attachment(item["document_id"])
        self.assertEqual(verified["reconciliation_status"], "verified")
        self.assertTrue(verified["content_sha256"])
        dashboard = KanbanService(str(self.db), str(ROOT), outlook=outlook).documents()
        document = next(value for value in dashboard["documents"] if value["id"] == item["document_id"])
        self.assertNotIn("provider_attachment_id", document)
        self.assertNotIn("content_sha256", document)
        self.assertTrue(document["preview"]["available"])

    def test_mime_mismatch_html_and_oversized_files_are_blocked(self):
        mismatch = pdf_attachment(contentType="image/png")
        outlook, repository, _ = self.synchronize(mismatch)
        with self.assertRaisesRegex(ValueError, "does not match"):
            DocumentPreviewService(self.state, outlook).load(repository.list_attachments()[0]["document_id"])

        with tempfile.TemporaryDirectory() as directory:
            state = StateStore(str(Path(directory) / "html.db"))
            raw = message_fixture("html-message")
            attachment = pdf_attachment("html-attachment", name="report.html", contentType="text/html", _content=b"<html><script>alert(1)</script></html>", size=38)
            client = FixtureOutlookClient([raw], {raw["id"]: [attachment]})
            MailOperationsEngine(client, MemoryTaskStore(), state, self.rules).run()
            doc = DocumentRepository(state).list_attachments()[0]
            with self.assertRaisesRegex(ValueError, "validated PDF"):
                DocumentPreviewService(state, client).load(doc["document_id"])

        with tempfile.TemporaryDirectory() as directory:
            state = StateStore(str(Path(directory) / "large.db"))
            raw = message_fixture("large-message")
            attachment = pdf_attachment("large-attachment", size=16 * 1024 * 1024)
            client = FixtureOutlookClient([raw], {raw["id"]: [attachment]})
            MailOperationsEngine(client, MemoryTaskStore(), state, self.rules).run()
            doc = DocumentRepository(state).list_attachments()[0]
            with self.assertRaisesRegex(ValueError, "15 MB"):
                DocumentPreviewService(state, client).load(doc["document_id"])

    def test_extracted_fact_citations_and_reviews_are_revision_bound(self):
        outlook, repository, _ = self.synchronize()
        document_id = repository.list_attachments()[0]["document_id"]
        payload = DocumentPreviewService(self.state, outlook).load(document_id)
        extraction = repository.save_extraction(
            document_id,
            payload.document_revision,
            "test-layout",
            "1",
            1,
            [{
                "field_key": "invoice_number",
                "proposed_value": "INV-42",
                "normalized_value": "INV-42",
                "confidence": 0.95,
                "page_number": 1,
                "bbox": {"x": 0.1, "y": 0.2, "width": 0.3, "height": 0.04},
                "source_text": "Facture no INV-42",
                "sensitivity": "financial",
            }],
        )
        fact = extraction["facts"][0]
        with self.assertRaisesRegex(ValueError, "Document revision changed"):
            repository.review_fact(
                document_id, fact["fact_id"], "approved", "INV-42", "stale",
                extraction["extraction_revision"], "Reviewer",
            )
        reviewed = repository.review_fact(
            document_id, fact["fact_id"], "approved", "INV-42",
            extraction["document_revision"], extraction["extraction_revision"], "Reviewer",
        )
        self.assertEqual(reviewed["status"], "reviewed")
        self.assertEqual(reviewed["facts"][0]["review_status"], "approved")
        self.assertEqual(reviewed["facts"][0]["page_number"], 1)
        self.assertEqual(reviewed["facts"][0]["bbox"]["x"], 0.1)

        changed = pdf_attachment(**{"@odata.etag": '"revision-2"', "size": 16})
        repository.reconcile_message("message-doc", [changed])
        self.assertEqual(repository.extraction(document_id)["status"], "not_started")

    def test_layout_words_generate_normalized_page_citations(self):
        words = [
            WordBox(1, "Facture", 0.05, 0.1, 0.08, 0.02),
            WordBox(1, "no", 0.14, 0.1, 0.02, 0.02),
            WordBox(1, "INV-42", 0.17, 0.1, 0.08, 0.02),
            WordBox(1, "unité", 0.05, 0.2, 0.05, 0.02),
            WordBox(1, "2207", 0.11, 0.2, 0.05, 0.02),
            WordBox(2, "Facture", 0.05, 0.1, 0.08, 0.02),
            WordBox(2, "INV-42", 0.14, 0.1, 0.08, 0.02),
            WordBox(2, "Unité", 0.05, 0.2, 0.05, 0.02),
            WordBox(2, "Total", 0.11, 0.2, 0.05, 0.02),
        ]
        facts = LocalDocumentExtractor()._facts(words)
        self.assertEqual({fact["field_key"] for fact in facts}, {"invoice_number", "unit"})
        self.assertEqual(len(facts), 2)
        self.assertTrue(all(fact["page_number"] == 1 for fact in facts))
        self.assertTrue(all(0 <= fact["bbox"]["x"] <= 1 for fact in facts))

    def test_frankenocr_adapter_parses_nested_structured_json_without_installing_models(self):
        adapter = FrankenOCRAdapter(binary="")
        self.assertFalse(adapter.status()["available"])
        self.assertFalse(adapter.status()["model_downloaded_by_mailops"])
        words, pages = adapter.parse_words({
            "document": {
                "pages": [{
                    "page_number": 1,
                    "width": 1000,
                    "height": 2000,
                    "blocks": [{"lines": [{"spans": [
                        {"text": "Facture", "bbox": [100, 200, 220, 240]},
                        {"text": "INV-5503", "bounding_box": {"x": 230, "y": 200, "width": 180, "height": 40}},
                    ]}]}],
                }],
            },
        })
        self.assertEqual(pages, 1)
        self.assertEqual([word.text for word in words], ["Facture", "INV-5503"])
        self.assertEqual(words[0].x, 0.1)
        self.assertEqual(words[0].height, 0.02)
        facts = LocalDocumentExtractor(frankenocr=adapter)._facts(words)
        self.assertEqual(facts[0]["field_key"], "invoice_number")
        self.assertEqual(facts[0]["proposed_value"], "INV-5503")

    def test_sqlite_connections_wait_for_short_writer_overlap(self):
        with self.state.connect() as connection:
            timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
        self.assertEqual(timeout, 10000)

    def test_preview_tickets_are_short_lived_company_and_document_bound(self):
        outlook, repository, _ = self.synchronize()
        document_id = repository.list_attachments()[0]["document_id"]
        service = KanbanService(str(self.db), str(ROOT), outlook=outlook)
        ticket = service.create_preview_ticket(document_id, "127.0.0.1")
        token = urllib.parse.parse_qs(urllib.parse.urlparse(ticket["url"]).query)["ticket"][0]
        self.assertEqual(ticket["expires_in_seconds"], 90)
        self.assertEqual(service.consume_preview(document_id, token, "127.0.0.1").content_type, "application/pdf")
        with self.assertRaises(PermissionError):
            service.consume_preview(document_id, token, "127.0.0.2")
        service._preview_tickets[token]["expires_at"] = 0
        with self.assertRaisesRegex(PermissionError, "expired"):
            service.consume_preview(document_id, token, "127.0.0.1")

    def test_preview_http_response_is_same_origin_no_store_and_nosniff(self):
        outlook, repository, _ = self.synchronize()
        document_id = repository.list_attachments()[0]["document_id"]
        service = KanbanService(str(self.db), str(ROOT), outlook=outlook)
        ticket = service.create_preview_ticket(document_id, "127.0.0.1")
        token = urllib.parse.parse_qs(urllib.parse.urlparse(ticket["url"]).query)["ticket"][0]

        class CaptureResponse:
            def __init__(self):
                self.service = service
                self.client_address = ("127.0.0.1", 0)
                self.status = None
                self.headers = {}
                self.wfile = io.BytesIO()

            def send_response(self, status):
                self.status = status

            def send_header(self, name, value):
                self.headers[name] = value

            def end_headers(self):
                pass

        response = CaptureResponse()
        KanbanHandler._preview(response, document_id, token)
        self.assertEqual(response.wfile.getvalue(), b"%PDF-1.4\n%%EOF\n")
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["Cross-Origin-Resource-Policy"], "same-origin")
        self.assertEqual(response.headers["X-Frame-Options"], "SAMEORIGIN")


class GraphAttachmentTests(unittest.TestCase):
    def test_attachment_pagination_never_returns_content_bytes(self):
        client = GraphOutlookClient(token="token", mailbox="info@example.test")
        pages = [
            {"value": [{"id": "a1", "name": "one.pdf", "contentBytes": "secret"}], "@odata.nextLink": "https://graph.test/next"},
            {"value": [{"id": "a2", "name": "two.pdf"}]},
        ]
        paths = []

        def request(method, path, payload=None):
            paths.append(path)
            return pages.pop(0)

        client._request = request
        values = client.list_attachments("message/id", limit=10)
        self.assertEqual([value["id"] for value in values], ["a1", "a2"])
        self.assertTrue(all("contentBytes" not in value for value in values))
        self.assertIn("message%2Fid", paths[0])


class DocumentInterfaceContractTests(unittest.TestCase):
    def test_evidence_review_ui_has_preview_citation_review_and_cache_boundaries(self):
        html = (ROOT / "velora_mailops" / "web" / "kanban.html").read_text()
        script = (ROOT / "velora_mailops" / "web" / "app.js").read_text()
        styles = (ROOT / "velora_mailops" / "web" / "styles.css").read_text()
        worker = (ROOT / "velora_mailops" / "web" / "service-worker.js").read_text()
        self.assertIn("documentReviewOverlay", html)
        self.assertIn("evidence-provenance-ribbon", styles)
        self.assertIn("evidence-highlight", styles)
        self.assertIn("evidence-splitter", styles)
        self.assertIn("Load secure preview", script)
        self.assertIn("Approve exact value", script)
        self.assertIn("Proposed JSON", script)
        self.assertIn("mailops-evidence-review-pane", script)
        self.assertIn("FrankenOCR optional / not installed", script)
        self.assertIn("document_revision", script)
        self.assertIn('url.pathname.startsWith("/api/")', worker)
        self.assertNotIn("preview-ticket", worker)
        self.assertNotIn("provider_attachment_id", script)


if __name__ == "__main__":
    unittest.main()
