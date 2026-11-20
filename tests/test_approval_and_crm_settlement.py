"""Approvals are decided only by a person, expire, and CRM writes never replay.

Covers the two mailops P0s from the 2026-09-29 Company OS systems review:
G1 (agents could approve their own proposals, with no expiry) and T1 (a CRM
claim was deleted after a failed dispatch, so the write could apply twice).
"""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from velora_mailops import cli
from velora_mailops.crm import CRMConnector
from velora_mailops.crm_mcp import CRMIntegrationRegistry
from velora_mailops.database import StateStore
from velora_mailops.sales_mcp import SalesMCPServer


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "crm"
MOCK_SERVER = ROOT / "tests" / "fixtures" / "mock_crm_mcp.py"


def past(seconds=60):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


class HumanOnlyApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "state.db"
        self.state = StateStore(str(self.db))
        self.server = SalesMCPServer(self.state, crm_manifest=str(Path(self.temp.name) / "crm.json"))

    def tearDown(self):
        self.temp.cleanup()

    def request(self, method, params=None):
        return self.server.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

    def propose(self, operation_id="p0-person"):
        response = self.request("tools/call", {"name": "sales_write_propose", "arguments": {
            "operation_id": operation_id, "operation": "person.create",
            "input": {"display_name": "Sam Road"},
            "evidence": [{"type": "voice_note", "id": "note-1"}],
            "reason": "Create the reviewed prospect.",
        }})
        self.assertNotIn("error", response)
        return response["result"]["structuredContent"]

    def status(self, approval_id):
        return self.state.rows(
            "SELECT status FROM approval_requests WHERE approval_id=?", (approval_id,)
        )[0]["status"]

    def test_mcp_surface_has_no_decision_tool(self):
        tools = {item["name"] for item in self.request("tools/list")["result"]["tools"]}
        self.assertNotIn("sales_approval_decide", tools, "agents must not see a tool that approves")
        proposal = self.propose()
        response = self.request("tools/call", {"name": "sales_approval_decide", "arguments": {
            "approval_id": proposal["approval_id"], "approve": True,
            "decided_by": "owner", "arguments": proposal["arguments"],
        }})
        self.assertIn("error", response, "the removed tool must not be callable by name")
        self.assertEqual(self.status(proposal["approval_id"]), "pending")

    def test_agent_role_cannot_decide(self):
        proposal = self.propose()
        for role in ("operations-manager", "finance-controller"):
            with self.assertRaises(ValueError, msg=role):
                self.server.supervisor.decide(proposal["approval_id"], True, role, proposal["arguments"])
        self.assertEqual(self.status(proposal["approval_id"]), "pending")

    def test_request_carries_a_deadline(self):
        proposal = self.propose()
        expires_at = self.state.rows(
            "SELECT expires_at FROM approval_requests WHERE approval_id=?", (proposal["approval_id"],)
        )[0]["expires_at"]
        deadline = datetime.fromisoformat(expires_at)
        self.assertGreater(deadline, datetime.now(timezone.utc) + timedelta(hours=23))
        self.assertLess(deadline, datetime.now(timezone.utc) + timedelta(hours=25))

    def test_expired_request_cannot_be_approved(self):
        proposal = self.propose()
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE approval_requests SET expires_at=? WHERE approval_id=?", (past(), proposal["approval_id"]),
            )
        with self.assertRaises(ValueError):
            self.server.supervisor.decide(proposal["approval_id"], True, "operator", proposal["arguments"])
        self.assertEqual(self.status(proposal["approval_id"]), "expired")

    def test_expired_approval_cannot_execute(self):
        proposal = self.propose()
        self.server.supervisor.decide(proposal["approval_id"], True, "operator", proposal["arguments"])
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE approval_requests SET expires_at=? WHERE approval_id=?", (past(), proposal["approval_id"]),
            )
        response = self.request("tools/call", {
            "name": "sales_approved_execute", "arguments": {"approval_id": proposal["approval_id"]},
        })
        self.assertIn("error", response)
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS total FROM sales_people")[0]["total"], 0)

    def test_cli_decision_requires_an_interactive_terminal(self):
        proposal = self.propose()
        argv = [
            "--db", str(self.db), "approval-decide", "--id", proposal["approval_id"],
            "--by", "Arnaud Bellemare", "--arguments", json.dumps(proposal["arguments"]), "--approve",
        ]
        with patch.object(sys.stdin, "isatty", return_value=False):
            self.assertEqual(cli.main(argv), 2)
        self.assertEqual(self.status(proposal["approval_id"]), "pending")

        with patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stdout, "isatty", return_value=True), \
                patch("builtins.input", return_value="yes"):
            self.assertEqual(cli.main(argv), 2)
        self.assertEqual(self.status(proposal["approval_id"]), "pending", "a vague answer decides nothing")

        with patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stdout, "isatty", return_value=True), \
                patch("builtins.input", return_value=proposal["approval_id"]):
            cli.main(argv)
        self.assertEqual(self.status(proposal["approval_id"]), "approved")
        audit = self.state.rows(
            "SELECT after_json FROM audit_events WHERE action='agent.approval.decide' AND entity_id=?",
            (proposal["approval_id"],),
        )
        self.assertEqual(json.loads(audit[0]["after_json"])["channel"], "cli-interactive")


