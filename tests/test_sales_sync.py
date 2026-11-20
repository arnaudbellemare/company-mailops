import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from velora_mailops.crm import CRMCallResult
from velora_mailops.crm_mcp import CRMIntegrationRegistry
from velora_mailops.database import StateStore, now_iso
from velora_mailops.sales import SalesPersonInput, SalesRecordService
from velora_mailops.sales_sync import SalesSyncService, deterministic_id


ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "tests" / "fixtures" / "crm" / "pipedrive-capabilities.json"
MOCK_SERVER = ROOT / "tests" / "fixtures" / "mock_crm_mcp.py"


class SalesSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "state.db"))
        self.manifest = Path(self.temp.name) / "crm.json"
        CRMIntegrationRegistry(str(self.manifest)).register({
            "id": "pipedrive", "display_name": "Pipedrive", "transport": "stdio",
            "command": sys.executable, "args": [str(MOCK_SERVER), "pipedrive"],
            "env": {"PIPEDRIVE_ACCESS_TOKEN": "env:PIPEDRIVE_ACCESS_TOKEN"},
            "enabled": True, "capabilities": json.loads(PROFILE.read_text()),
        })
        self.sync = SalesSyncService(self.state, crm_manifest=str(self.manifest))

    def tearDown(self):
        self.temp.cleanup()

    def test_delta_replay_is_deterministic_and_advances_cursor_once_accounted(self):
        record = {
            "id": "pd-person-1", "name": "Road Client",
            "email": [{"value": "road@example.com"}],
            "_event_id": "event-person-1", "_version": "1",
        }
        first = self.sync.apply_delta_page("pipedrive", "person", [record], "cursor-1")
        replay = self.sync.apply_delta_page("pipedrive", "person", [record], "cursor-1")
        expected_id = deterministic_id("gestion-velora", "pipedrive", "person", "pd-person-1")
        self.assertTrue(first["advanced"])
        self.assertTrue(replay["results"][0]["replayed"])
        self.assertEqual(first["results"][0]["local_id"], expected_id)
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS value FROM sales_people")[0]["value"], 1)
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS value FROM sales_sync_operations")[0]["value"], 1)
        cursor = self.state.rows("SELECT * FROM sales_sync_cursors")[0]
        self.assertEqual(cursor["cursor"], "cursor-1")
        self.assertEqual(cursor["status"], "idle")

    def test_crm_document_metadata_sync_is_sanitized_and_replay_safe(self):
        record = {
            "id": "pd-file-42", "name": "Proposal 2207.pdf", "mime_type": "application/pdf",
            "size": 4096, "signed_url": "https://provider.test/private-token",
            "_event_id": "file-event-42", "_version": "1",
        }
        first = self.sync.apply_remote("pipedrive", "document", record)
        replay = self.sync.apply_remote("pipedrive", "document", record)
        self.assertEqual(first.status, "succeeded")
        self.assertTrue(replay.replayed)
        rows = self.state.rows("SELECT * FROM sales_documents")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["storage_provider"], "pipedrive")
        metadata = json.loads(rows[0]["metadata_json"])
        self.assertEqual(metadata["file_name"], "Proposal 2207.pdf")
        self.assertEqual(metadata["content_type"], "application/pdf")
        self.assertNotIn("signed_url", metadata)

    def test_email_identity_resolution_prevents_duplicate_person(self):
        sales = SalesRecordService(self.state)
        person = sales.create_person(SalesPersonInput(person_id="known-person", display_name="Known"))
        sales.add_person_channel(person["person_id"], "email", "same@example.com", primary=True)
        result = self.sync.apply_remote("pipedrive", "person", {
            "id": "external-known", "name": "Known Updated", "email": "same@example.com",
            "_event_id": "identity-event",
        }, "webhook")
        self.assertEqual(result.local_id, "known-person")
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS value FROM sales_people")[0]["value"], 1)
        reference = self.state.rows("SELECT * FROM sales_external_refs")[0]
        self.assertEqual(reference["external_id"], "external-known")

    def test_concurrent_edits_preserve_both_versions_until_reviewed(self):
        initial = {"id": "pd-conflict", "name": "Initial", "_event_id": "initial", "_version": "1"}
        first = self.sync.apply_remote("pipedrive", "person", initial)
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE sales_people SET display_name=?,updated_at=? WHERE company_id=? AND person_id=?",
                ("Local revision", now_iso(), "gestion-velora", first.local_id),
            )
        conflict = self.sync.apply_remote("pipedrive", "person", {
            "id": "pd-conflict", "name": "Remote revision", "_event_id": "remote-2", "_version": "2",
        }, "webhook")
        self.assertEqual(conflict.status, "conflict")
        row = self.state.rows("SELECT * FROM sales_sync_conflicts WHERE conflict_id=?", (conflict.conflict_id,))[0]
        self.assertEqual(json.loads(row["local_json"])["display_name"], "Local revision")
        self.assertEqual(json.loads(row["remote_json"])["name"], "Remote revision")
        resolved = self.sync.resolve_conflict(conflict.conflict_id, "accept_remote", "operator")
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(SalesRecordService(self.state).get("person", first.local_id)["display_name"], "Remote revision")

    def test_tombstone_and_webhook_replay_do_not_duplicate_deletion(self):
        created = self.sync.apply_remote("pipedrive", "person", {
            "id": "pd-delete", "name": "Delete Me", "_event_id": "create-delete",
        })
        tombstone = {
            "id": "pd-delete", "deleted": True, "_deleted_at": "2026-07-18T20:00:00+00:00",
            "_event_id": "delete-event", "_version": "2",
        }
        first = self.sync.apply_remote("pipedrive", "person", tombstone, "webhook")
        replay = self.sync.apply_remote("pipedrive", "person", tombstone, "webhook")
        self.assertEqual(first.status, "succeeded")
        self.assertTrue(replay.replayed)
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS value FROM sales_sync_tombstones")[0]["value"], 1)
        person = self.state.rows("SELECT * FROM sales_people WHERE person_id=?", (created.local_id,))[0]
        self.assertTrue(person["deleted_at"])

    def test_failed_page_is_accounted_and_does_not_advance_cursor(self):
        result = self.sync.apply_delta_page("pipedrive", "person", [{"name": "Missing ID"}], "unsafe-cursor")
        self.assertFalse(result["advanced"])
        cursor = self.state.rows("SELECT * FROM sales_sync_cursors")[0]
        self.assertEqual(cursor["cursor"], "")
        self.assertEqual(cursor["status"], "failed")
        self.assertEqual(self.sync.report("pipedrive")["attempted"], 1)
        self.assertEqual(self.sync.report("pipedrive")["operations"]["failed"], 1)

    def test_pipeline_and_stage_provider_ids_remain_stably_linked(self):
        pipeline = self.sync.apply_remote("pipedrive", "pipeline", {
            "id": 7, "name": "Road Sales", "_event_id": "pipeline-7", "_version": "1",
        })
        stage = self.sync.apply_remote("pipedrive", "stage", {
            "id": 11, "pipeline_id": 7, "name": "Site visit", "order_nr": 2,
            "deal_probability": 40, "_event_id": "stage-11", "_version": "1",
        })
        self.assertEqual(pipeline.status, "succeeded")
        self.assertEqual(stage.status, "succeeded")
        stage_record = SalesRecordService(self.state).get("stage", stage.local_id)
        self.assertEqual(stage_record["pipeline_id"], pipeline.local_id)
        self.assertEqual(stage_record["probability"], .4)
        self.assertEqual(self.state.rows(
            "SELECT COUNT(*) AS value FROM sales_external_refs WHERE entity_type IN ('pipeline','stage')"
        )[0]["value"], 2)

    def test_operation_id_cannot_be_rebound_to_changed_webhook_payload(self):
        first = self.sync.apply_remote("pipedrive", "person", {
            "id": "pd-stable", "name": "First", "_event_id": "immutable-event",
        }, "webhook")
        self.assertEqual(first.status, "succeeded")
        with self.assertRaises(ValueError):
            self.sync.apply_remote("pipedrive", "person", {
                "id": "pd-stable", "name": "Changed under same event", "_event_id": "immutable-event",
            }, "webhook")

    def test_failed_dependency_can_retry_from_durable_input(self):
        failed = self.sync.apply_remote("pipedrive", "stage", {
            "id": 91, "pipeline_id": 77, "name": "Waiting stage",
            "_event_id": "stage-before-pipeline", "_version": "1",
        })
        self.assertEqual(failed.status, "failed")
        operation = self.state.rows(
            "SELECT * FROM sales_sync_operations WHERE operation_id=?", (failed.operation_id,)
        )[0]
        self.assertEqual(json.loads(operation["input_json"])["name"], "Waiting stage")
        self.sync.apply_remote("pipedrive", "pipeline", {
            "id": 77, "name": "Now available", "_event_id": "pipeline-after-stage",
        })
        retried = self.sync.retry(failed.operation_id)
        self.assertEqual(retried["result"]["status"], "succeeded")
        operation = self.state.rows(
            "SELECT * FROM sales_sync_operations WHERE operation_id=?", (failed.operation_id,)
        )[0]
        self.assertEqual(operation["attempts"], 2)

    def test_webhook_requires_verification_and_replays_by_event_id(self):
        record = {"id": "pd-hook", "name": "Webhook Client"}
        with self.assertRaises(PermissionError):
            self.sync.ingest_webhook("pipedrive", "person", "hook-1", record)
        first = self.sync.ingest_webhook(
            "pipedrive", "person", "hook-1", record, verified=True,
        )
        replay = self.sync.ingest_webhook(
            "pipedrive", "person", "hook-1", record, verified=True,
        )
        self.assertEqual(first.status, "succeeded")
        self.assertTrue(replay.replayed)

    def test_pull_uses_saved_cursor_and_provider_next_cursor(self):
        self.sync._set_cursor("pipedrive", "person", "idle", cursor="cursor-old")
        self.sync.connector.call = Mock(return_value=CRMCallResult(
            "pipedrive", "pipedrive_list_persons", True, True,
            {"structuredContent": {
                "data": [{"id": "pd-pull", "name": "Pulled", "_event_id": "pull-event"}],
                "additional_data": {"next_cursor": "cursor-new"},
            }},
        ))
        pulled = self.sync.pull("pipedrive", "person", 25)
        self.assertTrue(pulled["advanced"])
        arguments = self.sync.connector.call.call_args.args[2]
        self.assertEqual(arguments, {"limit": 25, "cursor": "cursor-old"})
        cursor = self.state.rows("SELECT * FROM sales_sync_cursors")[0]
        self.assertEqual(cursor["cursor"], "cursor-new")

    def test_identical_provider_events_remain_isolated_by_company(self):
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO companies(
                company_id,display_name,primary_mailbox,default_language,timezone,memory_provider,
                data_region,status,settings_json,created_at,updated_at)
                SELECT 'second-company','Second Company','sales@second.example','en',timezone,
                memory_provider,data_region,'active','{}',created_at,updated_at
                FROM companies WHERE company_id='gestion-velora'"""
            )
        other = SalesSyncService(
            self.state, company_id="second-company", crm_manifest=str(self.manifest),
        )
        record = {"id": "shared-external", "name": "Shared Name", "_event_id": "shared-event"}
        first = self.sync.apply_remote("pipedrive", "person", record)
        second = other.apply_remote("pipedrive", "person", record)
        self.assertNotEqual(first.local_id, second.local_id)
        refs = self.state.rows(
            "SELECT company_id,local_id FROM sales_external_refs WHERE external_id='shared-external' ORDER BY company_id"
        )
        self.assertEqual({row["company_id"] for row in refs}, {"gestion-velora", "second-company"})
        self.assertEqual(len(refs), 2)

    @patch.dict(os.environ, {"PIPEDRIVE_ACCESS_TOKEN": "fixture-token"})
    def test_approved_outbound_retry_executes_provider_once(self):
        inbound = self.sync.apply_remote("pipedrive", "person", {
            "id": "pd-out", "name": "Outbound Client", "_event_id": "out-initial",
        })
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE sales_people SET display_name=?,updated_at=? WHERE company_id=? AND person_id=?",
                ("Outbound Revised", now_iso(), "gestion-velora", inbound.local_id),
            )
        operation = self.sync.enqueue_outbound(
            "pipedrive", "person", inbound.local_id, operation_id="stable-outbound-operation",
        )
        proposed = self.sync.execute_outbound(operation["operation_id"])
        approval_id = proposed["approval_id"]
        approval = self.state.rows("SELECT * FROM approval_requests WHERE approval_id=?", (approval_id,))[0]
        self.sync.connector.supervisor.decide(
            approval_id, True, "operator", json.loads(approval["arguments_json"]),
        )
        executed = self.sync.execute_outbound(operation["operation_id"], approval_id)
        replay = self.sync.execute_outbound(operation["operation_id"], approval_id)
        self.assertTrue(executed["executed"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS value FROM crm_tool_executions")[0]["value"], 1)
        report = self.sync.report("pipedrive")
        self.assertEqual(report["operations"]["succeeded"], 2)  # inbound + outbound
        self.assertEqual(report["attempted"], 2)


if __name__ == "__main__":
    unittest.main()
