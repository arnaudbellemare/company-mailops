import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path

from velora_mailops.autopilots import AUTOPILOTS, AutopilotService
from velora_mailops.cli import main as cli_main
from velora_mailops.database import StateStore
from velora_mailops.obligations import ObligationsLedger, assess, format_brief_text, parse_when
from velora_mailops.sales_mcp import SalesMCPServer
from velora_mailops.summaries import SummaryService


NOW = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
SEED = Path(__file__).parents[1] / "config" / "obligations" / "sdc-enticy-2026-09-01.json"


class LedgerBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.temp.name) / "ledger.db")
        self.state = StateStore(self.db)
        self.ledger = ObligationsLedger(self.state)

    def tearDown(self):
        self.temp.cleanup()

    def add(self, **fields):
        fields.setdefault("by", "Arnaud")
        by = fields.pop("by")
        return self.ledger.add(fields, by)


class WriteRulesTest(LedgerBase):
    def test_migration_ten_and_basic_add(self):
        self.assertIn(10, [row["version"] for row in self.state.schema_versions()])
        row = self.add(title="BFL instalment 3 of 3", kind="payment", due_at="2026-09-28", counterparty="BFL Canada", amount="16 838,69 $", consequence="Policy cancellation")
        self.assertEqual(row["amount"], 16838.69)
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["owner"], "Arnaud Bellemare")
        self.assertEqual(self.ledger.events(row["obligation_id"])[0]["event_type"], "created")
        self.assertTrue(self.state.rows("SELECT 1 FROM audit_events WHERE action='obligation.create'"))

    def test_validation_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            self.add(title="", kind="payment")
        with self.assertRaises(ValueError):
            self.add(title="x", kind="tribute")
        with self.assertRaises(ValueError):
            self.add(title="x", due_at="next tuesday")
        with self.assertRaises(ValueError):
            self.ledger.add({"title": "x"}, "")

    def test_closing_requires_evidence_and_recurrence_schedules_next(self):
        row = self.add(title="Insurance instalment", kind="payment", due_at="2026-08-30", recurrence={"months": 1, "until": "2026-10-15"}, external_ref="bfl:inst")
        with self.assertRaises(ValueError):
            self.ledger.update(row["obligation_id"], {"status": "satisfied"}, "Arnaud")
        with self.assertRaises(ValueError):
            self.ledger.update(row["obligation_id"], {"status": "satisfied", "evidence": ["ok"]}, "Arnaud")
        closed = self.ledger.update(row["obligation_id"], {"status": "satisfied", "evidence": ["UpperBee payment 4471 confirmed"]}, "Arnaud")
        self.assertEqual(closed["status"], "satisfied")
        self.assertEqual(closed["satisfied_by"], "Arnaud")
        following = self.ledger.find_by_ref("bfl:inst:2026-09-30")
        self.assertIsNotNone(following)
        self.assertEqual(following["due_at"], "2026-09-30")
        self.assertEqual(following["parent_id"], row["obligation_id"])
        self.ledger.update(following["obligation_id"], {"status": "satisfied", "evidence": ["Paid, receipt 2"]}, "Arnaud")
        self.assertIsNone(self.ledger.find_by_ref("bfl:inst:2026-10-30"))  # beyond "until"

    def test_import_is_idempotent_by_external_ref(self):
        payload = json.loads(SEED.read_text())["obligations"]
        first = self.ledger.import_items(payload, "Arnaud")
        second = self.ledger.import_items(payload, "Arnaud")
        self.assertEqual((first["created"], first["errors"]), (len(payload), []))
        self.assertEqual((second["created"], second["updated"]), (0, len(payload)))
        self.assertEqual(len(self.ledger.list(include_closed=True)), len(payload))
        savard = self.ledger.find_by_ref("enticy:savard:ardoise")
        self.assertEqual(savard["status"], "at_risk")
        self.assertEqual(savard["property_key"], "SDC Enticy")


