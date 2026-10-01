"""Approvals are decided in Company OS by a person, expire, and CRM writes never replay.

Covers the two mailops P0s from the 2026-09-29 Company OS systems review:
G1 (agents could approve their own proposals, with no expiry) and T1 (a CRM
claim was deleted after a failed dispatch, so the write could apply twice).
Approval authority now lives in Company OS: the local row is only a mirror.
"""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from io import StringIO
from unittest.mock import patch

from tests.company_os_fake import FakeCompanyOS
from velora_mailops import cli
from velora_mailops.company_os_approvals import CompanyOSApprovalPending
from velora_mailops.crm import CRMConnector
from velora_mailops.crm_mcp import CRMIntegrationRegistry
from velora_mailops.database import StateStore
from velora_mailops.sales_mcp import SalesMCPServer


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "crm"
MOCK_SERVER = ROOT / "tests" / "fixtures" / "mock_crm_mcp.py"


def past(seconds=60):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


class CompanyOSApprovalTests(unittest.TestCase):
    """The local approval row is a mirror; only a Company OS human grant authorises."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "state.db"
        self.state = StateStore(str(self.db))
        self.server = SalesMCPServer(self.state, crm_manifest=str(Path(self.temp.name) / "crm.json"))
        self.company_os = FakeCompanyOS().install(self)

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

    def execute(self, approval_id):
        return self.request("tools/call", {
            "name": "sales_approved_execute", "arguments": {"approval_id": approval_id},
        })

    def people(self):
        return self.state.rows("SELECT COUNT(*) AS total FROM sales_people")[0]["total"]

    def row(self, approval_id):
        return self.state.rows("SELECT * FROM approval_requests WHERE approval_id=?", (approval_id,))[0]

    def test_mcp_surface_has_no_decision_tool(self):
        tools = {item["name"] for item in self.request("tools/list")["result"]["tools"]}
        self.assertNotIn("sales_approval_decide", tools, "agents must not see a tool that approves")
        proposal = self.propose()
        response = self.request("tools/call", {"name": "sales_approval_decide", "arguments": {
            "approval_id": proposal["approval_id"], "approve": True,
            "decided_by": "owner", "arguments": proposal["arguments"],
        }})
        self.assertIn("error", response, "the removed tool must not be callable by name")
        self.assertEqual(self.row(proposal["approval_id"])["status"], "pending")

    def test_a_locally_forged_approval_does_not_execute(self):
        """Writing status=approved into the user-owned file proves nothing."""
        proposal = self.propose()
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE approval_requests SET status='approved',decided_by='owner',decided_at='2026-01-01' "
                "WHERE approval_id=?", (proposal["approval_id"],),
            )
        response = self.execute(proposal["approval_id"])
        self.assertEqual(response["error"]["code"], -32011)
        self.assertEqual(self.people(), 0)
        self.assertEqual(self.company_os.granted_count(), 0)

    def test_agent_importing_the_supervisor_has_no_way_to_approve(self):
        from velora_mailops.agents import AgentSupervisor

        self.assertFalse(hasattr(AgentSupervisor, "decide"), "no local approve path may exist")
        proposal = self.propose()
        self.assertEqual(self.row(proposal["approval_id"])["status"], "pending")
        self.assertEqual(self.execute(proposal["approval_id"])["error"]["code"], -32011)
        self.assertEqual(self.people(), 0)

    def test_human_grant_executes_exactly_once_and_is_mirrored(self):
        proposal = self.propose()
        pending = self.execute(proposal["approval_id"])
        self.assertEqual(pending["error"]["code"], -32011)
        self.assertEqual(self.people(), 0)
        self.company_os.approve_local(self.state, proposal["approval_id"], by="human:arnaud")
        done = self.execute(proposal["approval_id"])["result"]["structuredContent"]
        self.assertFalse(done["replayed"])
        self.assertEqual(self.people(), 1)
        replay = self.execute(proposal["approval_id"])["result"]["structuredContent"]
        self.assertTrue(replay["replayed"])
        self.assertEqual(self.people(), 1)
        self.assertEqual(self.company_os.granted_count(), 1, "the replay must not consume a second grant")
        row = self.row(proposal["approval_id"])
        self.assertEqual((row["status"], row["company_os_decided_by"], row["decided_by"]), ("approved", "human:arnaud", "human:arnaud"))

    def test_company_os_rejection_refuses_and_is_mirrored(self):
        proposal = self.propose()
        self.company_os.reject(self.company_os.key_for("sales.record.write", proposal["arguments"]), by="human:arnaud")
        response = self.execute(proposal["approval_id"])
        self.assertEqual(response["error"]["code"], -32012)
        self.assertEqual(self.people(), 0)
        self.assertEqual(self.row(proposal["approval_id"])["status"], "rejected")
        # A rejected row stays refused even if someone later approves the key.
        self.company_os.approve_local(self.state, proposal["approval_id"])
        self.assertIn("error", self.execute(proposal["approval_id"]))
        self.assertEqual(self.people(), 0)

    def test_company_os_failure_fails_closed(self):
        proposal = self.propose()
        for override in ((500, {"status": "boom"}), (200, {"status": "allowed"}), (404, {})):
            self.company_os.override = override
            response = self.execute(proposal["approval_id"])
            self.assertEqual(response["error"]["code"], -32013, override)
            self.assertEqual(self.people(), 0)

    def test_expired_request_cannot_ask_for_a_grant(self):
        proposal = self.propose()
        self.company_os.approve_local(self.state, proposal["approval_id"])
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE approval_requests SET expires_at=? WHERE approval_id=?", (past(), proposal["approval_id"]),
            )
        response = self.execute(proposal["approval_id"])
        self.assertIn("error", response)
        self.assertEqual(self.people(), 0)
        self.assertEqual(self.company_os.posts, [], "an expired proposal never reaches Company OS")

    def test_request_carries_a_deadline(self):
        proposal = self.propose()
        deadline = datetime.fromisoformat(self.row(proposal["approval_id"])["expires_at"])
        self.assertGreater(deadline, datetime.now(timezone.utc) + timedelta(hours=23))
        self.assertLess(deadline, datetime.now(timezone.utc) + timedelta(hours=25))

    def test_cli_approval_decide_no_longer_decides(self):
        proposal = self.propose()
        argv = [
            "--db", str(self.db), "approval-decide", "--id", proposal["approval_id"],
            "--by", "Arnaud Bellemare", "--approve",
        ]
        for tty in (False, True):
            with patch.object(sys.stdin, "isatty", return_value=tty), \
                    patch.object(sys.stdout, "isatty", return_value=tty), \
                    patch("builtins.input", return_value="APPROVE"), \
                    patch("sys.stderr", new_callable=StringIO) as err:
                code = cli.main(argv)
            self.assertNotEqual(code, 0)
            self.assertIn("Company OS", err.getvalue())
            self.assertEqual(self.row(proposal["approval_id"])["status"], "pending")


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
        self.company_os = FakeCompanyOS().install(self)
        patcher = patch("velora_mailops.crm.MCPStdioClient", FakeClient)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def approved(self):
        proposal = self.connector.call("pipedrive", "pipedrive_update_deal", self.ARGUMENTS)
        self.company_os.approve_local(self.state, proposal.approval_id)
        return proposal.approval_id

    def execute(self, approval_id):
        return self.connector.call(
            "pipedrive", "pipedrive_update_deal", self.ARGUMENTS, approval_id=approval_id, timeout=5,
        )

    def receipt(self, approval_id):
        return self.state.rows("SELECT * FROM crm_tool_executions WHERE approval_id=?", (approval_id,))[0]

    def test_crm_write_without_a_human_grant_never_reaches_the_provider(self):
        proposal = self.connector.call("pipedrive", "pipedrive_update_deal", self.ARGUMENTS)
        FakeClient.outcome = {"content": [{"type": "text", "text": "ok"}]}
        # Forging the local row does not help: only the Company OS grant authorises.
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE approval_requests SET status='approved',decided_by='operator' WHERE approval_id=?",
                (proposal.approval_id,),
            )
        with self.assertRaises(CompanyOSApprovalPending):
            self.execute(proposal.approval_id)
        self.assertEqual(FakeClient.calls, 0)
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS n FROM crm_tool_executions")[0]["n"], 0)
        self.company_os.approve_local(self.state, proposal.approval_id, by="human:arnaud")
        self.assertTrue(self.execute(proposal.approval_id).executed)
        self.assertEqual(FakeClient.calls, 1)
        self.assertEqual(self.company_os.granted_count(), 1)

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
        # Settling is itself protected: a free-text "operator" cannot do it.
        with self.assertRaises(CompanyOSApprovalPending):
            self.connector.reconcile(approval_id, True, "operator", "Deal 42 shows the new title")
        self.assertEqual(self.receipt(approval_id)["status"], "reconcile_required")
        self.company_os.approve_action("crm.reconcile", {
            "approval_id": approval_id, "applied": True, "note": "Deal 42 shows the new title",
        }, by="human:arnaud")
        settled = self.connector.reconcile(approval_id, True, "operator", "Deal 42 shows the new title")
        self.assertEqual(settled["status"], "succeeded")
        self.assertEqual(settled["result"]["decided_by"], "human:arnaud")
        replay = self.execute(approval_id)
        self.assertTrue(replay.replayed)
        self.assertEqual(FakeClient.calls, 1)

        second = self.approved()
        FakeClient.outcome = ConnectionResetError("pipe closed")
        with self.assertRaises(ConnectionResetError):
            self.execute(second)
        self.company_os.approve_action("crm.reconcile", {
            "approval_id": second, "applied": False, "note": "Deal 42 unchanged",
        })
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
