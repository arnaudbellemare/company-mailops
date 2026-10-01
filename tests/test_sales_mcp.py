import json
from datetime import datetime, timedelta, timezone
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from velora_mailops.crm_mcp import CRMIntegrationRegistry
from velora_mailops.database import StateStore
from velora_mailops.sales import SalesDealInput, SalesRecordService, SalesStageInput
from velora_mailops.sales_mcp import SalesMCPServer

from tests.company_os_fake import FakeCompanyOS


ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "tests" / "fixtures" / "crm" / "pipedrive-capabilities.json"


class SalesMCPContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "state.db"
        self.manifest = Path(self.temp.name) / "crm.json"
        self.state = StateStore(str(self.db))
        self.server = SalesMCPServer(self.state, crm_manifest=str(self.manifest))
        self.sequence = 0
        self.company_os = FakeCompanyOS().install(self)

    def tearDown(self):
        self.temp.cleanup()

    def request(self, method, params=None):
        self.sequence += 1
        value = {"jsonrpc": "2.0", "id": self.sequence, "method": method}
        if params is not None:
            value["params"] = params
        return self.server.handle(value)

    def call(self, name, arguments):
        response = self.request("tools/call", {"name": name, "arguments": arguments})
        self.assertNotIn("error", response)
        return response["result"]["structuredContent"]

    def seed_deals(self, count=3):
        sales = SalesRecordService(self.state)
        sales.create_pipeline(
            "Sales", [SalesStageInput("New", "new", 0, 0.1)], pipeline_id="sales",
        )
        for index in range(count):
            sales.create_deal(SalesDealInput(
                "Deal {}".format(index), "sales", "new",
                deal_id="deal-{}".format(index), owner_id="road-rep",
            ))

    def test_initialize_tools_resources_and_annotations_are_machine_readable(self):
        initialized = self.request("initialize", {"clientInfo": {"name": "Codex"}})["result"]
        self.assertEqual(initialized["protocolVersion"], "2025-03-26")
        tools = self.request("tools/list")["result"]["tools"]
        names = {item["name"] for item in tools}
        self.assertIn("sales_context_get", names)
        self.assertIn("sales_write_propose", names)
        self.assertIn("sales_sync_report", names)
        self.assertIn("sales_sync_conflicts_list", names)
        self.assertIn("call_session_propose", names)
        self.assertIn("call_transcript_append", names)
        self.assertIn("call_outcome_propose", names)
        propose = next(item for item in tools if item["name"] == "sales_write_propose")
        self.assertFalse(propose["annotations"]["readOnlyHint"])
        self.assertTrue(propose["annotations"]["idempotentHint"])
        self.assertFalse(propose["inputSchema"]["additionalProperties"])
        resources = self.request("resources/list")["result"]["resources"]
        self.assertIn("mailops://approvals/pending", {item["uri"] for item in resources})
        self.assertIn("mailops://sales/sync", {item["uri"] for item in resources})
        self.assertIn("mailops://sales/conflicts", {item["uri"] for item in resources})
        self.assertIn("mailops://calls/configuration", {item["uri"] for item in resources})
        self.assertIn("mailops://calls/recent", {item["uri"] for item in resources})
        templates = self.request("resources/templates/list")["result"]["resourceTemplates"]
        self.assertEqual(templates[0]["uriTemplate"], "mailops://sales/{entity_type}/{entity_id}")
        self.assertEqual(templates[1]["uriTemplate"], "mailops://calls/{call_id}")

    def test_sync_report_and_conflicts_are_read_only_and_tenant_scoped(self):
        report = self.call("sales_sync_report", {})
        self.assertEqual(report["company_id"], "gestion-velora")
        self.assertEqual(report["attempted"], 0)
        conflicts = self.call("sales_sync_conflicts_list", {})
        self.assertEqual(conflicts, {"company_id": "gestion-velora", "conflicts": []})
        resource = self.request("resources/read", {"uri": "mailops://sales/sync"})
        value = json.loads(resource["result"]["contents"][0]["text"])
        self.assertEqual(value["company_id"], "gestion-velora")

    def test_cursor_pagination_is_stable_and_tenant_scoped(self):
        self.seed_deals(3)
        first = self.call("sales_deals_list", {"limit": 2, "owner_id": "road-rep"})
        self.assertEqual(len(first["items"]), 2)
        self.assertTrue(first["has_more"])
        self.assertTrue(first["next_cursor"])
        second = self.call("sales_deals_list", {
            "limit": 2, "owner_id": "road-rep", "cursor": first["next_cursor"],
        })
        self.assertEqual(len(second["items"]), 1)
        self.assertFalse(second["has_more"])
        self.assertEqual(
            len({item["deal_id"] for item in first["items"] + second["items"]}), 3,
        )

    def test_context_resource_includes_provider_and_provenance_evidence(self):
        self.seed_deals(1)
        sales = SalesRecordService(self.state)
        sales.set_external_ref("pipedrive", "deal", "deal-0", "external-42")
        sales.record_provenance(
            "deal", "deal-0", "observed", "outlook", "message-1", {"field": "title"},
        )
        response = self.request("resources/read", {"uri": "mailops://sales/deal/deal-0"})
        value = json.loads(response["result"]["contents"][0]["text"])
        self.assertEqual(value["record"]["deal_id"], "deal-0")
        self.assertEqual(value["external_refs"][0]["external_id"], "external-42")
        self.assertEqual(value["evidence"][0]["source_id"], "message-1")

    def test_propose_approve_execute_is_exact_and_idempotent(self):
        proposal = self.call("sales_write_propose", {
            "operation_id": "capture-sam-1",
            "operation": "person.create",
            "input": {"display_name": "Sam Road"},
            "evidence": [{"type": "voice_note", "id": "note-1"}],
            "reason": "Create the reviewed prospect captured after a visit.",
        })
        self.assertEqual(proposal["status"], "pending")
        self.assertFalse(proposal["executed"])
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS total FROM sales_people")[0]["total"], 0)

        # A person approving some other input does not authorise this one: the grant
        # is keyed to the exact arguments, so the executor still gets approval_required.
        self.company_os.approve_action("sales.record.write", {
            **proposal["arguments"],
            "input": {**proposal["arguments"]["input"], "display_name": "Changed"},
        })
        refused = self.request("tools/call", {
            "name": "sales_approved_execute", "arguments": {"approval_id": proposal["approval_id"]},
        })
        self.assertEqual(refused["error"]["code"], -32011)
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS total FROM sales_people")[0]["total"], 0)

        self.company_os.approve_local(self.state, proposal["approval_id"], by="human:arnaud")
        first = self.call("sales_approved_execute", {"approval_id": proposal["approval_id"]})
        mirrored = self.state.rows(
            "SELECT status,company_os_decided_by,company_os_approval_request_id,company_os_consumed_at "
            "FROM approval_requests WHERE approval_id=?", (proposal["approval_id"],),
        )[0]
        self.assertEqual(mirrored["status"], "approved")
        self.assertEqual(mirrored["company_os_decided_by"], "human:arnaud")
        self.assertTrue(mirrored["company_os_approval_request_id"])
        self.assertTrue(mirrored["company_os_consumed_at"])
        second = self.call("sales_approved_execute", {"approval_id": proposal["approval_id"]})
        self.assertFalse(first["replayed"])
        self.assertTrue(second["replayed"])
        self.assertEqual(first["result"]["person_id"], second["result"]["person_id"])
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS total FROM sales_people")[0]["total"], 1)
        self.assertEqual(self.state.rows(
            "SELECT COUNT(*) AS total FROM mcp_operation_executions"
        )[0]["total"], 1)

    def test_operation_id_cannot_be_rebound_to_changed_arguments(self):
        self.call("sales_write_propose", {
            "operation_id": "same-operation", "operation": "person.create",
            "input": {"display_name": "First"}, "evidence": [], "reason": "Test",
        })
        response = self.request("tools/call", {"name": "sales_write_propose", "arguments": {
            "operation_id": "same-operation", "operation": "person.create",
            "input": {"display_name": "Second"}, "evidence": [], "reason": "Test",
        }})
        self.assertEqual(response["error"]["code"], -32009)

    def test_execute_without_a_company_os_grant_names_the_request_and_writes_nothing(self):
        proposal = self.call("sales_write_propose", {
            "operation_id": "not-approved", "operation": "person.create",
            "input": {"display_name": "No Write"}, "evidence": [], "reason": "Test",
        })
        response = self.request("tools/call", {
            "name": "sales_approved_execute", "arguments": {"approval_id": proposal["approval_id"]},
        })
        self.assertEqual(response["error"]["code"], -32011)
        self.assertTrue(response["error"]["data"]["company_os_approval_request_id"])
        self.assertIn("Company OS", response["error"]["message"])
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS total FROM sales_people")[0]["total"], 0)

    def test_unsupported_crm_operation_returns_fallbacks_before_execution(self):
        capabilities = json.loads(PROFILE.read_text())
        CRMIntegrationRegistry(str(self.manifest)).register({
            "id": "pipedrive", "display_name": "Pipedrive", "transport": "stdio",
            "command": "/usr/bin/true", "args": [],
            "env": {"PIPEDRIVE_ACCESS_TOKEN": "env:PIPEDRIVE_ACCESS_TOKEN"},
            "enabled": True, "capabilities": capabilities,
        })
        self.server = SalesMCPServer(self.state, crm_manifest=str(self.manifest))
        result = self.call("sales_crm_operation_plan", {
            "integration_id": "pipedrive", "entity": "document", "action": "create",
        })
        self.assertFalse(result["supported"])
        self.assertEqual(result["reason"], "explicitly_unsupported")
        self.assertIn("store_local_canonical_record", result["fallbacks"])

    def test_crm_resource_never_exposes_secret_references_or_values(self):
        capabilities = json.loads(PROFILE.read_text())
        CRMIntegrationRegistry(str(self.manifest)).register({
            "id": "pipedrive", "display_name": "Pipedrive", "transport": "stdio",
            "command": "/usr/bin/true", "args": [],
            "env": {"PIPEDRIVE_ACCESS_TOKEN": "keychain:MailOps CRM/pipedrive"},
            "enabled": False, "capabilities": capabilities,
        })
        self.server = SalesMCPServer(self.state, crm_manifest=str(self.manifest))
        response = self.request("resources/read", {"uri": "mailops://crm/integrations"})
        text = response["result"]["contents"][0]["text"]
        self.assertIn("PIPEDRIVE_ACCESS_TOKEN", text)
        self.assertNotIn("keychain:", text)
        self.assertNotIn("MailOps CRM", text)