class RiskAndBriefTest(LedgerBase):
    def test_assess_levels(self):
        self.assertEqual(assess({"status": "open", "due_at": "2026-08-30"}, NOW)[0], "breached")
        self.assertEqual(assess({"status": "open", "due_at": "2026-09-03"}, NOW)[0], "critical")
        self.assertEqual(assess({"status": "open", "due_at": "2026-09-08"}, NOW)[0], "high")
        self.assertEqual(assess({"status": "open", "due_at": "2026-09-25"}, NOW)[0], "watch")
        self.assertEqual(assess({"status": "open", "due_at": "2026-12-25"}, NOW)[0], "later")
        self.assertEqual(assess({"status": "waiting", "due_at": "2026-09-28", "promised_at": "2026-08-31", "waiting_on": "SIMFIO"}, NOW)[0], "waiting_overdue")
        self.assertEqual(assess({"status": "satisfied", "due_at": "2026-08-30"}, NOW)[0], "closed")
        self.assertEqual(parse_when("2026-09-04").isoformat(), "2026-09-04T23:59:00-04:00")

    def test_brief_ranks_seed_and_reports_signals(self):
        self.ledger.import_items(json.loads(SEED.read_text())["obligations"], "Arnaud")
        brief = self.ledger.brief(now=NOW)
        titles = lambda level: [row["title"] for row in brief["sections"][level]]
        self.assertTrue(any("instalment 1" in title for title in titles("breached")))
        self.assertTrue(any("JPR invoice 151941" in title for title in titles("high")))  # Sep 4 end of day is 2.7 days from NOW
        self.assertTrue(any("SIMFIO" in title for title in titles("waiting_overdue")))
        self.assertTrue(any("instalment 3" in title for title in titles("watch")))
        self.assertGreater(brief["payments_due_soon"], 30000)
        self.assertTrue(all(row["missing_evidence"] for row in brief["sections"]["breached"] if row["kind"] == "payment"))
        text = format_brief_text(brief)
        self.assertIn("BREACHED", text)
        self.assertIn("consequence:", text)
        self.assertIn("No payment, message, or commitment was made", text)
        self.assertIn("Obligations at risk", SummaryService(self.state).daily(NOW))

    def test_sync_derives_invoices_and_funding_and_marks_breaches(self):
        from velora_mailops.models import InvoiceEvent, InvoiceState
        from decimal import Decimal
        self.state.upsert_invoice(InvoiceEvent("inv-1", "F-9247", "AG3", Decimal("12402.48"), InvoiceState.OVERDUE, "msg-1", NOW - timedelta(days=20)))
        with self.state.connect(immediate=True) as connection:
            connection.execute(
                """INSERT INTO funding_opportunities(company_id,opportunity_id,source_id,category,jurisdiction,title,url,deadline_at,match_score,status,review_status,first_seen_at,last_seen_at,updated_at)
                VALUES('gestion-velora','opp-1','seao-open-data','tender','quebec','Gestion immobilière','https://seao.gouv.qc.ca/x','2026-09-25','90','open','interested',?,?,?)""",
                (NOW.isoformat(), NOW.isoformat(), NOW.isoformat()),
            )
        self.add(title="Old promise", kind="document", due_at="2026-08-01")
        result = self.ledger.sync(now=NOW)
        self.assertEqual(result["created"], 2)
        self.assertEqual(result["breached"], 1)
        derived = self.ledger.find_by_ref("invoice:inv-1")
        self.assertEqual((derived["kind"], derived["status"], derived["amount"]), ("payment", "at_risk", 12402.48))
        self.assertEqual(self.ledger.find_by_ref("funding:opp-1")["kind"], "application")
        self.assertEqual(self.ledger.sync(now=NOW)["created"], 0)
        with self.state.connect(immediate=True) as connection:
            connection.execute("UPDATE invoices SET state='paid' WHERE invoice_key='inv-1'")
        self.assertEqual(self.ledger.sync(now=NOW)["closed"], 1)
        self.assertEqual(self.ledger.find_by_ref("invoice:inv-1")["status"], "satisfied")

    def test_autopilot_alerts_once_per_risk_level(self):
        self.assertEqual(len([item for item in AUTOPILOTS if item["id"] == "obligations-at-risk"]), 1)
        self.ledger.import_items(json.loads(SEED.read_text())["obligations"], "Arnaud")
        service = AutopilotService(self.state)
        first = service.run(now=NOW, force=True)
        check = [item for item in first["checks"] if item["id"] == "obligations-at-risk"][0]
        self.assertEqual(check["status"], "ok")
        self.assertGreater(check["created_alerts"], 3)
        second = service.run(now=NOW, force=True)
        self.assertEqual([item for item in second["checks"] if item["id"] == "obligations-at-risk"][0]["created_alerts"], 0)
        severities = {row["severity"] for row in self.state.rows("SELECT severity FROM autopilot_alerts WHERE autopilot_id='obligations-at-risk'")}
        self.assertIn("critical", severities)
        self.assertTrue(all("nothing has been paid or sent" in row["detail"] for row in self.state.rows("SELECT detail FROM autopilot_alerts WHERE autopilot_id='obligations-at-risk'")))

    def test_workspace_payload(self):
        self.ledger.import_items(json.loads(SEED.read_text())["obligations"], "Arnaud")
        payload = self.ledger.workspace(now=NOW)
        self.assertEqual(payload["properties"], ["SDC Enticy"])
        self.assertIn("breached", payload["sections"])
        self.assertIn("statuses", payload)


