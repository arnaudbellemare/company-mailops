import getpass
import json
import os
import pty
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from velora_mailops.agents import AgentSupervisor
from velora_mailops.database import StateStore
from velora_mailops.sales_mcp import SalesMCPServer


REPO_ROOT = Path(__file__).resolve().parents[2]
COMPANY = "gestion-velora"
EXACT = {"operation_id": "operation-test", "operation": "person.create", "input": {"name": "Test Person"}}
PROMPT = b"Type the approval id"


def cli_argv(db: str, approval_id: str, approve: bool = True):
    argv = [
        sys.executable, "-m", "velora_mailops", "--db", db, "--company", COMPANY,
        "approval-decide", "--id", approval_id, "--arguments", json.dumps(EXACT), "--by", "Test Operator",
    ]
    return argv + (["--approve"] if approve else [])


def child_env():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    return env


def run_in_pty(argv, typed: str, timeout: float = 60.0):
    """Run argv with stdin/stdout/stderr on a real pseudo-terminal and answer the prompt."""
    master, slave = pty.openpty()
    proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=child_env(), cwd=str(REPO_ROOT))
    os.close(slave)
    output = b""
    answered = False
    deadline = time.monotonic() + timeout
    try:
        while True:
            if time.monotonic() > deadline:
                proc.kill()
                raise AssertionError("approval-decide did not finish under a pty: {!r}".format(output[-500:]))
            ready, _, _ = select.select([master], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                output += chunk
                if not answered and PROMPT in output:
                    os.write(master, typed.encode("utf-8") + b"\n")
                    answered = True
            elif proc.poll() is not None:
                break
        proc.wait(timeout=10)
    finally:
        os.close(master)
    return proc.returncode, output.decode("utf-8", errors="replace"), answered


class ApprovalDecideGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "mailops.db")
        self.state = StateStore(self.db)
        self.approval_id = AgentSupervisor(self.state, COMPANY).request_approval(
            "operations-manager", "sales.record.write", EXACT, [{"source": "test"}], "test proposal", "high",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def approval_status(self):
        return self.state.rows("SELECT status FROM approval_requests WHERE approval_id=?", (self.approval_id,))[0]["status"]

    def decide_audit_rows(self):
        return self.state.rows(
            "SELECT actor,after_json FROM audit_events WHERE action='agent.approval.decide' AND entity_id=?",
            (self.approval_id,),
        )

    def test_mcp_tool_listing_has_no_approval_deciding_tool(self):
        server = SalesMCPServer(self.state, COMPANY)
        listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [tool["name"] for tool in listed["result"]["tools"]]
        self.assertIn("sales_write_propose", names, "listing should still carry the propose tool")
        deciders = [name for name in names if "decide" in name or name.endswith("_approve")]
        self.assertEqual(deciders, [], "an MCP caller must not be able to decide approvals: {}".format(deciders))

        called = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "sales_approval_decide",
            "arguments": {"approval_id": self.approval_id, "approve": True, "decided_by": "agent", "arguments": EXACT},
        }})
        self.assertEqual(called.get("error", {}).get("code"), -32601, "removed tool must be unknown: {}".format(called))
        self.assertEqual(self.approval_status(), "pending")

    def test_cli_decide_without_tty_refuses(self):
        result = subprocess.run(
            cli_argv(self.db, self.approval_id), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, input=(self.approval_id + "\n").encode("utf-8"),
            env=child_env(), cwd=str(REPO_ROOT), timeout=60,
        )
        stderr = result.stderr.decode("utf-8", errors="replace")
        self.assertNotEqual(result.returncode, 0, "non-interactive decide must fail; stderr={}".format(stderr))
        self.assertIn("interactive terminal", stderr)
        self.assertEqual(self.approval_status(), "pending")
        self.assertEqual(self.decide_audit_rows(), [])

    def test_cli_decide_on_tty_with_typed_id_approves_and_records_os_user(self):
        code, output, answered = run_in_pty(cli_argv(self.db, self.approval_id), self.approval_id)
        self.assertTrue(answered, "prompt never appeared: {!r}".format(output[-500:]))
        self.assertEqual(code, 0, output[-500:])
        self.assertEqual(self.approval_status(), "approved")
        rows = self.decide_audit_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["actor"], "Test Operator")
        after = json.loads(rows[0]["after_json"])
        self.assertEqual(after["os_user"], getpass.getuser())
        self.assertEqual(after["decided_by"], "Test Operator")
        self.assertEqual(after["channel"], "cli-interactive")
        self.assertEqual(after["status"], "approved")

    def test_cli_decide_on_tty_with_wrong_id_refuses(self):
        code, output, answered = run_in_pty(cli_argv(self.db, self.approval_id), "yes")
        self.assertTrue(answered, "prompt never appeared: {!r}".format(output[-500:]))
        self.assertNotEqual(code, 0, output[-500:])
        self.assertIn("not confirmed", output)
        self.assertEqual(self.approval_status(), "pending")
        self.assertEqual(self.decide_audit_rows(), [])


if __name__ == "__main__":
    unittest.main()
