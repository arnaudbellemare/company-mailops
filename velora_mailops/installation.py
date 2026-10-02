"""Cross-platform installation, onboarding, lifecycle, and agent registration."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from .health import connector_health
from .portable import AppPaths, TenantConfig, ensure_tenant_database, load_config, save_config
from .provider_factory import oauth_manager
from .secret_store import SecretStore


MCP_NAME = "company-mailops-sales"
MANAGED_CODEX_START = "# BEGIN COMPANY MAILOPS (managed)"
MANAGED_CODEX_END = "# END COMPANY MAILOPS (managed)"


def resolve_paths(home: str = "") -> AppPaths:
    if home:
        return AppPaths.discover(Path(home))
    base = AppPaths.discover()
    active = base.root / "active-tenant"
    if active.exists():
        selected = Path(active.read_text(encoding="utf-8").strip())
        if selected.is_absolute():
            return AppPaths.discover(selected)
    return base


def set_active_tenant(paths: AppPaths) -> None:
    base = AppPaths.discover()
    base.root.mkdir(parents=True, exist_ok=True)
    pointer = base.root / "active-tenant"
    pointer.write_text(str(paths.root) + "\n", encoding="utf-8")


def is_active_tenant(paths: AppPaths) -> bool:
    pointer = AppPaths.discover().root / "active-tenant"
    if not pointer.exists():
        return False
    try:
        return Path(pointer.read_text(encoding="utf-8").strip()).resolve() == paths.root.resolve()
    except (OSError, ValueError):
        return False


def clear_active_tenant(paths: AppPaths) -> bool:
    pointer = AppPaths.discover().root / "active-tenant"
    if not is_active_tenant(paths):
        return False
    pointer.unlink(missing_ok=True)
    return True


def _slug(value: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", value.strip().lower())).strip("-")


def _prompt(label: str, default: str = "", input_fn: Callable[[str], str] = input) -> str:
    suffix = " [{}]".format(default) if default else ""
    return input_fn("{}{}: ".format(label, suffix)).strip() or default


def _choice(label: str, values: Iterable[str], default: str, input_fn: Callable[[str], str] = input) -> str:
    allowed = tuple(values)
    while True:
        value = _prompt("{} ({})".format(label, "/".join(allowed)), default, input_fn).lower()
        if value in allowed:
            return value
        print("Choose one of: {}".format(", ".join(allowed)))


def build_config(args: argparse.Namespace, input_fn: Callable[[str], str] = input) -> TenantConfig:
    interactive = not args.non_interactive
    company_name = args.company_name or (_prompt("Company name", input_fn=input_fn) if interactive else "")
    company_id = args.company_id or _slug(company_name)
    if interactive and not args.company_id:
        company_id = _prompt("Company ID", company_id, input_fn)
    email_provider = args.email_provider or (_choice("Email provider", ("outlook", "gmail", "none"), "outlook", input_fn) if interactive else "none")
    mailbox = args.mailbox or (_prompt("Mailbox address", input_fn=input_fn) if interactive and email_provider != "none" else "")
    calendar_default = "google" if email_provider == "gmail" else ("outlook" if email_provider == "outlook" else "none")
    calendar_provider = args.calendar_provider or (_choice("Calendar provider", ("outlook", "google", "none"), calendar_default, input_fn) if interactive else "none")
    phone_provider = args.phone_provider or (_choice("Phone provider", ("twilio", "none"), "none", input_fn) if interactive else "none")
    connectors: Dict[str, Dict[str, Any]] = {}

    if email_provider == "gmail" or calendar_provider == "google":
        client_id = args.google_client_id or (_prompt("Google OAuth client ID", input_fn=input_fn) if interactive else "")
        if not client_id:
            raise ValueError("Google OAuth client ID is required")
        connectors["google"] = {
            "client_id": client_id,
            "client_secret_reference": "secret:google-client-secret" if args.google_client_secret else "",
            "token_reference": "secret:google-oauth-token",
            "calendar_id": args.google_calendar_id or "primary",
        }
    if email_provider == "outlook" or calendar_provider == "outlook":
        client_id = args.microsoft_client_id or (_prompt("Microsoft OAuth client ID", input_fn=input_fn) if interactive else "")
        if not client_id:
            raise ValueError("Microsoft OAuth client ID is required")
        connectors["microsoft"] = {
            "client_id": client_id,
            "client_secret_reference": "secret:microsoft-client-secret" if args.microsoft_client_secret else "",
            "token_reference": "secret:microsoft-oauth-token",
        }
    if phone_provider == "twilio":
        account_sid = args.twilio_account_sid or (_prompt("Twilio account SID", input_fn=input_fn) if interactive else "")
        from_number = args.twilio_from_number or (_prompt("Twilio phone number", input_fn=input_fn) if interactive else "")
        if not account_sid or not from_number:
            raise ValueError("Twilio account SID and phone number are required")
        connectors["twilio"] = {
            "account_sid": account_sid,
            "from_number": from_number,
            "auth_token_reference": "secret:twilio-auth-token",
        }

    return TenantConfig(
        company_id=company_id,
        company_name=company_name,
        mailbox=mailbox,
        email_provider=email_provider,
        calendar_provider=calendar_provider,
        phone_provider=phone_provider,
        host="127.0.0.1",
        port=args.port,
        connectors=connectors,
        agents={"codex": not args.no_codex, "claude": not args.no_claude},
        workspace=args.workspace or "",
    )


def store_supplied_secrets(args: argparse.Namespace, paths: AppPaths) -> None:
    store = SecretStore(paths.root)
    values = {
        "google-client-secret": args.google_client_secret,
        "microsoft-client-secret": args.microsoft_client_secret,
        "twilio-auth-token": args.twilio_auth_token,
    }
    for alias, value in values.items():
        if value:
            store.set(alias, value)


def _plugin_root() -> Path:
    return Path(__file__).resolve().parent / "agent_package" / "company-mailops"


def install_agent_skills(config: TenantConfig) -> Dict[str, str]:
    source = _plugin_root() / "skills"
    if not source.exists():
        raise ValueError("Bundled agent skills are missing")
    destinations: Dict[str, str] = {}
    for agent, enabled in config.agents.items():
        if not enabled:
            continue
        base = Path.home() / (".codex" if agent == "codex" else ".claude") / "skills"
        base.mkdir(parents=True, exist_ok=True)
        for item in source.iterdir():
            if not item.is_dir():
                continue
            target = base / item.name
            temporary = base / (item.name + ".installing")
            if temporary.exists():
                shutil.rmtree(str(temporary))
            shutil.copytree(str(item), str(temporary))
            if target.exists():
                shutil.rmtree(str(target))
            temporary.replace(target)
        destinations[agent] = str(base)
    return destinations


def _mcp_command(config_path: Path) -> List[str]:
    return [sys.executable, "-m", "velora_mailops.portable_mcp", "--config", str(config_path)]


def register_codex(config_path: Path, home: Optional[Path] = None) -> Dict[str, Any]:
    target = (home or Path.home()) / ".codex" / "config.toml"
    target.parent.mkdir(parents=True, exist_ok=True)
    existing = target.read_text(encoding="utf-8") if target.exists() else ""
    pattern = re.compile(re.escape(MANAGED_CODEX_START) + r".*?" + re.escape(MANAGED_CODEX_END) + r"\n?", re.DOTALL)
    command = _mcp_command(config_path)
    block = "\n".join([
        MANAGED_CODEX_START,
        "[mcp_servers.{}]".format(MCP_NAME),
        "command = {}".format(json.dumps(command[0])),
        "args = {}".format(json.dumps(command[1:])),
        MANAGED_CODEX_END,
        "",
    ])
    updated = pattern.sub("", existing).rstrip() + "\n\n" + block
    temporary = target.with_suffix(".toml.tmp")
    temporary.write_text(updated.lstrip(), encoding="utf-8")
    temporary.replace(target)
    return {"registered": True, "path": str(target), "command": command}


def _claude_desktop_config(home: Optional[Path] = None) -> Path:
    user_home = home or Path.home()
    if sys.platform == "darwin":
        return user_home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or user_home / "AppData" / "Roaming")
        return base / "Claude" / "claude_desktop_config.json"
    return user_home / ".config" / "Claude" / "claude_desktop_config.json"


def register_claude(
    config_path: Path,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    executable = shutil.which("claude")
    command = _mcp_command(config_path)
    if not executable:
        target = _claude_desktop_config(home)
        target.parent.mkdir(parents=True, exist_ok=True)
        value = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
        if not isinstance(value, dict):
            raise ValueError("Claude Desktop configuration must contain a JSON object")
        servers = value.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError("Claude Desktop mcpServers must contain a JSON object")
        servers[MCP_NAME] = {"command": command[0], "args": command[1:]}
        temporary = target.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temporary.replace(target)
        return {"registered": True, "target": "claude-desktop", "path": str(target), "command": command}
    runner([executable, "mcp", "remove", "--scope", "user", MCP_NAME], check=False, capture_output=True, text=True)
    result = runner(
        [executable, "mcp", "add", "--scope", "user", MCP_NAME, "--", *command],
        check=False, capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError("Claude MCP registration failed: {}".format((result.stderr or result.stdout).strip()[:500]))
    return {"registered": True, "target": "claude-code", "command": command}


def unregister_claude(home: Optional[Path] = None) -> bool:
    removed = False
    executable = shutil.which("claude")
    if executable:
        result = subprocess.run([executable, "mcp", "remove", "--scope", "user", MCP_NAME], check=False, capture_output=True)
        removed = result.returncode == 0
    target = _claude_desktop_config(home)
    if target.exists():
        value = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            return removed
        servers = value.get("mcpServers") if isinstance(value.get("mcpServers"), dict) else {}
        if MCP_NAME in servers:
            del servers[MCP_NAME]
            temporary = target.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            temporary.replace(target)
            removed = True
    return removed


def unregister_codex(home: Optional[Path] = None) -> bool:
    target = (home or Path.home()) / ".codex" / "config.toml"
    if not target.exists():
        return False
    existing = target.read_text(encoding="utf-8")
    pattern = re.compile(re.escape(MANAGED_CODEX_START) + r".*?" + re.escape(MANAGED_CODEX_END) + r"\n?", re.DOTALL)
    updated = pattern.sub("", existing)
    if updated == existing:
        return False
    target.write_text(updated.rstrip() + "\n", encoding="utf-8")
    return True


def backup(paths: AppPaths, label: str = "manual") -> Path:
    paths.ensure()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    archive = paths.backups / "mailops-{}-{}.zip".format(label, stamp)
    with tempfile.TemporaryDirectory(prefix="mailops-backup-") as directory:
        snapshot = Path(directory) / "mailops.db"
        if paths.database.exists():
            with sqlite3.connect(str(paths.database)) as source, sqlite3.connect(str(snapshot)) as destination:
                source.backup(destination)
        with zipfile.ZipFile(str(archive), "w", compression=zipfile.ZIP_DEFLATED) as handle:
            for path, name in ((snapshot, "data/mailops.db"), (paths.config, "config.json"), (paths.crm_manifest, "crm-integrations.json")):
                if path.exists():
                    handle.write(str(path), name)
    try:
        archive.chmod(0o600)
    except OSError:
        pass
    return archive


def command_install(args: argparse.Namespace) -> int:
    config = build_config(args)
    if not args.non_interactive:
        if "google" in config.connectors and not args.google_client_secret:
            args.google_client_secret = getpass.getpass("Google OAuth client secret (leave blank for a public client): ")
            if args.google_client_secret:
                config.connectors["google"]["client_secret_reference"] = "secret:google-client-secret"
        if "microsoft" in config.connectors and not args.microsoft_client_secret:
            args.microsoft_client_secret = getpass.getpass("Microsoft OAuth client secret (leave blank for a public client): ")
            if args.microsoft_client_secret:
                config.connectors["microsoft"]["client_secret_reference"] = "secret:microsoft-client-secret"
        if config.phone_provider == "twilio" and not args.twilio_auth_token:
            args.twilio_auth_token = getpass.getpass("Twilio auth token: ")
            if not args.twilio_auth_token:
                raise ValueError("Twilio auth token is required")
    paths = AppPaths.discover(Path(args.home)) if args.home else AppPaths.discover(AppPaths.discover().root / "tenants" / config.company_id)
    paths.ensure()
    store_supplied_secrets(args, paths)
    save_config(config, paths.config)
    set_active_tenant(paths)
    if not paths.crm_manifest.exists():
        paths.crm_manifest.write_text('{"integrations": []}\n', encoding="utf-8")
    ensure_tenant_database(config, paths)
    skills = install_agent_skills(config)
    agents: Dict[str, Any] = {}
    if config.agents.get("codex"):
        agents["codex"] = register_codex(paths.config)
    if config.agents.get("claude"):
        agents["claude"] = register_claude(paths.config)
    service = install_service(config, paths, apply=not args.no_service)
    output = {"installed": True, "home": str(paths.root), "config": str(paths.config), "skills": skills, "agents": agents, "service": service}
    print(json.dumps(output, indent=2))
    return 0


def command_connect(args: argparse.Namespace) -> int:
    paths = resolve_paths(args.home)
    config = load_config(paths.config)
    connector = "google" if args.provider == "google" else "microsoft"
    result = oauth_manager(config, connector, paths).authorize(callback_port=args.callback_port)
    print(json.dumps({"provider": args.provider, **result}, indent=2))
    return 0


def command_health(args: argparse.Namespace) -> int:
    paths = resolve_paths(args.home)
    result = connector_health(load_config(paths.config), paths, live=not args.configured_only)
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


def command_backup(args: argparse.Namespace) -> int:
    paths = resolve_paths(args.home)
    print(json.dumps({"backup": str(backup(paths, args.label))}, indent=2))
    return 0


def command_upgrade(args: argparse.Namespace) -> int:
    paths = resolve_paths(args.home)
    archive = backup(paths, "pre-upgrade")
    package = args.package or "velora-mailops"
    command = [sys.executable, "-m", "pip", "install", "--upgrade", package]
    result = subprocess.run(command, check=False)
    if result.returncode != 0:
        raise RuntimeError("Upgrade failed; your pre-upgrade backup is {}".format(archive))
    print(json.dumps({"upgraded": True, "backup": str(archive), "package": package}, indent=2))
    return 0


def command_uninstall(args: argparse.Namespace) -> int:
    paths = resolve_paths(args.home)
    config = load_config(paths.config) if paths.config.exists() else None
    if args.purge_data and (not config or args.confirm_company != config.company_id):
        raise ValueError("--purge-data requires --confirm-company with the exact company ID")
    archive = backup(paths, "pre-uninstall") if paths.database.exists() else None
    stop_service(paths, apply=True)
    active = is_active_tenant(paths)
    if active:
        unregister_codex()
        unregister_claude()
    if config and active:
        for agent, enabled in config.agents.items():
            if enabled:
                for skill in ("company-mailops", "company-field-sales"):
                    target = Path.home() / (".codex" if agent == "codex" else ".claude") / "skills" / skill
                    if target.exists():
                        shutil.rmtree(str(target))
    clear_active_tenant(paths)
    purged = False
    if args.purge_data:
        if archive:
            retained_root = AppPaths.discover().root / "uninstall-backups"
            retained_root.mkdir(parents=True, exist_ok=True)
            retained = retained_root / archive.name
            shutil.copy2(str(archive), str(retained))
            archive = retained
        shutil.rmtree(str(paths.root))
        purged = True
    print(json.dumps({"uninstalled": True, "data_purged": purged, "backup": str(archive) if archive else "", "data_home": str(paths.root)}, indent=2))
    return 0


def service_definition(config: TenantConfig, paths: AppPaths) -> Dict[str, Any]:
    command = [sys.executable, "-m", "velora_mailops.portable_dashboard", "--config", str(paths.config)]
    service_id = _slug(config.company_id) or "tenant"
    if sys.platform == "darwin":
        label = "com.companymailops.dashboard.{}".format(service_id)
        return {"type": "launchd", "label": label, "path": str(Path.home() / "Library" / "LaunchAgents" / (label + ".plist")), "command": command}
    if os.name == "nt":
        return {"type": "scheduled-task", "name": "CompanyMailOpsDashboard-{}".format(service_id), "command": command}
    unit = "company-mailops-{}.service".format(service_id)
    return {"type": "systemd-user", "unit": unit, "path": str(Path.home() / ".config" / "systemd" / "user" / unit), "command": command}


def install_service(config: TenantConfig, paths: AppPaths, apply: bool = True) -> Dict[str, Any]:
    definition = service_definition(config, paths)
    if not apply:
        return {**definition, "installed": False}
    command = definition["command"]
    if definition["type"] == "launchd":
        import plistlib
        target = Path(definition["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(plistlib.dumps({
            "Label": definition["label"], "ProgramArguments": command,
            "RunAtLoad": True, "KeepAlive": True,
            "StandardOutPath": str(paths.logs / "dashboard.log"),
            "StandardErrorPath": str(paths.logs / "dashboard.error.log"),
        }))
        subprocess.run(["launchctl", "bootout", "gui/{}/{}".format(os.getuid(), definition["label"])], check=False, capture_output=True)
        subprocess.run(["launchctl", "bootstrap", "gui/{}".format(os.getuid()), str(target)], check=True)
    elif definition["type"] == "systemd-user":
        target = Path(definition["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        escaped = " ".join(json.dumps(part) for part in command)
        target.write_text("[Unit]\nDescription=Company MailOps dashboard\n\n[Service]\nExecStart={}\nRestart=on-failure\n\n[Install]\nWantedBy=default.target\n".format(escaped), encoding="utf-8")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", definition["unit"]], check=True)
    else:
        task_command = subprocess.list2cmdline(command)
        subprocess.run(["schtasks", "/Create", "/F", "/SC", "ONLOGON", "/TN", definition["name"], "/TR", task_command], check=True)
        subprocess.run(["schtasks", "/Run", "/TN", definition["name"]], check=False)
    return {**definition, "installed": True}


def stop_service(paths: AppPaths, apply: bool = True) -> Dict[str, Any]:
    config = load_config(paths.config) if paths.config.exists() else TenantConfig("unknown", "Unknown")
    definition = service_definition(config, paths)
    if not apply:
        return {**definition, "removed": False}
    if definition["type"] == "launchd":
        subprocess.run(["launchctl", "bootout", "gui/{}/{}".format(os.getuid(), definition["label"])], check=False, capture_output=True)
        Path(definition["path"]).unlink(missing_ok=True)
    elif definition["type"] == "systemd-user":
        subprocess.run(["systemctl", "--user", "disable", "--now", definition["unit"]], check=False, capture_output=True)
        Path(definition["path"]).unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    else:
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", definition["name"]], check=False, capture_output=True)
    return {**definition, "removed": True}


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Install and operate Company MailOps")
    sub = result.add_subparsers(dest="command", required=True)
    install = sub.add_parser("install", help="Run portable onboarding and register Codex/Claude")
    install.add_argument("--home", default="")
    install.add_argument("--company-name", default="")
    install.add_argument("--company-id", default="")
    install.add_argument("--mailbox", default="")
    install.add_argument("--email-provider", choices=["outlook", "gmail", "none"], default="")
    install.add_argument("--calendar-provider", choices=["outlook", "google", "none"], default="")
    install.add_argument("--phone-provider", choices=["twilio", "none"], default="")
    install.add_argument("--google-client-id", default="")
    install.add_argument("--google-client-secret", default="")
    install.add_argument("--google-calendar-id", default="primary")
    install.add_argument("--microsoft-client-id", default="")
    install.add_argument("--microsoft-client-secret", default="")
    install.add_argument("--twilio-account-sid", default="")
    install.add_argument("--twilio-auth-token", default="")
    install.add_argument("--twilio-from-number", default="")
    install.add_argument("--workspace", default="")
    install.add_argument("--port", type=int, default=8765)
    install.add_argument("--no-codex", action="store_true")
    install.add_argument("--no-claude", action="store_true")
    install.add_argument("--no-service", action="store_true")
    install.add_argument("--non-interactive", action="store_true")
    install.set_defaults(func=command_install)
    connect = sub.add_parser("connect", help="Authorize Gmail/Google or Microsoft/Outlook OAuth")
    connect.add_argument("provider", choices=["google", "microsoft"])
    connect.add_argument("--home", default="")
    connect.add_argument("--callback-port", type=int, default=0)
    connect.set_defaults(func=command_connect)
    health = sub.add_parser("health", help="Verify installation and live connectors")
    health.add_argument("--home", default="")
    health.add_argument("--configured-only", action="store_true")
    health.set_defaults(func=command_health)
    backup_cmd = sub.add_parser("backup", help="Create a consistent portable backup")
    backup_cmd.add_argument("--home", default="")
    backup_cmd.add_argument("--label", default="manual")
    backup_cmd.set_defaults(func=command_backup)
    upgrade = sub.add_parser("upgrade", help="Back up, then upgrade the installed package")
    upgrade.add_argument("--home", default="")
    upgrade.add_argument("--package", default="")
    upgrade.set_defaults(func=command_upgrade)
    uninstall = sub.add_parser("uninstall", help="Remove services and agent registration; keep data by default")
    uninstall.add_argument("--home", default="")
    uninstall.add_argument("--purge-data", action="store_true")
    uninstall.add_argument("--confirm-company", default="")
    uninstall.set_defaults(func=command_uninstall)
    return result


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
