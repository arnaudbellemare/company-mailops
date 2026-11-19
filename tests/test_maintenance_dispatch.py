import json
import tempfile
from unittest.mock import patch, Mock
import unittest
from pathlib import Path

from velora_mailops.database import StateStore, now_iso
from velora_mailops.maintenance_dispatch import MaintenanceDispatch, manager_context


class MaintenanceDispatchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = StateStore(str(Path(self.temp.name) / "state.db"))
        now = now_iso()
        with self.store.connect() as db:
            db.execute("""INSERT INTO cases(case_key,conversation_id,title,topic,request_type,status,owner,original_message_id,last_message_id,answered_summary,waiting_for,resolution_evidence,confidence,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", ("case-1", "c", "Water issue", "Maintenance", "contractor", "open", "", "m1", "m1", "", "", "", .8, now, now))
            db.execute("""INSERT INTO messages(id,stable_identity,conversation_id,received_at,sender,subject,body_hash,topic,workflow_json,categories_json,confidence,rule_id,task_key,web_link,last_seen_at,body_preview)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", ("m1", "m1", "c", now, "resident@example.test", "Water leaking", "hash", "Maintenance", "[]", "[]", .8, "r", "case-1", "", now, "There is a leak in the kitchen."))
            db.execute("INSERT INTO case_messages(case_key,message_id,direction,occurred_at) VALUES(?,?,?,?)", ("case-1", "m1", "inbound", now))
        self.dispatch = MaintenanceDispatch(self.store, "gestion-velora")

    def tearDown(self):
        self.temp.cleanup()

    def test_existing_database_upgrades_without_losing_case(self):
        from velora_mailops import database
        old_path = Path(self.temp.name) / "old.db"
        migrations = database.SCHEMA_MIGRATIONS
        with patch.object(database, "SCHEMA_MIGRATIONS", migrations[:-1]):
            old = StateStore(str(old_path))
            with old.connect() as db:
                db.execute("""INSERT INTO cases(case_key,conversation_id,title,topic,request_type,status,owner,original_message_id,last_message_id,answered_summary,waiting_for,resolution_evidence,confidence,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", ("old-case", "old-conversation", "Existing case", "Maintenance", "contractor", "open", "", "m1", "m1", "", "", "", .8, now_iso(), now_iso()))
        upgraded = StateStore(str(old_path))
        self.assertEqual(upgraded.schema_versions()[-1]["version"], 20)
        self.assertEqual(MaintenanceDispatch(upgraded, "gestion-velora").review("old-case")["case"]["title"], "Existing case")

    def test_recommendation_references_message_and_exposes_unknowns(self):
        result = self.dispatch.review("case-1")
        self.assertEqual(result["recommendation"]["action"], "ask")
        self.assertIn("water", result["signals"])
        self.assertTrue(any("plombier" in option for option in result["recommendation"]["options"]))
        self.assertEqual(result["sources"][0]["message_id"], "m1")
        self.assertTrue(any("ne sont pas vérifiés" in note for note in result["limitations"]))

    def test_attachment_metadata_is_scoped_to_case_and_not_treated_as_inspected(self):
        now = now_iso()
        with self.store.connect() as db:
            db.execute("""INSERT INTO outlook_attachments(company_id,document_id,message_id,provider_attachment_id,file_name,reported_content_type,document_revision,first_seen_at,last_seen_at)
            VALUES(?,?,?,?,?,?,?,?,?)""", ("gestion-velora", "doc-1", "m1", "att-1", "photo.jpg", "image/jpeg", "rev-1", now, now))
        result = self.dispatch.review("case-1")
        self.assertEqual(result["attachments"][0]["file_name"], "photo.jpg")
        self.assertIsNone(result["attachments"][0]["inspected_at"])
        self.assertEqual(result["attachments"][0]["reconciliation_status"], "observed")

    def test_urgent_signal_needs_escalation_not_auto_dispatch(self):
        with self.store.connect() as db:
            db.execute("UPDATE messages SET body_preview=? WHERE id='m1'", ("Active leak and flooding",))
        recommendation = self.dispatch.review("case-1")["recommendation"]
        self.assertEqual(recommendation["action"], "escalate")
        self.assertEqual(recommendation["options"], [])

    def test_record_decision_and_outcome_are_separate_and_persisted(self):
        decision = self.dispatch.record("case-1", "decision", {"action": "dispatch", "system": "water", "building": "Enticy", "unit": "101", "urgency": "urgent", "trade": "plumber", "reason": "Operator reviewed", "source": "m1", "actor": "Operator"})
        self.dispatch.record("case-1", "outcome", {"decision_id": decision["id"], "outcome": "resolved", "finding": "Valve replaced", "evidence": "Contractor report", "actor": "Operator"})
        history = self.dispatch.review("case-1")["history"]
        self.assertEqual([item["type"] for item in history], ["outcome", "decision"])
        self.assertEqual(history[0]["data"]["finding"], "Valve replaced")
        self.assertEqual(history[1]["data"]["source"], "m1")
        self.assertEqual(history[1]["data"]["urgency"], "urgent")
        self.assertEqual(history[1]["data"]["trade"], "plumber")

    def test_related_decisions_require_same_explicit_building_and_system(self):
        with self.store.connect() as db:
            db.execute("""INSERT INTO cases(case_key,conversation_id,title,topic,request_type,status,owner,original_message_id,last_message_id,answered_summary,waiting_for,resolution_evidence,confidence,created_at,updated_at)
            SELECT 'case-2',conversation_id,title,topic,request_type,status,owner,original_message_id,last_message_id,answered_summary,waiting_for,resolution_evidence,confidence,created_at,updated_at FROM cases WHERE case_key='case-1'""")
        base = {"action": "ask", "system": "water", "building_id": "10000000-0000-4000-8000-000000000001", "reason": "Reviewed", "source": "message", "actor": "Operator"}
        self.dispatch.record("case-1", "decision", base)
        self.dispatch.record("case-2", "decision", {**base, "building_id": "20000000-0000-4000-8000-000000000002"})
        self.assertEqual(self.dispatch.review("case-1")["related_episodes"], [])
        decision = self.dispatch.record("case-2", "decision", base)
        with self.assertRaisesRegex(ValueError, "linked decision"):
            self.dispatch.record("case-1", "outcome", {"decision_id": decision["id"], "outcome": "resolved", "finding": "Done", "evidence": "Photo", "actor": "Operator"})
        self.dispatch.record("case-2", "outcome", {"decision_id": decision["id"], "outcome": "resolved", "finding": "Repaired", "evidence": "Report", "actor": "Operator"})
        related = self.dispatch.review("case-1")["related_episodes"][0]
        self.assertEqual(related["case_key"], "case-2")
        self.assertEqual(related["latest_outcome"]["data"]["finding"], "Repaired")

    def test_outcomes_require_evidence_and_unknown_cases_are_rejected(self):
        decision = self.dispatch.record("case-1", "decision", {"action": "ask", "system": "water", "reason": "Review", "source": "m1", "actor": "Operator"})
        with self.assertRaisesRegex(ValueError, "evidence"):
            self.dispatch.record("case-1", "outcome", {"decision_id": decision["id"], "outcome": "resolved", "finding": "Done", "actor": "Operator"})
        with self.assertRaisesRegex(ValueError, "linked decision"):
            self.dispatch.record("case-1", "outcome", {"decision_id": 999, "outcome": "resolved", "finding": "Done", "evidence": "Photo", "actor": "Operator"})
        with self.assertRaisesRegex(ValueError, "Unknown case"):
            self.dispatch.review("missing")
        self.assertEqual(len(self.dispatch.review("case-1")["history"]), 1)


class ManagerContextTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.gateway = Path(self.temp.name) / "cli.mjs"
        self.gateway.write_text("// fixture")
        self.building = "10000000-0000-4000-8000-000000000001"

    def tearDown(self):
        self.temp.cleanup()

    def test_only_selected_building_is_returned(self):
        def run(args, **kwargs):
            kind = args[args.index("--kind") + 1]
            body = {"source": "manager-syndicat", "kind": kind, "buildingId": self.building, "items": [{"id": kind, "building_id": self.building}], "hasMore": True}
            return Mock(returncode=0, stdout=json.dumps(body))
        with patch.dict("os.environ", {"MANAGER_DISPATCH_GATEWAY": str(self.gateway)}), patch("subprocess.run", side_effect=run) as invoke:
            result = manager_context(self.building)
        self.assertEqual(set(result["pages"]), {"requests", "work_orders", "equipment"})
        self.assertTrue(result["pages"]["equipment"]["has_more"])
        self.assertEqual(invoke.call_count, 3)
        self.assertTrue(all(self.building in call.args[0] for call in invoke.call_args_list))
        with patch.dict("os.environ", {"MANAGER_DISPATCH_GATEWAY": str(self.gateway), "MANAGER_DISPATCH_LOCAL_PREVIEW": "", "MANAGER_DISPATCH_LOCAL_CLIENT": ""}), patch("subprocess.run", side_effect=run) as next_page:
            result = manager_context(self.building, offset=25)
        self.assertEqual(result["offset"], 25)
        self.assertTrue(all(call.args[0][call.args[0].index("--offset") + 1] == "25" for call in next_page.call_args_list))

    def test_cross_building_response_is_rejected(self):
        body = {"source": "manager-syndicat", "kind": "requests", "buildingId": self.building, "items": [{"id": "other", "building_id": "20000000-0000-4000-8000-000000000002"}]}
        with patch.dict("os.environ", {"MANAGER_DISPATCH_GATEWAY": str(self.gateway)}), patch("subprocess.run", return_value=Mock(returncode=0, stdout=json.dumps(body))):
            with self.assertRaisesRegex(ValueError, "invalid building-scoped"):
                manager_context(self.building)

    def test_asset_history_is_bound_to_selected_asset_and_building(self):
        asset = "11000000-0000-4000-8000-000000000001"
        def run(args, **kwargs):
            if args[2] == "asset-history":
                body = {"source": "manager-syndicat", "buildingId": self.building, "asset": {"id": asset, "building_id": self.building, "name": "Pump"}, "history": {"items": [{"building_id": self.building, "equipment_id": asset, "description": "Inspected"}]}}
            else:
                kind = args[args.index("--kind") + 1]
                body = {"source": "manager-syndicat", "kind": kind, "buildingId": self.building, "items": []}
            return Mock(returncode=0, stdout=json.dumps(body))
        with patch.dict("os.environ", {"MANAGER_DISPATCH_GATEWAY": str(self.gateway)}), patch("subprocess.run", side_effect=run):
            result = manager_context(self.building, asset)
        self.assertEqual(result["asset_history"]["history"]["items"][0]["description"], "Inspected")

    def test_temporary_local_preview_batches_building_reads(self):
        preview = Path(self.temp.name) / "rehearse-existing-login.mjs"
        preview.write_text("// fixture")
        pages = {kind: {"kind": kind, "buildingId": self.building, "items": [{"id": kind, "building_id": self.building}], "hasMore": False} for kind in ("requests", "work_orders", "equipment")}
        body = {"source": "manager-syndicat", "buildingId": self.building, "pages": pages, "assetHistory": None}
        with patch.dict("os.environ", {"MANAGER_DISPATCH_LOCAL_PREVIEW": str(preview)}), patch("subprocess.run", return_value=Mock(returncode=0, stdout=json.dumps(body))) as run:
            result = manager_context(self.building)
        self.assertEqual(run.call_count, 1)
        self.assertIn("dispatch-context", run.call_args.args[0])
        self.assertEqual(result["source_label"], "Copie locale temporaire en lecture seule")
        self.assertEqual(result["pages"]["requests"]["items"][0]["id"], "requests")

    def test_temporary_preview_reports_insufficient_space(self):
        preview = Path(self.temp.name) / "rehearse-existing-login.mjs"
        preview.write_text("// fixture")
        with patch.dict("os.environ", {"MANAGER_DISPATCH_LOCAL_PREVIEW": str(preview)}), patch("subprocess.run", return_value=Mock(returncode=1, stdout="", stderr="ENOSPC")):
            with self.assertRaisesRegex(ValueError, "Insufficient disk space"):
                manager_context(self.building)

    def test_local_test_copy_uses_the_local_client_without_credentials_in_arguments(self):
        local = Path(self.temp.name) / "persistent-enticy-client.mjs"
        local.write_text("// fixture")
        def run(args, **kwargs):
            self.assertEqual(args[2], "cli")
            self.assertEqual(args[3], "list")
            kind = args[args.index("--kind") + 1]
            return Mock(returncode=0, stdout=json.dumps({"source": "manager-syndicat", "kind": kind, "buildingId": self.building, "items": []}))
        with patch.dict("os.environ", {"MANAGER_DISPATCH_LOCAL_CLIENT": str(local)}, clear=False), patch("subprocess.run", side_effect=run):
            result = manager_context(self.building)
        self.assertEqual(result["source_label"], "Copie locale de test Enticy")

    def test_configured_building_is_used_only_when_none_was_selected(self):
        def run(args, **kwargs):
            kind = args[args.index("--kind") + 1]
            return Mock(returncode=0, stdout=json.dumps({"source": "manager-syndicat", "kind": kind, "buildingId": self.building, "items": []}))
        with patch.dict("os.environ", {"MANAGER_DISPATCH_GATEWAY": str(self.gateway), "MANAGER_DISPATCH_LOCAL_PREVIEW": "", "MANAGER_DISPATCH_LOCAL_CLIENT": "", "MANAGER_DISPATCH_DEFAULT_BUILDING": self.building}), patch("subprocess.run", side_effect=run):
            result = manager_context("")
        self.assertEqual(result["building_id"], self.building)

    def test_unconfigured_gateway_reports_unavailability(self):
        with patch.dict("os.environ", {"MANAGER_DISPATCH_GATEWAY": ""}):
            with self.assertRaisesRegex(ValueError, "not configured"):
                manager_context(self.building)


if __name__ == "__main__":
    unittest.main()
