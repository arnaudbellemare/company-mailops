"""Read-only connector and installation health checks."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
from pathlib import Path
from typing import Any, Callable, Dict, List

from .database import StateStore
from .portable import AppPaths, TenantConfig
from .provider_factory import calendar_client, email_client, phone_client


def _result(name: str, required: bool, check: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    try:
        detail = check()
        return {"name": name, "required": required, "ok": bool(detail.get("ok")), "detail": detail}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, urllib.error.URLError, sqlite3.Error) as exc:
        return {"name": name, "required": required, "ok": False, "error": "{}: {}".format(type(exc).__name__, str(exc)[:300])}


def connector_health(config: TenantConfig, paths: AppPaths, live: bool = True) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []
    checks.append(_result("database", True, lambda: _database(paths.database)))
    checks.append(_result("tenant-isolation", True, lambda: _tenant_isolation(config, paths.database)))
    checks.append(_result("codex-registration", bool(config.agents.get("codex")), _codex_registration))
    checks.append(_result("claude-registration", bool(config.agents.get("claude")), _claude_registration))
    if config.email_provider != "none":
        checks.append(_result("email:{}".format(config.email_provider), True, lambda: _email(config, paths, live)))
    if config.calendar_provider != "none":
        checks.append(_result("calendar:{}".format(config.calendar_provider), True, lambda: _calendar(config, paths, live)))
    if config.phone_provider != "none":
        checks.append(_result("phone:{}".format(config.phone_provider), True, lambda: _phone(config, paths, live)))
    crm_required = paths.crm_manifest.exists() and bool(json.loads(paths.crm_manifest.read_text(encoding="utf-8")).get("integrations"))
    checks.append(_result("crm", crm_required, lambda: _crm(config, paths, live)))
    required = [item for item in checks if item["required"]]
    return {"ok": all(item["ok"] for item in required), "company_id": config.company_id, "checks": checks}


def _database(path: Path) -> Dict[str, Any]:
    with sqlite3.connect(str(path)) as connection:
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    return {"ok": integrity == "ok", "integrity": integrity, "schema_version": version}


def _tenant_isolation(config: TenantConfig, path: Path) -> Dict[str, Any]:
    with sqlite3.connect(str(path)) as connection:
        rows = connection.execute("SELECT company_id FROM companies WHERE status='active' ORDER BY company_id").fetchall()
    companies = sorted(str(row[0]) for row in rows)
    return {"ok": companies == [config.company_id], "companies": companies}


def _codex_registration() -> Dict[str, Any]:
    path = Path.home() / ".codex" / "config.toml"
    return {"ok": path.exists() and "company-mailops-sales" in path.read_text(encoding="utf-8"), "path": str(path)}


def _claude_registration() -> Dict[str, Any]:
    executable = shutil.which("claude")
    cli_registered = False
    if executable:
        result = subprocess.run(
            [executable, "mcp", "get", "company-mailops-sales"],
            check=False, capture_output=True, text=True, timeout=10,
        )
        cli_registered = result.returncode == 0
    if sys.platform == "darwin":
        desktop = Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    elif os.name == "nt":
        desktop = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "Claude" / "claude_desktop_config.json"
    else:
        desktop = Path.home() / ".config" / "Claude" / "claude_desktop_config.json"
    registered = False
    if desktop.exists():
        value = json.loads(desktop.read_text(encoding="utf-8"))
        registered = isinstance(value, dict) and "company-mailops-sales" in (value.get("mcpServers") or {})
    return {"ok": cli_registered or registered, "cli": bool(executable), "cli_registered": cli_registered, "desktop_config": str(desktop), "desktop_registered": registered}


def _email(config: TenantConfig, paths: AppPaths, live: bool) -> Dict[str, Any]:
    client = email_client(config, paths)
    if not live:
        return {"ok": client is not None, "mode": "configured"}
    if hasattr(client, "health"):
        return client.health()
    messages = client.list_messages(limit=1)
    return {"ok": True, "sample_count": len(messages)}


def _calendar(config: TenantConfig, paths: AppPaths, live: bool) -> Dict[str, Any]:
    client = calendar_client(config, paths)
    if not live:
        return {"ok": client is not None, "mode": "configured"}
    return client.health()


def _phone(config: TenantConfig, paths: AppPaths, live: bool) -> Dict[str, Any]:
    client = phone_client(config, paths)
    if not live:
        return {"ok": client is not None, "mode": "configured"}
    return client.health()


def _crm(config: TenantConfig, paths: AppPaths, live: bool) -> Dict[str, Any]:
    if not paths.crm_manifest.exists():
        return {"ok": True, "configured": False}
    value = json.loads(paths.crm_manifest.read_text(encoding="utf-8"))
    integrations = value.get("integrations") or []
    if not isinstance(integrations, list):
        return {"ok": False, "configured": False, "count": 0}
    enabled = [item for item in integrations if isinstance(item, dict) and item.get("enabled")]
    if not live or not enabled:
        return {"ok": True, "configured": bool(integrations), "count": len(integrations), "live_checked": False}
    from .crm import CRMConnector
    connector = CRMConnector(StateStore(str(paths.database)), config.company_id, str(paths.crm_manifest))
    capabilities = [connector.capabilities(str(item.get("id") or ""), live=True) for item in enabled]
    return {
        "ok": all(bool(item.get("live_discovery")) for item in capabilities),
        "configured": True, "count": len(integrations), "live_checked": True,
        "providers": [str(item.get("provider") or item.get("id") or "") for item in enabled],
    }
