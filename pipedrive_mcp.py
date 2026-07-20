from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from .crm_capabilities import heuristic_tool_is_read_only as tool_is_read_only


@dataclass(frozen=True)
class ToolRoute:
    method: str
    path: str
    mode: str


TOOL_ROUTES: Dict[str, ToolRoute] = {
    "pipedrive_list_persons": ToolRoute("GET", "/api/v2/persons", "list"),
    "pipedrive_get_person": ToolRoute("GET", "/api/v2/persons/{id}", "item"),
    "pipedrive_search_persons": ToolRoute("GET", "/api/v2/persons/search", "list"),
    "pipedrive_create_person": ToolRoute("POST", "/api/v2/persons", "body"),
    "pipedrive_update_person": ToolRoute("PATCH", "/api/v2/persons/{id}", "body"),
    "pipedrive_list_organizations": ToolRoute("GET", "/api/v2/organizations", "list"),
    "pipedrive_get_organization": ToolRoute("GET", "/api/v2/organizations/{id}", "item"),
    "pipedrive_search_organizations": ToolRoute("GET", "/api/v2/organizations/search", "list"),
    "pipedrive_create_organization": ToolRoute("POST", "/api/v2/organizations", "body"),
    "pipedrive_update_organization": ToolRoute("PATCH", "/api/v2/organizations/{id}", "body"),
    "pipedrive_list_leads": ToolRoute("GET", "/v1/leads", "list"),
    "pipedrive_get_lead": ToolRoute("GET", "/v1/leads/{id}", "item"),
    "pipedrive_create_lead": ToolRoute("POST", "/v1/leads", "body"),
    "pipedrive_update_lead": ToolRoute("PATCH", "/v1/leads/{id}", "body"),
    "pipedrive_list_deals": ToolRoute("GET", "/api/v2/deals", "list"),
    "pipedrive_get_deal": ToolRoute("GET", "/api/v2/deals/{id}", "item"),
    "pipedrive_search_deals": ToolRoute("GET", "/api/v2/deals/search", "list"),
    "pipedrive_create_deal": ToolRoute("POST", "/api/v2/deals", "body"),
    "pipedrive_update_deal": ToolRoute("PATCH", "/api/v2/deals/{id}", "body"),
    "pipedrive_list_pipelines": ToolRoute("GET", "/v1/pipelines", "list"),
    "pipedrive_get_pipeline": ToolRoute("GET", "/v1/pipelines/{id}", "item"),
    "pipedrive_list_stages": ToolRoute("GET", "/api/v2/stages", "list"),
    "pipedrive_get_stage": ToolRoute("GET", "/api/v2/stages/{id}", "item"),
    "pipedrive_list_activities": ToolRoute("GET", "/api/v2/activities", "list"),
    "pipedrive_get_activity": ToolRoute("GET", "/api/v2/activities/{id}", "item"),
    "pipedrive_create_activity": ToolRoute("POST", "/api/v2/activities", "body"),
    "pipedrive_update_activity": ToolRoute("PATCH", "/api/v2/activities/{id}", "body"),
    "pipedrive_list_products": ToolRoute("GET", "/api/v2/products", "list"),
    "pipedrive_get_product": ToolRoute("GET", "/api/v2/products/{id}", "item"),
    "pipedrive_search_products": ToolRoute("GET", "/api/v2/products/search", "list"),
    "pipedrive_create_product": ToolRoute("POST", "/api/v2/products", "body"),
    "pipedrive_update_product": ToolRoute("PATCH", "/api/v2/products/{id}", "body"),
    "pipedrive_list_notes": ToolRoute("GET", "/v1/notes", "list"),
    "pipedrive_get_note": ToolRoute("GET", "/v1/notes/{id}", "item"),
    "pipedrive_create_note": ToolRoute("POST", "/v1/notes", "body"),
    "pipedrive_update_note": ToolRoute("PUT", "/v1/notes/{id}", "body"),
    "pipedrive_list_files": ToolRoute("GET", "/v1/files", "list"),
    "pipedrive_get_file": ToolRoute("GET", "/v1/files/{id}", "item"),
    "pipedrive_download_file": ToolRoute("GET", "/v1/files/{id}/download", "download"),
    "pipedrive_upload_file": ToolRoute("POST", "/v1/files", "upload"),
    "pipedrive_list_webhooks": ToolRoute("GET", "/v1/webhooks", "list"),
    "pipedrive_create_webhook": ToolRoute("POST", "/v1/webhooks", "body"),
    "pipedrive_delete_webhook": ToolRoute("DELETE", "/v1/webhooks/{id}", "item"),
}


def public_arguments(value: Dict[str, Any]) -> Dict[str, Any]:
    return {key: item for key, item in value.items() if key not in {"operation_id", "id", "destination_path", "file_path"}}


