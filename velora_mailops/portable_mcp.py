"""Config-aware MCP entry point shared by Codex and Claude."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from .agents import AgentSupervisor, canonical_json, require_live_approval
from .beads import MemoryTaskStore
from .database import StateStore, now_iso
from .engine import MailOperationsEngine
from .health import connector_health
from .mail_sync import MailSyncService
from .portable import AppPaths, ensure_tenant_database, load_config
from .provider_factory import calendar_client, email_client, phone_client
from .rules import RuleEngine
from .sales import stable_id
from .sales_mcp import MCPProtocolError, SalesMCPServer, json_content


CONNECTOR_OPERATIONS = {"calendar.event.create", "phone.call.create", "phone.sms.send"}


class PortableMCPServer(SalesMCPServer):
    def __init__(self, config_path: Path) -> None:
        self.paths = AppPaths.discover(config_path.parent)
        self.config = load_config(config_path)
        state = ensure_tenant_database(self.config, self.paths)
        super().__init__(
            state, self.config.company_id,
            str(self.paths.crm_manifest), None, str(self.paths.recordings),
        )
        client = email_client(self.config, self.paths, folders=("inbox", "sentitems"))
        mail_engine = None
        if client is not None:
            rules_path = Path(__file__).resolve().parent / "defaults" / "inbox-rules.json"
            mail_engine = MailOperationsEngine(
                client, MemoryTaskStore(), state, RuleEngine(str(rules_path)),
                company_id=self.config.company_id,
            )
        self.mail_sync = MailSyncService(
            state, mail_engine, self.config.company_id,
            self.config.email_provider, self.config.mailbox,
        )

    def tools(self) -> List[Dict[str, Any]]:
        return super().tools() + [
            self._tool("connector_health_get", "Check configured email, calendar, CRM, and phone connectors without performing writes.", {"live": {"type": "boolean"}}, [], read=True, open_world=True),
            self._tool("calendar_events_list", "List upcoming events from the configured live calendar.", {"limit": {"type": "integer", "minimum": 1, "maximum": 100}}, [], read=True, open_world=True),
            self._tool(
                "connector_action_propose", "Propose an exact calendar or phone action for explicit approval.",
                {
                    "operation_id": self._string(), "operation": self._string_enum(sorted(CONNECTOR_OPERATIONS)),
                    "input": {"type": "object", "additionalProperties": True},
                    "evidence": {"type": "array", "items": {"type": "object"}}, "reason": self._string(),
                }, ["operation_id", "operation", "input", "evidence", "reason"], read=False,
            ),
            self._tool("connector_approved_execute", "Execute one approved unchanged calendar or phone action exactly once.", {"approval_id": self._string()}, ["approval_id"], read=False),
        ]

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if name == "connector_health_get":
            return json_content(connector_health(self.config, self.paths, live=bool(arguments.get("live", True))))
        if name == "calendar_events_list":
            client = calendar_client(self.config, self.paths)
            if client is None:
                raise MCPProtocolError(-32602, "No calendar connector is configured")
            return json_content({"company_id": self.company_id, "events": client.list_events(int(arguments.get("limit") or 10))})
        if name == "connector_action_propose":
            return json_content(self.propose_connector_action(arguments))
        if name == "connector_approved_execute":
            return json_content(self.execute_connector_action(self._required(arguments, "approval_id")))
        return super().call_tool(name, arguments)

    def propose_connector_action(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        operation = self._required(arguments, "operation")
        operation_id = stable_id("connector-operation", self._required(arguments, "operation_id"))
        value = arguments.get("input")
        evidence = arguments.get("evidence")
        if operation not in CONNECTOR_OPERATIONS:
            raise MCPProtocolError(-32602, "Unsupported connector operation")
        if not isinstance(value, dict) or not isinstance(evidence, list) or not all(isinstance(item, dict) for item in evidence):
            raise MCPProtocolError(-32602, "input must be an object and evidence must be an object list")
        exact = {"operation_id": operation_id, "operation": operation, "input": value}
        approval_id = self.supervisor.request_approval(
            "operations-manager", "connector.action", exact, evidence,
            self._required(arguments, "reason"), "high",
        )
        return {"status": "pending", "approval_id": approval_id, "arguments": exact, "approval_required": True}

    def execute_connector_action(self, approval_id: str) -> Dict[str, Any]:
        rows = self.state.rows("SELECT * FROM approval_requests WHERE company_id=? AND approval_id=?", (self.company_id, approval_id))
        if not rows or rows[0]["action"] != "connector.action" or rows[0]["status"] not in AgentSupervisor.EXECUTABLE_STATUSES:
            raise MCPProtocolError(-32010, "A live connector.action proposal is required")
        request = rows[0]
        exact = json.loads(request["arguments_json"])
        operation_id = str(exact["operation_id"])
        prior = self.state.rows("SELECT * FROM mcp_operation_executions WHERE company_id=? AND operation_id=?", (self.company_id, operation_id))
        if prior:
            return {"status": "executed", "replayed": True, "result": json.loads(prior[0]["result_json"])}
        require_live_approval(request)
        operation = str(exact["operation"])
        value = exact["input"]
        if operation == "calendar.event.create":
            if not value.get("summary") or not value.get("start") or not value.get("end"):
                raise MCPProtocolError(-32602, "Calendar event requires summary, start, and end")
            client = calendar_client(self.config, self.paths)
            if client is None:
                raise MCPProtocolError(-32602, "No calendar connector is configured")
            # Company OS decides: raises unless a person's grant for this exact action was
            # consumed just now; the connector call below runs only after it.
            self.supervisor.consume_company_os_grant(request)
            result = client.create_event(value)
        else:
            client = phone_client(self.config, self.paths)
            if client is None:
                raise MCPProtocolError(-32602, "No phone connector is configured")
            if operation == "phone.call.create":
                if not value.get("to") or not value.get("callback_url"):
                    raise MCPProtocolError(-32602, "Phone call requires to and callback_url")
                self.supervisor.consume_company_os_grant(request)
                result = client.create_call(str(value.get("to") or ""), str(value.get("callback_url") or ""), str(value.get("status_callback") or ""))
            else:
                if not value.get("to") or not value.get("body"):
                    raise MCPProtocolError(-32602, "SMS requires to and body")
                self.supervisor.consume_company_os_grant(request)
                result = client.send_sms(str(value.get("to") or ""), str(value.get("body") or ""))
        safe_result = {key: item for key, item in result.items() if key not in {"auth_token", "token"}}
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO mcp_operation_executions(company_id,operation_id,approval_id,action,arguments_hash,result_json,executed_at)
                VALUES(?,?,?,?,?,?,?)""",
                (self.company_id, operation_id, approval_id, operation, request["arguments_hash"], canonical_json(safe_result), now_iso()),
            )
        self.state.record_audit("mcp.connector.execute", "connector", operation_id, {}, {"operation": operation, "approval_id": approval_id}, actor="portable-mcp", company_id=self.company_id)
        return {"status": "executed", "replayed": False, "result": safe_result}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the configured Company MailOps MCP")
    parser.add_argument("--config", default=os.environ.get("MAILOPS_CONFIG", ""))
    args = parser.parse_args(argv)
    config_path = Path(args.config) if args.config else AppPaths.discover().config
    server = PortableMCPServer(config_path)
    for line in sys.stdin:
        try:
            request = json.loads(line)
            response = server.handle(request)
        except json.JSONDecodeError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if response is not None:
            sys.stdout.write(json.dumps(response, separators=(",", ":"), default=str) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