class FakeClient:
    """Stands in for the provider's stdio MCP and counts dispatched calls."""

    calls = 0
    outcome = None

    def __init__(self, integration, timeout):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def call(self, tool_name, arguments):
        FakeClient.calls += 1
        if isinstance(FakeClient.outcome, BaseException):
            raise FakeClient.outcome
        return FakeClient.outcome


class CRMClaimSettlementTests(unittest.TestCase):
    ARGUMENTS = {"id": 42, "title": "Approved revision"}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        manifest = Path(self.temp.name) / "crm-integrations.json"
        CRMIntegrationRegistry(str(manifest)).register({
            "id": "pipedrive", "display_name": "Pipedrive", "transport": "stdio",
            "command": sys.executable, "args": [str(MOCK_SERVER), "pipedrive"],
            "env": {"PIPEDRIVE_ACCESS_TOKEN": "env:PIPEDRIVE_ACCESS_TOKEN"}, "enabled": True,
            "capabilities": json.loads((FIXTURES / "pipedrive-capabilities.json").read_text()),
        })
        self.state = StateStore(str(Path(self.temp.name) / "state.db"))
        self.connector = CRMConnector(self.state, manifest=str(manifest))
        FakeClient.calls = 0
        patcher = patch("velora_mailops.crm.MCPStdioClient", FakeClient)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def approved(self):
        proposal = self.connector.call("pipedrive", "pipedrive_update_deal", self.ARGUMENTS)
        self.connector.supervisor.decide(
            proposal.approval_id, True, "operator", proposal.result["approval_arguments"],
        )
        return proposal.approval_id

    def execute(self, approval_id):
        return self.connector.call(
            "pipedrive", "pipedrive_update_deal", self.ARGUMENTS, approval_id=approval_id, timeout=5,
        )

    def receipt(self, approval_id):
        return self.state.rows("SELECT * FROM crm_tool_executions WHERE approval_id=?", (approval_id,))[0]

    def test_unknown_outcome_is_never_replayed(self):
        approval_id = self.approved()
        FakeClient.outcome = TimeoutError("provider did not answer in 5s")
        with self.assertRaises(TimeoutError):
            self.execute(approval_id)
        self.assertEqual(self.receipt(approval_id)["status"], "reconcile_required")
        FakeClient.outcome = {"content": [{"type": "text", "text": "ok"}]}
        with self.assertRaises(RuntimeError):
            self.execute(approval_id)
        self.assertEqual(FakeClient.calls, 1, "the retry must not reach the provider again")

    def test_provider_error_closes_the_approval(self):
        approval_id = self.approved()
        FakeClient.outcome = {"isError": True, "content": [{"type": "text", "text": "rejected"}]}
        with self.assertRaises(RuntimeError):
            self.execute(approval_id)
        self.assertEqual(self.receipt(approval_id)["status"], "failed")
        with self.assertRaises(RuntimeError):
            self.execute(approval_id)
        self.assertEqual(FakeClient.calls, 1)

    def test_abandoned_claim_becomes_reconcile_required(self):
        approval_id = self.approved()
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO crm_tool_executions(approval_id,company_id,integration_id,tool_name,
                arguments_hash,result_json,executed_at,status)
                SELECT approval_id,company_id,'pipedrive','pipedrive_update_deal',arguments_hash,'',?,'claimed'
                FROM approval_requests WHERE approval_id=?""",
                (past(3600), approval_id),
            )
        with self.assertRaises(RuntimeError):
            self.execute(approval_id)
        self.assertEqual(self.receipt(approval_id)["status"], "reconcile_required")
        self.assertEqual(FakeClient.calls, 0)

    def test_person_settles_an_unknown_outcome(self):
        approval_id = self.approved()
        FakeClient.outcome = ConnectionResetError("pipe closed")
        with self.assertRaises(ConnectionResetError):
            self.execute(approval_id)
        with self.assertRaises(ValueError):
            self.connector.reconcile(approval_id, True, "operator", "")
        settled = self.connector.reconcile(approval_id, True, "operator", "Deal 42 shows the new title")
        self.assertEqual(settled["status"], "succeeded")
        replay = self.execute(approval_id)
        self.assertTrue(replay.replayed)
        self.assertEqual(FakeClient.calls, 1)

        second = self.approved()
        FakeClient.outcome = ConnectionResetError("pipe closed")
        with self.assertRaises(ConnectionResetError):
            self.execute(second)
        self.connector.reconcile(second, False, "operator", "Deal 42 unchanged")
        self.assertEqual(self.receipt(second)["status"], "not_applied")
        with self.assertRaises(RuntimeError):
            self.execute(second)
        self.assertEqual(FakeClient.calls, 2)

    def test_success_still_replays_once(self):
        approval_id = self.approved()
        FakeClient.outcome = {"content": [{"type": "text", "text": "ok"}]}
        first = self.execute(approval_id)
        second = self.execute(approval_id)
        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertEqual(self.receipt(approval_id)["status"], "succeeded")
        self.assertEqual(FakeClient.calls, 1)


class MigrationTests(unittest.TestCase):
    def test_legacy_open_claim_and_pending_approval_are_upgraded(self):
        from velora_mailops import database

        from velora_mailops import database
        from velora_mailops.agents import AgentSupervisor

        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / "legacy.db")
            legacy = tuple(item for item in database.SCHEMA_MIGRATIONS if item[0] != 15)
            with patch.object(database, "SCHEMA_MIGRATIONS", legacy):
                state = StateStore(path)
                AgentSupervisor(state)
                with state.connect() as connection:
                    for approval_id, status in (("legacy-pending", "pending"), ("legacy-done", "rejected")):
                        connection.execute(
                            """INSERT INTO approval_requests(approval_id,company_id,role_id,action,risk_level,
                            arguments_json,arguments_hash,evidence_json,reason,status,requested_at)
                            VALUES(?,'gestion-velora','operations-manager','crm.tool.call','high',
                            '{}','h','[]','r',?,'2026-09-01T00:00:00+00:00')""",
                            (approval_id, status),
                        )
                    connection.execute(
                        """INSERT INTO crm_tool_executions(approval_id,company_id,integration_id,tool_name,
                        arguments_hash,result_json,executed_at)
                        VALUES('legacy-pending','gestion-velora','pipedrive','t','h','','2026-09-01T00:00:00+00:00')"""
                    )
            upgraded = StateStore(path)
            self.assertIn(15, [row["version"] for row in upgraded.schema_versions()])
            approvals = {
                row["approval_id"]: row["expires_at"]
                for row in upgraded.rows("SELECT approval_id,expires_at FROM approval_requests")
            }
            self.assertGreater(
                datetime.fromisoformat(approvals["legacy-pending"]), datetime.now(timezone.utc),
                "an in-flight request gets a fresh deadline, not an instant expiry",
            )
            self.assertIsNone(approvals["legacy-done"])
            claim = upgraded.rows("SELECT status FROM crm_tool_executions WHERE approval_id='legacy-pending'")[0]
            self.assertEqual(claim["status"], "reconcile_required")


if __name__ == "__main__":
    unittest.main()
