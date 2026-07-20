from __future__ import annotations

import argparse
import json
import os
import re
import selectors
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .crm_capabilities import CRMCapabilityManifest, heuristic_tool_is_read_only


DEFAULT_MANIFEST = "config/crm-integrations.json"
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SECRET_REFERENCE_PATTERN = re.compile(r"^(?:env:[A-Z_][A-Z0-9_]*|keychain:[^/]+/[^/]+)$")


class MCPError(RuntimeError):
    pass


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class CRMIntegrationRegistry:
    """Tenant-neutral catalog of explicitly configured CRM MCP servers.

    The catalog contains commands and secret *references*, never raw credentials.
    MCP servers are disabled until an operator registers and enables them.
    """

    def __init__(self, manifest: str = DEFAULT_MANIFEST) -> None:
        self.path = Path(manifest).expanduser().resolve()

    def load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "integrations": []}
        value = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not isinstance(value.get("integrations"), list):
            raise ValueError("CRM integration manifest must contain an integrations list")
        for item in value["integrations"]:
            self.validate(item)
        return value

    def save(self, value: Dict[str, Any]) -> None:
        for item in value.get("integrations", []):
            self.validate(item)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(self.path)
        self.path.chmod(0o600)

    @staticmethod
    def validate(item: Dict[str, Any]) -> None:
        if not isinstance(item, dict):
            raise ValueError("CRM integration entries must be objects")
        integration_id = str(item.get("id") or "")
        if not ID_PATTERN.fullmatch(integration_id):
            raise ValueError("Invalid CRM integration id")
        if item.get("transport", "stdio") != "stdio":
            raise ValueError("Only MCP stdio transport is currently supported")
        command = item.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("CRM integration command is required")
        arguments = item.get("args", [])
        if not isinstance(arguments, list) or not all(isinstance(value, str) for value in arguments):
            raise ValueError("CRM integration args must be a string list")
        environment = item.get("env", {})
        if not isinstance(environment, dict):
            raise ValueError("CRM integration env must be an object")
        for name, reference in environment.items():
            if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", str(name)):
                raise ValueError("CRM secret environment names must be uppercase identifiers")
            if not SECRET_REFERENCE_PATTERN.fullmatch(str(reference)):
                raise ValueError("CRM secrets must use env:NAME or keychain:service/account references")
        capabilities = item.get("capabilities")
        if capabilities is not None:
            if not isinstance(capabilities, dict):
                raise ValueError("CRM capabilities must be an object")
            value = CRMCapabilityManifest(capabilities)
            configured_names = set(environment)
            required_names = set(value.authentication.get("secret_names") or [])
            if not required_names.issubset(configured_names):
                raise ValueError("CRM capability authentication references unconfigured secrets")

    def list(self) -> List[Dict[str, Any]]:
        result = []
        for item in self.load()["integrations"]:
            clean = dict(item)
            clean["env"] = {key: value for key, value in (item.get("env") or {}).items()}
            clean["configured_secret_names"] = sorted(clean["env"])
            result.append(clean)
        return result

    def get(self, integration_id: str, require_enabled: bool = True) -> Dict[str, Any]:
        item = next((value for value in self.load()["integrations"] if value["id"] == integration_id), None)
        if not item:
            raise ValueError("Unknown CRM integration: {}".format(integration_id))
        if require_enabled and not item.get("enabled", False):
            raise ValueError("CRM integration is disabled: {}".format(integration_id))
        return item

    def register(self, item: Dict[str, Any]) -> Dict[str, Any]:
        self.validate(item)
        manifest = self.load()
        values = [value for value in manifest["integrations"] if value["id"] != item["id"]]
        values.append(item)
        manifest["integrations"] = sorted(values, key=lambda value: value["id"])
        self.save(manifest)
        return item

    def remove(self, integration_id: str) -> bool:
        manifest = self.load()
        before = len(manifest["integrations"])
        manifest["integrations"] = [value for value in manifest["integrations"] if value["id"] != integration_id]
        if len(manifest["integrations"]) == before:
            return False
        self.save(manifest)
        return True


def resolve_secret(reference: str) -> str:
    if reference.startswith("env:"):
        name = reference.split(":", 1)[1]
        value = os.environ.get(name, "")
    elif reference.startswith("keychain:"):
        service, account = reference.split(":", 1)[1].split("/", 1)
        process = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", service, "-a", account, "-w"],
            check=False, capture_output=True, text=True,
        )
        value = process.stdout.strip() if process.returncode == 0 else ""
    else:
        value = ""
    if not value:
        raise ValueError("CRM credential reference could not be resolved")
    return value


