"""Portable onboarding, provider, agent-registration, and lifecycle contracts."""

import argparse
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from tests.company_os_fake import FakeCompanyOS
from velora_mailops.company_os_approvals import CompanyOSApprovalPending
from velora_mailops.database import StateStore
from velora_mailops.google_connectors import GmailClient
from velora_mailops.health import connector_health
from velora_mailops.installation import (
    MCP_NAME,
    build_config,
    command_uninstall,
    register_claude,
    register_codex,
    service_definition,
    set_active_tenant,
    unregister_claude,
)
from velora_mailops.oauth import GOOGLE_OAUTH, OAuthTokenManager
from velora_mailops.portable import AppPaths, TenantConfig, ensure_tenant_database, load_config, save_config
from velora_mailops.portable_mcp import PortableMCPServer


class _MemorySecrets:
    def __init__(self):
        self.values = {}

    def set(self, alias, value):
        self.values[alias] = value
        return "secret:" + alias

    def get(self, reference):
        return self.values[reference.replace("secret:", "", 1)]


class _Response:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self):
        return json.dumps(self.value).encode("utf-8")


def install_args(**changes):
    values = {
        "non_interactive": True, "company_name": "North Star Realty",
        "company_id": "north-star-realty", "email_provider": "gmail",
        "mailbox": "agent@example.com", "calendar_provider": "google",
        "phone_provider": "twilio", "google_client_id": "google-client",
        "google_client_secret": "", "google_calendar_id": "primary",
        "microsoft_client_id": "", "microsoft_client_secret": "",
        "twilio_account_sid": "AC123", "twilio_auth_token": "token",
        "twilio_from_number": "+15145550123", "port": 8765,
        "no_codex": False, "no_claude": False, "workspace": "",
        "home": "", "no_service": True,
    }
    values.update(changes)
    return argparse.Namespace(**values)


class PortableConfigurationTest(unittest.TestCase):
    def test_noninteractive_onboarding_has_no_embedded_secrets(self):
        config = build_config(install_args())
        self.assertEqual(config.company_id, "north-star-realty")
        self.assertEqual(config.email_provider, "gmail")
        text = json.dumps(config.to_dict())
        self.assertNotIn('"token"', text)
        self.assertIn("secret:twilio-auth-token", text)

    def test_each_tenant_uses_a_separate_database_path(self):
        with tempfile.TemporaryDirectory() as directory:
            first = AppPaths.discover(Path(directory) / "tenants" / "alpha")
            second = AppPaths.discover(Path(directory) / "tenants" / "beta")
            self.assertNotEqual(first.database, second.database)
            self.assertNotEqual(first.config, second.config)

    def test_config_round_trip_and_loopback_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            config = TenantConfig("alpha-realty", "Alpha Realty")
            save_config(config, path)
            self.assertEqual(load_config(path).company_id, "alpha-realty")
            with self.assertRaisesRegex(ValueError, "loopback"):
                TenantConfig("alpha-realty", "Alpha Realty", host="0.0.0.0").validate()


