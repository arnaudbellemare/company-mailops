"""Portable tenant configuration and runtime paths.

This module is deliberately dependency-free so the installer can run before the
rest of MailOps is configured. Secrets never belong in the tenant JSON; connector
entries carry only secret aliases resolved by :mod:`velora_mailops.secret_store`.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional


CONFIG_VERSION = 1
SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _platform_data_home() -> Path:
    override = os.environ.get("MAILOPS_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "CompanyMailOps"
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        return Path(base or Path.home()) / "CompanyMailOps"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "company-mailops"


@dataclass(frozen=True)
class AppPaths:
    root: Path
    config: Path
    database: Path
    logs: Path
    backups: Path
    recordings: Path
    crm_manifest: Path

    @classmethod
    def discover(cls, root: Optional[Path] = None) -> "AppPaths":
        base = Path(root).expanduser().resolve() if root else _platform_data_home()
        return cls(
            root=base,
            config=base / "config.json",
            database=base / "data" / "mailops.db",
            logs=base / "logs",
            backups=base / "backups",
            recordings=base / "recordings",
            crm_manifest=base / "crm-integrations.json",
        )

    def ensure(self) -> None:
        for path in (self.root, self.database.parent, self.logs, self.backups, self.recordings):
            path.mkdir(parents=True, exist_ok=True)
            try:
                path.chmod(0o700)
            except OSError:
                pass


@dataclass
class TenantConfig:
    company_id: str
    company_name: str
    mailbox: str = ""
    email_provider: str = "none"
    calendar_provider: str = "none"
    phone_provider: str = "none"
    host: str = "127.0.0.1"
    port: int = 8765
    connectors: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    agents: Dict[str, bool] = field(default_factory=lambda: {"codex": True, "claude": True})
    workspace: str = ""
    config_version: int = CONFIG_VERSION

    def validate(self) -> None:
        if not SLUG_PATTERN.fullmatch(self.company_id):
            raise ValueError("Company ID must use lower-case letters, numbers, and single hyphens")
        if not self.company_name.strip():
            raise ValueError("Company name is required")
        if self.email_provider not in {"none", "outlook", "gmail"}:
            raise ValueError("Email provider must be none, outlook, or gmail")
        if self.calendar_provider not in {"none", "outlook", "google"}:
            raise ValueError("Calendar provider must be none, outlook, or google")
        if self.phone_provider not in {"none", "twilio"}:
            raise ValueError("Phone provider must be none or twilio")
        if self.host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Portable installs bind the dashboard to loopback only")
        if not 1 <= int(self.port) <= 65535:
            raise ValueError("Dashboard port must be between 1 and 65535")
        if self.email_provider != "none" and not self.mailbox.strip():
            raise ValueError("Mailbox is required when an email provider is enabled")
        for name, connector in self.connectors.items():
            if not isinstance(connector, dict):
                raise ValueError("Connector {} must be an object".format(name))
            for key, value in connector.items():
                if "secret" in key.lower() and value and not str(value).startswith("secret:"):
                    raise ValueError("Connector secrets must use secret:<alias> references")

    def to_dict(self) -> Dict[str, Any]:
        self.validate()
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Dict[str, Any]) -> "TenantConfig":
        if not isinstance(value, dict):
            raise ValueError("Tenant configuration must be a JSON object")
        known = {
            "company_id", "company_name", "mailbox", "email_provider",
            "calendar_provider", "phone_provider", "host", "port",
            "connectors", "agents", "workspace", "config_version",
        }
        config = cls(**{key: item for key, item in value.items() if key in known})
        config.validate()
        return config


def save_config(config: TenantConfig, path: Optional[Path] = None) -> Path:
    target = Path(path or AppPaths.discover().config)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(json.dumps(config.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        temporary.chmod(0o600)
    except OSError:
        pass
    temporary.replace(target)
    return target


def load_config(path: Optional[Path] = None) -> TenantConfig:
    target = Path(path or AppPaths.discover().config)
    return TenantConfig.from_dict(json.loads(target.read_text(encoding="utf-8")))


def config_environment(config: TenantConfig, paths: Optional[AppPaths] = None) -> Dict[str, str]:
    resolved = paths or AppPaths.discover()
    return {
        "MAILOPS_CONFIG": str(resolved.config),
        "MAILOPS_DB": str(resolved.database),
        "MAILOPS_COMPANY_ID": config.company_id,
        "MAILOPS_CRM_MANIFEST": str(resolved.crm_manifest),
        "MAILOPS_CALL_RECORDING_ROOT": str(resolved.recordings),
    }


def ensure_tenant_database(config: TenantConfig, paths: Optional[AppPaths] = None):
    """Initialize one tenant database and remove the legacy seed when unused."""
    from .database import StateStore, now_iso
    resolved = paths or AppPaths.discover()
    state = StateStore(str(resolved.database))
    timestamp = now_iso()
    with state.connect() as connection:
        connection.execute(
            """INSERT INTO companies(company_id,display_name,primary_mailbox,default_language,
            timezone,memory_provider,data_region,status,settings_json,created_at,updated_at)
            VALUES(?,?,?,'en','UTC','local','local','active','{}',?,?)
            ON CONFLICT(company_id) DO UPDATE SET display_name=excluded.display_name,
            primary_mailbox=excluded.primary_mailbox,status='active',updated_at=excluded.updated_at""",
            (config.company_id, config.company_name, config.mailbox, timestamp, timestamp),
        )
        if config.company_id != "gestion-velora":
            populated = connection.execute(
                "SELECT EXISTS(SELECT 1 FROM sales_people WHERE company_id='gestion-velora')"
            ).fetchone()[0]
            if not populated:
                connection.execute("DELETE FROM companies WHERE company_id='gestion-velora'")
    return state