class SurfacesTest(LedgerBase):
    def test_cli_add_brief_update(self):
        buffer = StringIO()
        with redirect_stdout(buffer):
            code = cli_main(["--db", self.db, "obligations-add", "--title", "Atmospec 27173", "--kind", "payment", "--due", (datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat(), "--amount", "2874.38", "--by", "Arnaud"])
        self.assertEqual(code, 0)
        row = json.loads(buffer.getvalue())
        buffer = StringIO()
        with redirect_stdout(buffer):
            code = cli_main(["--db", self.db, "obligations-brief", "--format", "text"])
        self.assertEqual(code, 0)
        self.assertIn("Atmospec 27173", buffer.getvalue())
        self.assertIn("DUE THIS WEEK", buffer.getvalue())
        buffer = StringIO()
        with redirect_stdout(buffer):
            code = cli_main(["--db", self.db, "obligations-update", "--id", row["obligation_id"], "--status", "satisfied", "--evidence", "UpperBee payment confirmed 2026-09-03", "--by", "Arnaud"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buffer.getvalue())["status"], "satisfied")
        buffer = StringIO()
        with redirect_stdout(buffer):
            code = cli_main(["--db", self.db, "obligations-import", "--file", str(SEED), "--by", "Arnaud"])
        self.assertEqual(code, 0)

    def test_mcp_tools(self):
        server = SalesMCPServer(self.state, crm_manifest=str(Path(self.temp.name) / "crm.json"))
        tools = {tool["name"]: tool for tool in server.tools()}
        self.assertTrue(tools["obligations_brief"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["obligations_upsert"]["annotations"]["readOnlyHint"])
        created = server.call_tool("obligations_upsert", {"fields": {"title": "Corrected SIMFIO report to BFL", "kind": "document", "due_at": "2026-09-28", "waiting_on": "SIMFIO", "promised_at": "2026-08-31", "status": "waiting"}, "by": "Arnaud"})["structuredContent"]
        self.assertEqual(created["status"], "waiting")
        brief = server.call_tool("obligations_brief", {})["structuredContent"]
        self.assertEqual(len(brief["sections"]["waiting_overdue"]) + len(brief["sections"]["watch"]) + len(brief["sections"]["later"]) + len(brief["sections"]["high"]) + len(brief["sections"]["critical"]) + len(brief["sections"]["breached"]), 1)
        from velora_mailops.sales_mcp import MCPProtocolError
        with self.assertRaises(MCPProtocolError):
            server.call_tool("obligations_upsert", {"obligation_id": created["obligation_id"], "fields": {"status": "satisfied"}, "by": "Arnaud"})
        listed = server.call_tool("obligations_list", {"status": "waiting"})["structuredContent"]["obligations"]
        self.assertEqual(listed[0]["obligation_id"], created["obligation_id"])
        self.assertIn("sections", json.loads(server.read_resource("mailops://obligations/brief")["contents"][0]["text"]))


if __name__ == "__main__":
    unittest.main()