class AgentRegistrationTest(unittest.TestCase):
    def test_codex_registration_is_managed_and_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config_path = home / "tenant" / "config.json"
            config_path.parent.mkdir()
            register_codex(config_path, home)
            register_codex(config_path, home)
            text = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
            self.assertEqual(text.count("BEGIN COMPANY MAILOPS"), 1)
            self.assertIn("velora_mailops.portable_mcp", text)
            self.assertIn(str(config_path), text)

    def test_claude_desktop_fallback_preserves_unrelated_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            target = home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
            target.parent.mkdir(parents=True)
            target.write_text(json.dumps({
                "theme": "dark",
                "mcpServers": {"unrelated": {"command": "example"}},
            }), encoding="utf-8")
            config_path = home / "tenant" / "config.json"

            with mock.patch("velora_mailops.installation.shutil.which", return_value=None):
                result = register_claude(config_path, home=home)

            value = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(result["target"], "claude-desktop")
            self.assertEqual(value["theme"], "dark")
            self.assertEqual(value["mcpServers"]["unrelated"]["command"], "example")
            self.assertIn("velora_mailops.portable_mcp", value["mcpServers"][MCP_NAME]["args"])
            self.assertIn(str(config_path), value["mcpServers"][MCP_NAME]["args"])

    def test_claude_desktop_unregister_removes_only_managed_server(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            target = home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
            target.parent.mkdir(parents=True)
            target.write_text(json.dumps({
                "theme": "dark",
                "mcpServers": {
                    MCP_NAME: {"command": "python"},
                    "unrelated": {"command": "example"},
                },
            }), encoding="utf-8")

            with mock.patch("velora_mailops.installation.shutil.which", return_value=None):
                self.assertTrue(unregister_claude(home=home))

            value = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(value["theme"], "dark")
            self.assertNotIn(MCP_NAME, value["mcpServers"])
            self.assertEqual(value["mcpServers"]["unrelated"]["command"], "example")


class SafeUninstallTest(unittest.TestCase):
    def test_wrong_purge_confirmation_causes_no_uninstall_side_effect(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = AppPaths.discover(Path(directory))
            paths.ensure()
            save_config(TenantConfig("alpha-realty", "Alpha Realty"), paths.config)
            args = argparse.Namespace(home=directory, purge_data=True, confirm_company="wrong-company")
            with mock.patch("velora_mailops.installation.stop_service") as stop:
                with self.assertRaisesRegex(ValueError, "exact company ID"):
                    command_uninstall(args)
            stop.assert_not_called()

    def test_service_names_are_isolated_per_tenant(self):
        with tempfile.TemporaryDirectory() as directory:
            first = service_definition(TenantConfig("alpha-realty", "Alpha Realty"), AppPaths.discover(Path(directory) / "alpha"))
            second = service_definition(TenantConfig("beta-realty", "Beta Realty"), AppPaths.discover(Path(directory) / "beta"))
            identity = "label" if first["type"] == "launchd" else ("name" if first["type"] == "scheduled-task" else "unit")
            self.assertNotEqual(first[identity], second[identity])

    def test_uninstall_clears_only_the_active_tenant_registration(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict("os.environ", {"MAILOPS_HOME": directory}):
            paths = AppPaths.discover(Path(directory) / "tenants" / "alpha-realty")
            paths.ensure()
            save_config(TenantConfig(
                "alpha-realty", "Alpha Realty",
                agents={"codex": False, "claude": False},
            ), paths.config)
            ensure_tenant_database(load_config(paths.config), paths)
            set_active_tenant(paths)
            args = argparse.Namespace(home=str(paths.root), purge_data=False, confirm_company="")
            with mock.patch("velora_mailops.installation.stop_service"), \
                    mock.patch("velora_mailops.installation.unregister_codex") as codex, \
                    mock.patch("velora_mailops.installation.unregister_claude") as claude:
                self.assertEqual(command_uninstall(args), 0)
            codex.assert_called_once()
            claude.assert_called_once()
            self.assertFalse((Path(directory) / "active-tenant").exists())
            self.assertTrue(paths.database.exists())


class OAuthAndGmailTest(unittest.TestCase):
    def test_oauth_refresh_is_persisted_without_returning_refresh_token(self):
        secrets = _MemorySecrets()
        secrets.set("google-oauth-token", json.dumps({"refresh_token": "refresh", "expires_at": 0}))
        manager = OAuthTokenManager(GOOGLE_OAUTH, "client", "secret:google-oauth-token", secret_store=secrets)
        with mock.patch("urllib.request.urlopen", return_value=_Response({"access_token": "access", "expires_in": 3600})):
            self.assertEqual(manager.access_token(), "access")
        stored = json.loads(secrets.get("secret:google-oauth-token"))
        self.assertEqual(stored["refresh_token"], "refresh")
        self.assertGreater(stored["expires_at"], 0)

    def test_gmail_payload_maps_to_canonical_message(self):
        client = object.__new__(GmailClient)
        client.include_body = True
        client.list_attachments = lambda _message_id: []
        value = {
            "id": "gmail-1", "threadId": "thread-1", "internalDate": "1784653200000",
            "snippet": "Hello", "labelIds": ["INBOX", "UNREAD"],
            "payload": {"headers": [
                {"name": "From", "value": "Marie <marie@example.com>"},
                {"name": "To", "value": "agent@example.com"},
                {"name": "Subject", "value": "Interested in 1160 Mackay"},
                {"name": "Message-ID", "value": "<gmail-1@example.com>"},
            ], "body": {"data": "SGVsbG8"}},
        }
        message = client._message(value, "inbox")
        self.assertEqual(message.sender.address, "marie@example.com")
        self.assertEqual(message.body_text, "Hello")
        self.assertEqual(message.conversation_id, "thread-1")

    def test_gmail_health_proves_inbox_and_sent_scope(self):
        client = object.__new__(GmailClient)
        client.api = mock.Mock()
        client.api.request.side_effect = [
            {"emailAddress": "agent@example.com"}, {"id": "INBOX"}, {"id": "SENT"},
        ]
        result = client.health()
        self.assertTrue(result["ok"])
        self.assertTrue(result["inbox_access"])
        self.assertTrue(result["sent_access"])


class PortableMCPAndHealthTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.paths = AppPaths.discover(Path(self.temp.name))
        self.paths.ensure()
        self.config = TenantConfig(
            "alpha-realty", "Alpha Realty", agents={"codex": False, "claude": False},
        )
        save_config(self.config, self.paths.config)
        self.paths.crm_manifest.write_text('{"integrations": []}', encoding="utf-8")
        ensure_tenant_database(self.config, self.paths)

    def tearDown(self):
        self.temp.cleanup()

    def test_portable_mcp_exposes_live_connector_contract(self):
        server = PortableMCPServer(self.paths.config)
        names = {item["name"] for item in server.tools()}
        self.assertIn("connector_health_get", names)
        self.assertIn("calendar_events_list", names)
        self.assertIn("connector_action_propose", names)
        self.assertIn("connector_approved_execute", names)

    def test_configured_only_health_proves_database_tenant_and_crm(self):
        result = connector_health(self.config, self.paths, live=False)
        self.assertTrue(result["ok"])
        by_name = {item["name"]: item for item in result["checks"]}
        self.assertTrue(by_name["database"]["ok"])
        self.assertTrue(by_name["tenant-isolation"]["ok"])
        self.assertTrue(by_name["crm"]["ok"])

    def test_full_connector_matrix_passes_configuration_health_without_network(self):
        config = TenantConfig(
            "alpha-realty", "Alpha Realty", mailbox="agent@example.com",
            email_provider="gmail", calendar_provider="google", phone_provider="twilio",
            connectors={
                "google": {"client_id": "client", "token_reference": "secret:google-oauth-token"},
                "twilio": {"account_sid": "AC123", "from_number": "+15145550123", "auth_token_reference": "secret:twilio-auth-token"},
            }, agents={"codex": False, "claude": False},
        )
        result = connector_health(config, self.paths, live=False)
        self.assertTrue(result["ok"])
        names = {item["name"] for item in result["checks"] if item["ok"]}
        self.assertIn("email:gmail", names)
        self.assertIn("calendar:google", names)
        self.assertIn("phone:twilio", names)

    def test_phone_connector_action_cannot_execute_before_exact_approval(self):
        self.config.phone_provider = "twilio"
        self.config.connectors["twilio"] = {
            "account_sid": "AC123", "from_number": "+15145550123",
            "auth_token_reference": "secret:twilio-auth-token",
        }
        save_config(self.config, self.paths.config)
        server = PortableMCPServer(self.paths.config)
        proposal = server.propose_connector_action({
            "operation_id": "text-client-1", "operation": "phone.sms.send",
            "input": {"to": "+15145550124", "body": "Showing confirmed."},
            "evidence": [{"type": "operator_request", "id": "test"}],
            "reason": "Confirm the showing",
        })
        company_os = FakeCompanyOS().install(self)
        fake_phone = mock.Mock()
        with mock.patch("velora_mailops.portable_mcp.phone_client", return_value=fake_phone):
            with self.assertRaises(CompanyOSApprovalPending):
                server.execute_connector_action(proposal["approval_id"])
        fake_phone.send_sms.assert_not_called()
        company_os.approve_local(server.state, proposal["approval_id"], company=server.company_id)
        fake_phone = mock.Mock()
        fake_phone.send_sms.return_value = {"sid": "SM123", "status": "queued"}
        with mock.patch("velora_mailops.portable_mcp.phone_client", return_value=fake_phone):
            executed = server.execute_connector_action(proposal["approval_id"])
            replayed = server.execute_connector_action(proposal["approval_id"])
        self.assertFalse(executed["replayed"])
        self.assertTrue(replayed["replayed"])
        fake_phone.send_sms.assert_called_once()


if __name__ == "__main__":
    unittest.main()
