import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

from velora_mailops.cli import main as cli_main
from velora_mailops.database import StateStore, now_iso
from velora_mailops.models import Classification, EmailAddress, EmailMessage, Language, RequestType, Topic, WorkflowState
from velora_mailops.obligations import ObligationsLedger
from velora_mailops.sales_mcp import SalesMCPServer
from velora_mailops.verification import VerificationPackService, previous_period


NOW = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)


class VerificationPackTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.temp.name) / "mailops.db")
        self.state = StateStore(self.db)
        self.service = VerificationPackService(self.state)

    def tearDown(self):
        self.temp.cleanup()

    def test_migration_input_reconciliation_and_missing_source_discipline(self):
        self.assertIn(11, [row["version"] for row in self.state.schema_versions()])
        with self.assertRaises(ValueError):
            self.service.upsert_input({
                "period": "2026-08", "property_key": "SDC Enticy", "category": "deposits",
                "label": "August deposits", "expected_amount": 1000, "actual_amount": 1000,
                "status": "reconciled",
            }, "Arnaud")
        row = self.service.upsert_input({
            "period": "2026-08", "property_key": "SDC Enticy", "category": "deposits",
            "label": "August deposits", "expected_amount": 1000, "actual_amount": 1000,
            "status": "reconciled", "evidence": [{"type": "url", "ref": "https://example.com/deposits", "label": "Bank deposit report"}],
        }, "Arnaud")
        self.assertEqual(row["status"], "reconciled")
        model = self.service.monthly("2026-08", "SDC Enticy", NOW)
        sections = {section["category"]: section for section in model["sections"]}
        self.assertEqual(sections["deposits"]["status"], "verified")
        self.assertEqual(sections["condo_fees"]["items"][0]["status"], "source_missing")
        self.assertEqual(model["status"], "incomplete")
        self.assertGreaterEqual(len(model["exceptions"]), 5)

    def test_monthly_pdf_is_receipted_and_contains_clickable_source(self):
        ledger = ObligationsLedger(self.state)
        ledger.add({
            "title": "August BFL instalment", "kind": "payment", "property_key": "SDC Enticy",
            "due_at": "2026-08-30", "status": "satisfied", "amount": 16838.69,
            "evidence": [{"type": "url", "ref": "https://example.com/payment/4471", "label": "UpperBee payment 4471"}],
        }, "Arnaud")
        result = self.service.generate_monthly("2026-08", "SDC Enticy", str(Path(self.temp.name) / "packs"), "Arnaud")
        payload = Path(result["file_path"]).read_bytes()
        self.assertTrue(payload.startswith(b"%PDF-1.4"))
        self.assertIn(b"/Subtype /Link", payload)
        self.assertIn(b"https://example.com/payment/4471", payload)
        self.assertEqual(len(result["content_sha256"]), 64)
        receipt = self.service.list_packs("SDC Enticy")
        self.assertEqual(receipt[0]["pack_id"], result["pack_id"])
        self.assertTrue(self.state.rows("SELECT 1 FROM audit_events WHERE action='verification.pack.generate'"))

    def test_aga_rollup_keeps_missing_months_visible(self):
        monthly = self.service.generate_monthly("2026-01", "SDC Enticy", str(Path(self.temp.name) / "packs"), "Arnaud")
        model = self.service.annual(2026, "SDC Enticy")
        self.assertEqual(len(model["months"]), 12)
        self.assertEqual(model["months"][0]["pack_id"], monthly["pack_id"])
        self.assertEqual(sum(1 for row in model["months"] if row["status"] == "missing"), 11)
        annual = self.service.generate_annual(2026, "SDC Enticy", str(Path(self.temp.name) / "packs"), "Arnaud")
        self.assertEqual(annual["pack_type"], "annual")
        self.assertTrue(Path(annual["file_path"]).is_file())

    def test_sync_extracts_board_case_contract_and_reviewed_document_date(self):
        message = EmailMessage(
            "msg-board", "SDC Enticy board decision", EmailAddress("board@example.com"), NOW,
            body_preview="SDC Enticy board must decide", conversation_id="conv-board",
            web_link="https://outlook.office.com/mail/msg-board", has_attachments=True,
        )
        classification = Classification(
            Topic.REPORTS, {WorkflowState.ACTION_NEEDED}, RequestType.BOARD,
            Language.ENGLISH, .99, "fixture", actionable=True,
        )
        self.state.upsert_message(message, classification)
        self.state.upsert_entity("building:enticy", "building", "SDC Enticy — 1160 rue Mackay", message.id)
        self.state.upsert_case(
            "case-board", "conv-board", "Approve elevator quote", Topic.REPORTS.value,
            "board", "open", "2026-09-15", message.id, .99, "inbound", "board@example.com", NOW.isoformat(),
        )
        timestamp = now_iso()
        with self.state.connect(immediate=True) as connection:
            connection.execute(
                """INSERT INTO sales_documents(company_id,document_id,document_type,title,status,
                storage_provider,storage_ref,version,content_hash,expires_at,metadata_json,provenance_json,created_at,updated_at)
                VALUES('gestion-velora','contract-1','contract','SDC Enticy HVAC contract','signed',
                'mailops','contract-1',1,'hash','2026-10-01',?, '{}',?,?)""",
                (json.dumps({"building": "SDC Enticy"}), timestamp, timestamp),
            )
            connection.execute(
                """INSERT INTO outlook_attachments(company_id,document_id,message_id,provider_attachment_id,
                attachment_kind,file_name,reported_content_type,verified_content_type,size_bytes,is_inline,
                content_id,provider_revision,content_sha256,document_revision,reconciliation_status,
                first_seen_at,last_seen_at,inspected_at)
                VALUES('gestion-velora','att-insurance','msg-board','provider-1','file','insurance.pdf',
                'application/pdf','application/pdf',100,0,'','v1','sha','sha256:sha','verified',?,?,?)""",
                (timestamp, timestamp, timestamp),
            )
            connection.execute(
                """INSERT INTO document_extractions(extraction_id,company_id,document_id,document_revision,
                extraction_revision,extractor,model_version,status,page_count,created_at,updated_at)
                VALUES('ext-1','gestion-velora','att-insurance','sha256:sha',1,'fixture','1','reviewed',1,?,?)""",
                (timestamp, timestamp),
            )
            connection.execute(
                """INSERT INTO document_facts(fact_id,extraction_id,field_key,proposed_value,normalized_value,
                confidence,page_number,bbox_json,source_text,sensitivity,review_status,reviewed_by,reviewed_at,created_at,updated_at)
                VALUES('fact-expiry','ext-1','expiry_date','30/09/2026','30/09/2026',.99,1,'{}',
                'Expiry 30/09/2026','commitment','approved','Arnaud',?,?,?)""",
                (timestamp, timestamp, timestamp),
            )
        result = ObligationsLedger(self.state).sync(NOW)
        self.assertEqual(result["created_by_source"]["cases"], 1)
        self.assertEqual(result["created_by_source"]["contracts"], 1)
        self.assertEqual(result["created_by_source"]["documents"], 1)
        rows = ObligationsLedger(self.state).list(property_key="SDC Enticy", include_closed=True)
        self.assertEqual({row["source_type"] for row in rows}, {"board", "contract", "document"})
        self.assertEqual(ObligationsLedger(self.state).sync(NOW)["created"], 0)

    def test_cli_and_mcp_surfaces(self):
        source = Path(self.temp.name) / "inputs.json"
        source.write_text(json.dumps({"verification_inputs": [{
            "period": "2026-08", "property_key": "SDC Enticy", "category": "budget_variance",
            "label": "August operating budget", "expected_amount": 12000, "actual_amount": 12400,
            "status": "exception", "evidence": ["Approved budget and August actual ledger"],
        }]}), encoding="utf-8")
        output = StringIO()
        with redirect_stdout(output):
            code = cli_main(["--db", self.db, "verification-inputs-import", "--file", str(source), "--by", "Arnaud"])
        self.assertEqual(code, 0)
        output = StringIO()
        with redirect_stdout(output):
            code = cli_main(["--db", self.db, "verification-pack", "--period", "2026-08", "--property", "SDC Enticy", "--output-root", str(Path(self.temp.name) / "cli-packs"), "--by", "Arnaud"])
        self.assertEqual(code, 0)
        self.assertTrue(Path(json.loads(output.getvalue())["file_path"]).is_file())
        server = SalesMCPServer(self.state, crm_manifest=str(Path(self.temp.name) / "crm.json"))
        tools = {tool["name"]: tool for tool in server.tools()}
        self.assertTrue(tools["verification_pack_preview"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["verification_pack_generate"]["annotations"]["readOnlyHint"])
        preview = server.call_tool("verification_pack_preview", {"period": "2026-08", "property_key": "SDC Enticy"})["structuredContent"]
        self.assertEqual(preview["pack_type"], "monthly")
        self.assertIn("packs", server.read_resource("mailops://verification/packs")["contents"][0]["text"])

    def test_previous_period_crosses_year(self):
        self.assertEqual(previous_period(datetime(2026, 1, 2, tzinfo=timezone.utc)), "2025-12")


if __name__ == "__main__":
    unittest.main()