class SalesMCPStdioTests(unittest.TestCase):
    def test_stdio_initialize_and_tool_discovery(self):
        with tempfile.TemporaryDirectory() as directory:
            command = [
                sys.executable, "-m", "velora_mailops.sales_mcp",
                "--db", str(Path(directory) / "state.db"),
                "--crm-manifest", str(Path(directory) / "crm.json"),
            ]
            process = subprocess.Popen(
                command, cwd=str(ROOT), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
                env={**os.environ, "PYTHONPATH": str(ROOT)},
            )
            try:
                requests = [
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                ]
                for value in requests:
                    process.stdin.write(json.dumps(value) + "\n")
                    process.stdin.flush()
                initialized = json.loads(process.stdout.readline())
                listed = json.loads(process.stdout.readline())
                self.assertEqual(initialized["result"]["serverInfo"]["name"], "company-mailops-sales")
                self.assertIn("sales_deals_list", {
                    item["name"] for item in listed["result"]["tools"]
                })
            finally:
                process.terminate()
                process.wait(timeout=5)
                for stream in (process.stdin, process.stdout, process.stderr):
                    stream.close()




class RoadLoopMCPTests(SalesMCPContractTests):
    """The road loop, reachable from a Claude or Codex session over MCP."""

    def seed_road(self):
        from velora_mailops.realestate import seed_pipeline
        from velora_mailops.sales import SalesPersonInput
        seed_pipeline(self.state, "gestion-velora", "tester")
        sales = SalesRecordService(self.state)
        person = sales.create_person(SalesPersonInput(display_name="Sarah Morin"))
        deal = sales.create_deal(SalesDealInput(
            "Condo Mackay", "pipeline-real-estate", "stage-showing",
            deal_id="deal-road", person_id=person["person_id"],
        ))
        return person, deal

    def approve_and_execute(self, proposal):
        self.company_os.approve_local(self.state, proposal["approval_id"], by="human:arnaud")
        return self.call("sales_approved_execute", {"approval_id": proposal["approval_id"]})

    def test_new_tools_are_listed_with_the_right_annotations(self):
        tools = {item["name"]: item for item in self.request("tools/list")["result"]["tools"]}
        for name in ("sales_followups_get", "sales_client_file_get", "sales_inquiries_list"):
            self.assertIn(name, tools)
            self.assertTrue(tools[name]["annotations"]["readOnlyHint"], name)
        operations = tools["sales_write_propose"]["inputSchema"]["properties"]["operation"]["enum"]
        for operation in ("deal.next_action", "visit.schedule", "visit.outcome"):
            self.assertIn(operation, operations)

    def test_next_action_rides_the_approval_loop_and_arms_the_deal(self):
        self.seed_road()
        proposal = self.call("sales_write_propose", {
            "operation_id": "op-arm-1", "operation": "deal.next_action",
            "input": {"deal_id": "deal-road", "action": "Call about the offer",
                      # Health is judged against the real clock; a fixed date goes overdue.
                      "due_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
                      "by": "Arnaud Bellemare"},
            "evidence": [{"type": "case", "id": "case-1"}],
            "reason": "Client asked for a call back",
        })
        self.assertEqual(proposal["status"], "pending")
        result = self.approve_and_execute(proposal)
        self.assertEqual(result["status"], "executed")
        followups = self.call("sales_followups_get", {})
        self.assertEqual(followups["counts"]["on_track"], 1)
        self.assertEqual(followups["deals"][0]["next_action"], "Call about the offer")

    def test_an_update_executes_even_though_the_deal_already_exists(self):
        # The create precheck answers "record exists" with the existing record;
        # for an update that would silently skip the write.
        self.seed_road()
        proposal = self.call("sales_write_propose", {
            "operation_id": "op-arm-2", "operation": "deal.next_action",
            "input": {"deal_id": "deal-road", "action": "Send new listings"},
            "evidence": [{"type": "operator", "id": "board"}], "reason": "Re-arm",
        })
        result = self.approve_and_execute(proposal)
        self.assertEqual(result["result"]["next_action"], "Send new listings")

    def test_visit_lifecycle_over_mcp_carries_the_calendar_ref(self):
        self.seed_road()
        booked = self.approve_and_execute(self.call("sales_write_propose", {
            "operation_id": "op-visit-1", "operation": "visit.schedule",
            "input": {"deal_id": "deal-road", "starts_at": "2026-07-23T14:00:00+00:00",
                      "address": "1160 Mackay #303",
                      "external_ref": "outlook-event-AAMkAD123", "by": "Arnaud Bellemare"},
            "evidence": [{"type": "message", "id": "inq-1"}], "reason": "Client confirmed",
        }))
        activity_id = booked["result"]["activity_id"]
        stored = self.state.rows(
            "SELECT external_activity_ref FROM sales_activities WHERE activity_id=?",
            (activity_id,))[0]
        self.assertEqual(stored["external_activity_ref"], "outlook-event-AAMkAD123")
        closed = self.approve_and_execute(self.call("sales_write_propose", {
            "operation_id": "op-visit-2", "operation": "visit.outcome",
            "input": {"activity_id": activity_id, "outcome": "liked",
                      "notes": "Wants to talk numbers", "by": "Arnaud Bellemare"},
            "evidence": [{"type": "visit", "id": activity_id}], "reason": "Post-visit",
        }))
        self.assertEqual(closed["result"]["status"], "done")
        self.assertIn("offer", closed["result"]["next_action"].lower())

    def test_deal_move_over_mcp_closes_and_reports(self):
        self.seed_road()
        result = self.approve_and_execute(self.call("sales_write_propose", {
            "operation_id": "op-move-1", "operation": "deal.move",
            "input": {"deal_id": "deal-road", "stage_id": "stage-closed-won",
                      "by": "Arnaud Bellemare"},
            "evidence": [{"type": "operator", "id": "voice"}], "reason": "Signed at the notary",
        }))
        self.assertEqual(result["result"]["status"], "won")

    def test_client_update_over_mcp(self):
        self.seed_road()
        sales = SalesRecordService(self.state)
        person_id = self.state.rows("SELECT person_id FROM sales_people")[0]["person_id"]
        sales.add_person_channel(person_id, "email", "sarah.morin@live.ca", primary=True)
        result = self.approve_and_execute(self.call("sales_write_propose", {
            "operation_id": "op-client-1", "operation": "client.update",
            "input": {"person_ref": "sarah.morin@live.ca",
                      "preferred_areas": "Rosemont, Villeray",
                      "phone": "514 555 1234", "by": "Arnaud Bellemare"},
            "evidence": [{"type": "call", "id": "voice-note"}],
            "reason": "She said she prefers Rosemont or Villeray",
        }))
        self.assertIn("preferred_areas", result["result"]["changed"])
        profile = self.call("sales_client_file_get", {"client": "sarah.morin@live.ca"})
        self.assertEqual(profile["person"]["preferred_areas"], ["Rosemont", "Villeray"])

    def test_client_update_requires_a_field(self):
        response = self.request("tools/call", {"name": "sales_write_propose", "arguments": {
            "operation_id": "op-client-2", "operation": "client.update",
            "input": {"person_ref": "x@y.com"}, "evidence": [], "reason": "x",
        }})
        self.assertIn("error", response)
        self.assertIn("at least one field", response["error"]["message"])

    def test_road_writes_never_default_the_record_id(self):
        response = self.request("tools/call", {"name": "sales_write_propose", "arguments": {
            "operation_id": "op-bad-1", "operation": "deal.next_action",
            "input": {"action": "Call"}, "evidence": [], "reason": "x",
        }})
        self.assertIn("error", response)
        self.assertIn("deal_id", response["error"]["message"])

    def test_a_bogus_outcome_is_refused_before_approval(self):
        response = self.request("tools/call", {"name": "sales_write_propose", "arguments": {
            "operation_id": "op-bad-2", "operation": "visit.outcome",
            "input": {"activity_id": "a-1", "outcome": "maybe"}, "evidence": [], "reason": "x",
        }})
        self.assertIn("error", response)
        self.assertIn("outcome", response["error"]["message"])

    def test_client_file_is_readable_and_unknown_clients_are_a_clean_error(self):
        self.seed_road()
        sales = SalesRecordService(self.state)
        sales.add_person_channel(
            self.state.rows("SELECT person_id FROM sales_people")[0]["person_id"],
            "email", "sarah.morin@live.ca", primary=True,
        )
        result = self.call("sales_client_file_get", {"client": "sarah.morin@live.ca"})
        self.assertEqual(result["person"]["display_name"], "Sarah Morin")
        self.assertEqual(len(result["deals"]), 1)
        response = self.request("tools/call", {
            "name": "sales_client_file_get", "arguments": {"client": "nobody@x.com"}})
        self.assertIn("error", response)


if __name__ == "__main__":
    unittest.main()
