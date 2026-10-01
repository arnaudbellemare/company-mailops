"""A real HTTP stand-in for the Company OS external-effect-approvals route.

Tests drive the protected executors through the genuine client, over a loopback
socket, against this server. It implements the contract the Rust side exposes:

    first POST for a key        -> 428 approval_required (a pending request is filed)
    POST after a human approves -> 200 allowed, the one-shot grant is consumed
    POST after a human rejects  -> 403 approval_rejected
    POST after consumption      -> 428 again with a NEW request (the grant was one-shot)

Only the test (standing in for a person in the Console inbox) calls ``approve`` or
``reject``; nothing the code under test does can reach those methods.
"""

from __future__ import annotations

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from unittest import mock

from velora_mailops.company_os_approvals import CompanyOSConfig, approval_key


class FakeCompanyOS:
    def __init__(self, token: str = "test-principal-token") -> None:
        self.company_id = str(uuid.uuid4())
        self.token = token
        self.posts: List[Dict[str, Any]] = []
        self.entries: Dict[str, Dict[str, Any]] = {}
        #: Overrides the next response: (status, body) or a callable returning it.
        self.override: Optional[Any] = None
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # silence the test run
                return

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                status, payload = outer._handle(self.path, dict(self.headers), body)
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    # -- lifecycle --------------------------------------------------------------

    def start(self) -> "FakeCompanyOS":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    @property
    def url(self) -> str:
        return "http://127.0.0.1:{}".format(self.server.server_address[1])

    @property
    def config(self) -> CompanyOSConfig:
        return CompanyOSConfig(url=self.url, company_id=self.company_id, token=self.token)

    # -- the person in the Console inbox ---------------------------------------

    def key_for(self, action: str, arguments: Dict[str, Any], mailops_company: str = "gestion-velora") -> str:
        return approval_key(self.company_id, mailops_company, action, arguments)

    def approve(self, key: str, by: str = "human:operator") -> None:
        with self.lock:
            entry = self.entries.setdefault(key, self._new_entry())
            entry.update(state="approved", decided_by=by)

    def reject(self, key: str, by: str = "human:operator") -> None:
        with self.lock:
            entry = self.entries.setdefault(key, self._new_entry())
            entry.update(state="rejected", decided_by=by)

    def approve_local(self, state: Any, approval_id: str, company: str = "gestion-velora", by: str = "human:operator") -> str:
        """Approve what a local approval row proposes, exactly as a person would in the inbox."""
        row = state.rows("SELECT * FROM approval_requests WHERE approval_id=?", (approval_id,))[0]
        key = self.key_for(row["action"], json.loads(row["arguments_json"]), company)
        self.approve(key, by)
        return key

    def approve_action(self, action: str, arguments: Dict[str, Any], company: str = "gestion-velora", by: str = "human:operator") -> str:
        key = self.key_for(action, arguments, company)
        self.approve(key, by)
        return key

    def install(self, testcase: Any) -> "FakeCompanyOS":
        """Point the gate at this server for one test and clean up after it."""
        self.start()
        patcher = mock.patch("velora_mailops.company_os_approvals.load_config", return_value=self.config)
        patcher.start()
        testcase.addCleanup(patcher.stop)
        testcase.addCleanup(self.stop)
        return self

    # -- server side ------------------------------------------------------------

    @staticmethod
    def _new_entry() -> Dict[str, Any]:
        return {"state": "pending", "request_id": str(uuid.uuid4()), "decided_by": ""}

    def _handle(self, path: str, headers: Dict[str, str], body: Dict[str, Any]):
        lowered = {key.lower(): value for key, value in headers.items()}
        with self.lock:
            self.posts.append({"path": path, "headers": lowered, "body": body})
            if self.override is not None:
                value = self.override(body) if callable(self.override) else self.override
                return value
            expected = "/api/company/companies/{}/external-effect-approvals".format(self.company_id)
            if path != expected:
                return 404, {"status": "not_found"}
            if lowered.get("x-hsm-principal-token") != self.token or lowered.get("x-hsm-principal-company-id") != self.company_id:
                return 401, {"status": "unauthorized"}
            key = body["approval_key"]
            entry = self.entries.setdefault(key, self._new_entry())
            if entry["state"] == "approved":
                entry["state"] = "consumed"
                return 200, {
                    "status": "allowed", "approval_request_id": entry["request_id"],
                    "decided_by": entry["decided_by"], "approval_key": key,
                }
            if entry["state"] == "rejected":
                return 403, {
                    "status": "approval_rejected", "approval_request_id": entry["request_id"],
                    "decided_by": entry["decided_by"], "approval_key": key,
                }
            if entry["state"] == "consumed":
                entry.update(self._new_entry())
            return 428, {
                "status": "approval_required", "approval_request_id": entry["request_id"],
                "approval_key": key, "decision_route": "/console/approvals",
            }

    def granted_count(self) -> int:
        return sum(1 for entry in self.entries.values() if entry["state"] == "consumed")


def posted_actions(fake: FakeCompanyOS) -> List[str]:
    return [post["body"]["tool_name"] for post in fake.posts]