def query_value(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def query_arguments(payload: Dict[str, Any]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in payload.items():
        if value is None:
            continue
        if isinstance(value, list):
            value = [query_value(item) for item in value if item is not None]
        else:
            value = query_value(value)
        result[key] = value
    return result


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: Any, msg: Any, headers: Any, newurl: Any) -> None:
        return None


class PipedriveClient:
    def __init__(self, access_token: str, base_url: str, timeout: float = 20.0, api_token: str = "") -> None:
        if not access_token and not api_token:
            raise ValueError(
                "Pipedrive credentials are required: set PIPEDRIVE_API_TOKEN (x-api-token header, "
                "takes precedence) or PIPEDRIVE_ACCESS_TOKEN (OAuth Bearer, requires a company-domain "
                "PIPEDRIVE_BASE_URL such as https://yourcompany.pipedrive.com)"
            )
        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Pipedrive base URL must be HTTP(S)")
        if parsed.scheme != "https" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Non-loopback Pipedrive endpoints require HTTPS")
        if not api_token and parsed.hostname == "api.pipedrive.com":
            raise ValueError(
                "PIPEDRIVE_ACCESS_TOKEN (OAuth Bearer) requires a company-domain PIPEDRIVE_BASE_URL "
                "such as https://yourcompany.pipedrive.com"
            )
        self.access_token = access_token
        self.api_token = api_token
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _auth_headers(self) -> Dict[str, str]:
        if self.api_token:
            return {"x-api-token": self.api_token}
        return {"Authorization": "Bearer " + self.access_token}

    def call(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        route = TOOL_ROUTES.get(tool_name)
        if not route:
            raise ValueError("Unknown Pipedrive tool")
        item_id = str(arguments.get("id") or "")
        if "{id}" in route.path and not item_id:
            raise ValueError("id is required")
        path = route.path.replace("{id}", urllib.parse.quote(item_id, safe=""))
        if route.mode == "download":
            return self._download(path, str(arguments.get("destination_path") or ""))
        if route.mode == "upload":
            return self._upload(path, arguments)
        payload = public_arguments(arguments)
        if route.method == "GET":
            query = urllib.parse.urlencode(query_arguments(payload), doseq=True)
            path = path + ("?" + query if query else "")
            return self._request(route.method, path, None)
        return self._request(route.method, path, payload or None)

    def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        for attempt in range(4):
            request = urllib.request.Request(
                self.base_url + path, data=body, method=method,
                headers={
                    **self._auth_headers(),
                    "Accept": "application/json",
                    **({"Content-Type": "application/json"} if body is not None else {}),
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    raw = response.read()
                    return json.loads(raw.decode("utf-8")) if raw else {"success": True}
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt < 3:
                    try:
                        delay = min(30.0, max(0.0, float(exc.headers.get("Retry-After") or "")))
                    except ValueError:
                        delay = 2.0
                    time.sleep(delay)
                    continue
                detail = exc.read(2000).decode("utf-8", errors="replace")
                raise RuntimeError("Pipedrive request failed ({}): {}".format(exc.code, detail))
        raise RuntimeError("Pipedrive request failed: retry limit exceeded")

    def _require_safe_download_host(self, url: str) -> None:
        """Refuse a redirect that leaves https or points at a private address."""
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https":
            raise RuntimeError("Pipedrive download redirect must stay on https")
        host = (parsed.hostname or "").lower()
        if not host:
            raise RuntimeError("Pipedrive download redirect has no host")
        if host in {"localhost", "metadata.google.internal"} or host.endswith(".local"):
            raise RuntimeError("Pipedrive download redirect targets a local host")
        try:
            import ipaddress

            address = ipaddress.ip_address(host)
        except ValueError:
            return
        if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved:
            raise RuntimeError("Pipedrive download redirect targets a private address")

    def _download(self, path: str, destination_path: str) -> Dict[str, Any]:
        destination = Path(destination_path).expanduser()
        if not destination_path or not destination.parent.is_dir():
            raise ValueError("destination_path must use an existing directory")
        request = urllib.request.Request(
            self.base_url + path, method="GET",
            headers=self._auth_headers(),
        )
        opener = urllib.request.build_opener(_NoRedirectHandler)
        try:
            with opener.open(request, timeout=self.timeout) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            if exc.code not in {301, 302, 303, 307, 308}:
                detail = exc.read(2000).decode("utf-8", errors="replace")
                raise RuntimeError("Pipedrive request failed ({}): {}".format(exc.code, detail))
            location = exc.headers.get("Location") or ""
            if not location:
                raise RuntimeError("Pipedrive download redirect is missing a Location header")
            location = urllib.parse.urljoin(self.base_url + path, location)
            # The redirect target comes from the upstream response, so it must be
            # constrained: an unchecked urlopen here will happily fetch
            # http://169.254.169.254/... or an internal service and write the body to
            # destination_path.
            self._require_safe_download_host(location)
            try:
                with urllib.request.urlopen(
                    urllib.request.Request(location, method="GET"), timeout=self.timeout,
                ) as response:
                    payload = response.read()
            except urllib.error.HTTPError as inner:
                detail = inner.read(2000).decode("utf-8", errors="replace")
                raise RuntimeError("Pipedrive request failed ({}): {}".format(inner.code, detail))
        destination.write_bytes(payload)
        return {"success": True, "destination_path": str(destination), "bytes": len(payload)}

    def _upload(self, path: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        source = Path(str(arguments.get("file_path") or "")).expanduser()
        if not source.is_file():
            raise ValueError("file_path must identify an existing file")
        boundary = "mailops-{}".format(uuid.uuid4().hex)
        chunks: List[bytes] = []
        for key, value in public_arguments(arguments).items():
            chunks.extend([
                ("--{}\r\n".format(boundary)).encode(),
                ('Content-Disposition: form-data; name="{}"\r\n\r\n'.format(key)).encode(),
                str(value).encode(), b"\r\n",
            ])
        content_type = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
        chunks.extend([
            ("--{}\r\n".format(boundary)).encode(),
            ('Content-Disposition: form-data; name="file"; filename="{}"\r\n'.format(source.name)).encode(),
            ("Content-Type: {}\r\n\r\n".format(content_type)).encode(), source.read_bytes(), b"\r\n",
            ("--{}--\r\n".format(boundary)).encode(),
        ])
        request = urllib.request.Request(
            self.base_url + path, data=b"".join(chunks), method="POST",
            headers={
                **self._auth_headers(),
                "Accept": "application/json",
                "Content-Type": "multipart/form-data; boundary=" + boundary,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read(2000).decode("utf-8", errors="replace")
            raise RuntimeError("Pipedrive request failed ({}): {}".format(exc.code, detail))


class PipedriveMCPServer:
    def __init__(self, client: PipedriveClient) -> None:
        self.client = client

    @staticmethod
    def tools() -> List[Dict[str, Any]]:
        result = []
        for name, route in sorted(TOOL_ROUTES.items()):
            properties: Dict[str, Any] = {"operation_id": {"type": "string"}}
            required: List[str] = []
            if "{id}" in route.path:
                properties["id"] = {"type": ["string", "integer"]}
                required.append("id")
            if route.mode == "download":
                properties["destination_path"] = {"type": "string"}
                required.append("destination_path")
            if route.mode == "upload":
                properties["file_path"] = {"type": "string"}
                required.append("file_path")
            result.append({
                "name": name,
                "description": "Pipedrive {} {}. {}".format(
                    route.method, route.path,
                    "Read-only." if tool_is_read_only(name)
                    else "WRITE — refused by this adapter; it must go through the "
                         "approval-bound MailOps CRM connector.",
                ),
                "inputSchema": {
                    "type": "object", "properties": properties, "required": required,
                    "additionalProperties": True,
                },
            })
        return result

    def dispatch(self, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        request_id = request.get("id")
        if request_id is None:
            return None
        try:
            method = request.get("method")
            if method == "initialize":
                result = {
                    "protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                    "serverInfo": {"name": "mailops-pipedrive", "version": "1.0.0"},
                }
            elif method == "tools/list":
                result = {"tools": self.tools()}
            elif method == "tools/call":
                params = request.get("params") or {}
                tool_name = str(params.get("name") or "")
                # This standalone server has no proposal/approval machinery. The approved
                # path for a CRM write is crm.py's connector, which binds an approval to
                # the exact integration, tool, and arguments. Serving writes here would be
                # a silent bypass of that gate, so they are refused outright.
                if not tool_is_read_only(tool_name):
                    raise ValueError(
                        "{} is a write tool: route it through the approval-bound MailOps "
                        "CRM connector, which this standalone adapter does not provide".format(tool_name)
                    )
                value = self.client.call(tool_name, dict(params.get("arguments") or {}))
                result = {
                    "content": [{"type": "text", "text": json.dumps(value, sort_keys=True)}],
                    "structuredContent": value,
                }
            else:
                raise ValueError("Unsupported MCP method")
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except Exception as exc:
            return {
                "jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32000, "message": str(exc)},
            }


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description="Pipedrive MCP adapter for Company MailOps")
    value.add_argument("--base-url", default=os.environ.get("PIPEDRIVE_BASE_URL", "https://api.pipedrive.com"))
    value.add_argument("--timeout", type=float, default=20.0)
    return value


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    server = PipedriveMCPServer(PipedriveClient(
        os.environ.get("PIPEDRIVE_ACCESS_TOKEN", ""), args.base_url, args.timeout,
        os.environ.get("PIPEDRIVE_API_TOKEN", ""),
    ))
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        response = server.dispatch(request)
        if response is not None:
            sys.stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