class MCPStdioClient:
    """Small dependency-free MCP stdio client for tools/list and tools/call."""

    def __init__(self, integration: Dict[str, Any], timeout: float = 20.0) -> None:
        self.integration = integration
        self.timeout = timeout
        self.process: Optional[subprocess.Popen[str]] = None
        self.sequence = 0
        self.stderr_tail: deque = deque(maxlen=200)
        self._stderr_thread: Optional[threading.Thread] = None

    def __enter__(self) -> "MCPStdioClient":
        environment = dict(os.environ)
        for name, reference in (self.integration.get("env") or {}).items():
            environment[name] = resolve_secret(str(reference))
        command = [self.integration["command"]] + list(self.integration.get("args") or [])
        self.process = subprocess.Popen(
            command,
            cwd=self.integration.get("cwd") or None,
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, args=(self.process,), daemon=True,
        )
        self._stderr_thread.start()
        try:
            self._initialize()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def _drain_stderr(self, process: "subprocess.Popen[str]") -> None:
        try:
            if process.stderr:
                for line in process.stderr:
                    self.stderr_tail.append(line)
        except (ValueError, OSError):
            pass

    def _stderr_text(self) -> str:
        if self._stderr_thread:
            self._stderr_thread.join(timeout=0.2)
        return "".join(self.stderr_tail)[-1000:]

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if not self.process:
            return
        process = self.process
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream:
                stream.close()
        self.process = None

    def _send(self, value: Dict[str, Any]) -> None:
        if not self.process or not self.process.stdin:
            raise MCPError("MCP process is not running")
        self.process.stdin.write(_json(value) + "\n")
        self.process.stdin.flush()

    def _read(self, request_id: int) -> Dict[str, Any]:
        if not self.process or not self.process.stdout:
            raise MCPError("MCP process is not running")
        selector = selectors.DefaultSelector()
        selector.register(self.process.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + self.timeout
        try:
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    error = self._stderr_text()
                    raise MCPError("CRM MCP server exited: {}".format(error.strip() or self.process.returncode))
                events = selector.select(max(0.0, deadline - time.monotonic()))
                if not events:
                    break
                line = self.process.stdout.readline()
                if not line:
                    if self.process.poll() is None:
                        time.sleep(0.05)
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if value.get("id") != request_id:
                    continue
                if value.get("error"):
                    raise MCPError("CRM MCP error: {}".format(value["error"]))
                return value.get("result") or {}
        finally:
            selector.close()
        raise MCPError("CRM MCP request timed out")

    def _rpc(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self.sequence += 1
        request_id = self.sequence
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)
        return self._read(request_id)

    def _initialize(self) -> None:
        self._rpc("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "company-mailops", "version": "0.1.0"},
        })
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def tools(self) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        cursor = ""
        while True:
            value = self._rpc("tools/list", {"cursor": cursor} if cursor else None)
            result.extend(value.get("tools") or [])
            cursor = str(value.get("nextCursor") or "")
            if not cursor:
                return result

    def call(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        return self._rpc("tools/call", {"name": name, "arguments": arguments})


def tool_is_read_only(name: str) -> bool:
    return heuristic_tool_is_read_only(name)


def parse_env(values: Iterable[str]) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for value in values:
        if "=" not in value:
            raise ValueError("--secret-env must use NAME=reference")
        name, reference = value.split("=", 1)
        result[name] = reference
    return result


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Manage universal CRM MCP integrations")
    result.add_argument("--manifest", default=os.environ.get("MAILOPS_CRM_MANIFEST", DEFAULT_MANIFEST))
    sub = result.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list")
    listing.add_argument("--json", action="store_true")
    register = sub.add_parser("register")
    register.add_argument("--id", required=True)
    register.add_argument("--name", required=True)
    register.add_argument("--command", dest="server_command", required=True)
    register.add_argument("--arg", action="append", default=[])
    register.add_argument("--secret-env", action="append", default=[])
    register.add_argument("--cwd", default="")
    register.add_argument("--disabled", action="store_true")
    remove = sub.add_parser("remove")
    remove.add_argument("--id", required=True)
    tools = sub.add_parser("tools")
    tools.add_argument("--id", required=True)
    tools.add_argument("--timeout", type=float, default=20.0)
    capabilities = sub.add_parser("capabilities")
    capabilities.add_argument("--id", required=True)
    capabilities.add_argument("--live", action="store_true")
    capabilities.add_argument("--timeout", type=float, default=20.0)
    register.add_argument("--capabilities-file", default="")
    return result


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    registry = CRMIntegrationRegistry(args.manifest)
    if args.command == "list":
        values = registry.list()
        print(json.dumps({"integrations": values}, indent=2) if args.json else "\n".join(
            "{}\t{}\t{}".format(value["id"], "enabled" if value.get("enabled") else "disabled", value.get("display_name") or value["id"])
            for value in values
        ))
    elif args.command == "register":
        capabilities = {}
        if args.capabilities_file:
            capabilities = json.loads(Path(args.capabilities_file).expanduser().read_text(encoding="utf-8"))
        value = registry.register({
            "id": args.id,
            "display_name": args.name,
            "transport": "stdio",
            "command": args.server_command,
            "args": args.arg,
            "env": parse_env(args.secret_env),
            "cwd": args.cwd,
            "enabled": not args.disabled,
            **({"capabilities": capabilities} if capabilities else {}),
        })
        print(json.dumps(value, indent=2))
    elif args.command == "remove":
        print(json.dumps({"removed": registry.remove(args.id), "id": args.id}, indent=2))
    elif args.command == "tools":
        with MCPStdioClient(registry.get(args.id), args.timeout) as client:
            print(json.dumps({"integration_id": args.id, "tools": client.tools()}, indent=2))
    elif args.command == "capabilities":
        integration = registry.get(args.id, require_enabled=args.live)
        server_tools: List[Dict[str, Any]] = []
        if args.live:
            with MCPStdioClient(integration, args.timeout) as client:
                server_tools = client.tools()
        report = CRMCapabilityManifest(integration.get("capabilities") or {}).report(
            server_tools if args.live else None
        )
        print(json.dumps({"integration_id": args.id, "capabilities": report}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
