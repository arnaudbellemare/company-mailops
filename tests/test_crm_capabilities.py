import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.company_os_fake import FakeCompanyOS
from velora_mailops.crm import CRMConnector
from velora_mailops.crm_adapter import CRMAdapterSDK
from velora_mailops.crm_capabilities import CRMCapabilityManifest
from velora_mailops.crm_mcp import CRMIntegrationRegistry
from velora_mailops.database import StateStore
from velora_mailops.pipedrive_mcp import PipedriveClient, PipedriveMCPServer, TOOL_ROUTES


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "crm"
MOCK_SERVER = ROOT / "tests" / "fixtures" / "mock_crm_mcp.py"


def profile(name):
    return json.loads((FIXTURES / "{}-capabilities.json".format(name)).read_text())


class CRMCapabilityManifestTests(unittest.TestCase):
    def test_two_adapter_profiles_pass_the_same_contract(self):
        for name in ("pipedrive", "hubspot"):
            value = CRMCapabilityManifest(profile(name))
            self.assertTrue(value.plan_operation("person", "list")["supported"])
            self.assertTrue(value.plan_operation("deal", "read")["read_only"])
            self.assertTrue(value.plan_operation("deal", "update")["approval_required"])
            self.assertTrue(value.plan_operation("deal", "update")["idempotent"])
            unsupported = value.plan_operation("document", "create")
            self.assertFalse(unsupported["supported"])
            self.assertEqual(unsupported["reason"], "explicitly_unsupported")
            self.assertTrue(value.deltas["supported"])
            self.assertTrue(value.webhooks["supported"])
            self.assertEqual(value.pagination["style"], "cursor")

    def test_unknown_server_tool_defaults_to_protected_write(self):
        value = CRMCapabilityManifest(profile("pipedrive"))
        unknown = value.tool_policy("custom_delete_everything")
        self.assertFalse(unknown["declared"])
        self.assertFalse(unknown["read_only"])
        self.assertEqual(unknown["risk"], "high")
        self.assertTrue(unknown["approval_required"])
        misleading = value.tool_policy("list_every_custom_secret")
        self.assertFalse(misleading["read_only"])
        self.assertTrue(misleading["approval_required"])

    def test_write_cannot_be_declared_without_approval(self):
        value = profile("pipedrive")
        value["resources"]["deal"]["operations"]["update"]["approval_required"] = False
        with self.assertRaises(ValueError):
            CRMCapabilityManifest(value)


class CRMAdapterSDKTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.manifest = Path(self.temp.name) / "crm-integrations.json"
        self.registry = CRMIntegrationRegistry(str(self.manifest))
        for name, secret in (
            ("pipedrive", "PIPEDRIVE_ACCESS_TOKEN"),
            ("hubspot", "HUBSPOT_ACCESS_TOKEN"),
        ):
            self.registry.register({
                "id": name,
                "display_name": name.title(),
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(MOCK_SERVER), name],
                "env": {secret: "env:{}".format(secret)},
                "enabled": True,
                "capabilities": profile(name),
            })
        self.sdk = CRMAdapterSDK(self.registry)

    def tearDown(self):
        self.temp.cleanup()

    @patch.dict(os.environ, {
        "PIPEDRIVE_ACCESS_TOKEN": "fixture-token",
        "HUBSPOT_ACCESS_TOKEN": "fixture-token",
    })
    def test_mock_provider_live_discovery_matches_both_adapter_profiles(self):
        for name in ("pipedrive", "hubspot"):
            report = self.sdk.describe(name, live=True, timeout=5)["capabilities"]
            self.assertEqual(report["missing_declared_tools"], [])
            self.assertEqual(len(report["undeclared_server_tools"]), 1)
            self.assertEqual(report["undeclared_server_tools"][0]["risk"], "high")
            self.assertTrue(all(item["available"] for item in report["operations"]))

    def test_unsupported_operation_is_visible_before_execution(self):
        result = self.sdk.plan_operation("pipedrive", "document", "create")
        self.assertFalse(result["supported"])
        self.assertEqual(result["reason"], "explicitly_unsupported")
        self.assertEqual(result["integration_id"], "pipedrive")

    def test_manifest_is_private_and_does_not_contain_secret_values(self):
        mode = stat.S_IMODE(self.manifest.stat().st_mode)
        self.assertEqual(mode, 0o600)
        text = self.manifest.read_text()
        self.assertIn("env:PIPEDRIVE_ACCESS_TOKEN", text)
        self.assertNotIn("fixture-token", text)

    def test_registry_rejects_capability_secret_not_configured_in_env(self):
        with self.assertRaises(ValueError):
            self.registry.register({
                "id": "invalid",
                "display_name": "Invalid",
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(MOCK_SERVER), "pipedrive"],
                "env": {},
                "enabled": False,
                "capabilities": profile("pipedrive"),
            })

    def test_connector_uses_declared_policy_and_unknown_write_remains_protected(self):
        state = StateStore(str(Path(self.temp.name) / "state.db"))
        connector = CRMConnector(state, manifest=str(self.manifest))
        declared = connector.plan_operation("pipedrive", "deal", "update")
        self.assertEqual(declared["tool"], "pipedrive_update_deal")
        self.assertEqual(declared["risk"], "high")
        proposal = connector.call(
            "pipedrive", "custom_delete_everything", {"scope": "all"},
        )
        self.assertFalse(proposal.executed)
        approval = state.rows(
            "SELECT risk_level,arguments_json,status FROM approval_requests WHERE approval_id=?",
            (proposal.approval_id,),
        )[0]
        self.assertEqual(approval["risk_level"], "high")
        self.assertEqual(approval["status"], "pending")

    def test_pipedrive_profile_covers_the_certification_surface(self):
        manifest = self.sdk.manifest("pipedrive")
        expected = {
            "person", "organization", "lead", "deal", "pipeline", "stage",
            "activity", "product", "note", "document", "webhook",
        }
        self.assertTrue(expected.issubset(set(manifest.resources)))
        for entity in expected:
            self.assertTrue(
                any(value["operation"].startswith(entity + ".") for value in manifest.report()["operations"]),
                entity,
            )
        self.assertEqual(manifest.authentication["type"], "oauth2_authorization_code")
        self.assertEqual(manifest.authentication["secret_names"], ["PIPEDRIVE_ACCESS_TOKEN"])

    @patch.dict(os.environ, {"PIPEDRIVE_ACCESS_TOKEN": "fixture-token"})
    def test_every_declared_pipedrive_read_passes_sandbox_smoke(self):
        state = StateStore(str(Path(self.temp.name) / "sandbox-state.db"))
        connector = CRMConnector(state, manifest=str(self.manifest))
        operations = self.sdk.manifest("pipedrive").report()["operations"]
        reads = [value for value in operations if value["read_only"]]
        self.assertGreaterEqual(len(reads), 20)
        for operation in reads:
            result = connector.call(
                "pipedrive", operation["tool"], {"limit": 2, "fixture": operation["operation"]},
                timeout=5,
            )
            self.assertTrue(result.executed, operation["operation"])
            self.assertTrue(result.read_only, operation["operation"])
            self.assertEqual(result.result["content"][0]["type"], "text")

    @patch.dict(os.environ, {"PIPEDRIVE_ACCESS_TOKEN": "fixture-token"})
    def test_approved_pipedrive_write_is_exact_and_replay_safe(self):
        state = StateStore(str(Path(self.temp.name) / "write-state.db"))
        connector = CRMConnector(state, manifest=str(self.manifest))
        arguments = {"id": 42, "title": "Approved revision", "operation_id": "visit-42-stage"}
        proposal = connector.call("pipedrive", "pipedrive_update_deal", arguments, timeout=5)
        exact = proposal.result["approval_arguments"]
        FakeCompanyOS().install(self).approve_local(state, proposal.approval_id)

        executed = connector.call(
            "pipedrive", "pipedrive_update_deal", arguments,
            approval_id=proposal.approval_id, timeout=5,
        )
        replay = connector.call(
            "pipedrive", "pipedrive_update_deal", arguments,
            approval_id=proposal.approval_id, timeout=5,
        )
        self.assertTrue(executed.executed)
        self.assertFalse(executed.replayed)
        self.assertTrue(replay.replayed)
        self.assertEqual(executed.result, replay.result)
        receipts = state.rows("SELECT * FROM crm_tool_executions WHERE approval_id=?", (proposal.approval_id,))
        self.assertEqual(len(receipts), 1)
        audit = state.rows("SELECT * FROM audit_events WHERE action='crm.tool.write'")
        self.assertEqual(len(audit), 1)


class PipedriveHTTPAdapterTests(unittest.TestCase):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return None

        def read(self):
            return json.dumps({"success": True, "data": [{"id": 42, "name": "Sandbox"}]}).encode()

    def setUp(self):
        self.client = PipedriveClient(
            "sandbox-access-token", "https://api.pipedrive.test",
        )

    def test_real_adapter_surface_matches_certified_manifest(self):
        manifest_tools = {
            operation["tool"] for operation in CRMCapabilityManifest(profile("pipedrive")).report()["operations"]
        }
        self.assertEqual(manifest_tools, set(TOOL_ROUTES))
        self.assertEqual(manifest_tools, {tool["name"] for tool in PipedriveMCPServer.tools()})

    @patch("urllib.request.urlopen")
    def test_bearer_auth_query_and_json_write_are_provider_compatible(self, urlopen):
        urlopen.side_effect = [self.Response(), self.Response()]
        listing = self.client.call("pipedrive_list_persons", {"limit": 2, "cursor": "next"})
        updated = self.client.call("pipedrive_update_deal", {
            "id": 42, "title": "Revised", "operation_id": "stable-operation",
        })
        self.assertTrue(listing["success"])
        self.assertTrue(updated["success"])
        list_request = urlopen.call_args_list[0].args[0]
        update_request = urlopen.call_args_list[1].args[0]
        self.assertEqual(list_request.get_header("Authorization"), "Bearer sandbox-access-token")
        self.assertIn("limit=2", list_request.full_url)
        self.assertIn("cursor=next", list_request.full_url)
        self.assertEqual(update_request.method, "PATCH")
        self.assertEqual(update_request.full_url, "https://api.pipedrive.test/api/v2/deals/42")
        self.assertEqual(json.loads(update_request.data.decode()), {"title": "Revised"})

    def test_non_loopback_plaintext_endpoint_is_rejected(self):
        with self.assertRaises(ValueError):
            PipedriveClient("token", "http://crm.example.test")


if __name__ == "__main__":
    unittest.main()
