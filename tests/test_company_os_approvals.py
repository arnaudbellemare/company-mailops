"""The Company OS approval client and the setup path that feeds it."""

import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from tests.company_os_fake import FakeCompanyOS
from velora_mailops import cli
from velora_mailops.agents import argument_hash, canonical_json
from velora_mailops.company_os_approvals import (
    COMPANY_ID_ALIAS, TOKEN_ALIAS, URL_ALIAS,
    CompanyOSApprovalError, CompanyOSApprovalPending, CompanyOSApprovalRejected, CompanyOSConfig,
    CompanyOSNotConfigured, CompanyOSUnavailable, approval_key, load_config, require_company_os_grant,
    store_config,
)
from velora_mailops.secret_store import SecretStore


ARGS = {"operation_id": "op-1", "operation": "person.create", "input": {"display_name": "Sam"}}


class MemorySecrets:
    """Stands in for SecretStore so no test touches the real keychain."""

    def __init__(self, **values):
        self.values = dict(values)

    def get(self, alias):
        if alias not in self.values:
            raise ValueError("Secret {} is not configured".format(alias))
        return self.values[alias]

    def set(self, alias, value):
        self.values[alias] = value
        return "secret:" + alias


class ApprovalKeyTests(unittest.TestCase):
    def test_key_is_stable_and_matches_the_contract_formula(self):
        import hashlib

        key = approval_key("co-uuid", "gestion-velora", "sales.record.write", ARGS)
        self.assertEqual(key, approval_key("co-uuid", "gestion-velora", "sales.record.write", dict(reversed(list(ARGS.items())))))
        expected = "approval:v1:" + hashlib.sha256(canonical_json({
            "schema": "hsm.company_os.mailops_effect.v1", "company_id": "co-uuid",
            "mailops_company": "gestion-velora", "action": "sales.record.write",
            "argument_hash": argument_hash(ARGS),
        }).encode("utf-8")).hexdigest()
        self.assertEqual(key, expected)
        self.assertRegex(key, r"^approval:v1:[0-9a-f]{64}$")

    def test_key_changes_with_every_input(self):
        base = approval_key("co-uuid", "gestion-velora", "sales.record.write", ARGS)
        variants = [
            approval_key("other-co", "gestion-velora", "sales.record.write", ARGS),
            approval_key("co-uuid", "second-company", "sales.record.write", ARGS),
            approval_key("co-uuid", "gestion-velora", "connector.action", ARGS),
            approval_key("co-uuid", "gestion-velora", "sales.record.write", dict(ARGS, input={"display_name": "Sam2"})),
        ]
        self.assertEqual(len({base, *variants}), 5)


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeCompanyOS()
        self.fake.start()
        self.addCleanup(self.fake.stop)

    def grant(self, **kwargs):
        return require_company_os_grant(
            "sales.record.write", ARGS, "approval-abc", "Create Sam", mailops_company="gestion-velora",
            config=self.fake.config, **kwargs,
        )

    def test_request_shape_matches_the_contract(self):
        with self.assertRaises(CompanyOSApprovalPending):
            self.grant()
        post = self.fake.posts[0]
        self.assertEqual(post["path"], "/api/company/companies/{}/external-effect-approvals".format(self.fake.company_id))
        self.assertEqual(post["headers"]["x-hsm-principal-token"], self.fake.token)
        self.assertEqual(post["headers"]["x-hsm-principal-company-id"], self.fake.company_id)
        self.assertEqual(post["headers"]["content-type"], "application/json")
        self.assertEqual(post["body"], {
            "approval_key": approval_key(self.fake.company_id, "gestion-velora", "sales.record.write", ARGS),
            "tool_name": "sales.record.write", "summary": "Create Sam", "requester_ref": "approval-abc",
        })

    def test_pending_does_not_grant_and_surfaces_the_request_id(self):
        with self.assertRaises(CompanyOSApprovalPending) as caught:
            self.grant()
        entry = next(iter(self.fake.entries.values()))
        self.assertEqual(caught.exception.approval_request_id, entry["request_id"])
        self.assertIn(entry["request_id"], str(caught.exception))
        self.assertIn("Company OS", str(caught.exception))
        # asking again while still pending files no second request
        with self.assertRaises(CompanyOSApprovalPending) as again:
            self.grant()
        self.assertEqual(again.exception.approval_request_id, entry["request_id"])

    def test_human_approval_yields_one_grant_then_requires_a_new_one(self):
        key = self.fake.approve_action("sales.record.write", ARGS, by="human:arnaud")
        granted = self.grant()
        self.assertEqual(granted["status"], "allowed")
        self.assertEqual(granted["decided_by"], "human:arnaud")
        self.assertEqual(granted["approval_key"], key)
        with self.assertRaises(CompanyOSApprovalPending):
            self.grant()  # one-shot: the second attempt is a new request

    def test_rejection_refuses(self):
        self.fake.reject(self.fake.key_for("sales.record.write", ARGS), by="human:arnaud")
        with self.assertRaises(CompanyOSApprovalRejected) as caught:
            self.grant()
        self.assertEqual(caught.exception.decided_by, "human:arnaud")

    def test_every_other_answer_fails_closed(self):
        cases = {
            "server error": (500, {"status": "error"}),
            "unauthorised": (401, {"status": "unauthorized"}),
            "not found": (404, {}),
            "200 but pending status": (200, {"status": "approval_required", "approval_request_id": "x", "decided_by": "h"}),
            "200 without decider": (200, {"status": "allowed", "approval_request_id": "x"}),
            "200 without request id": (200, {"status": "allowed", "decided_by": "h"}),
            "200 for another key": (200, {"status": "allowed", "approval_request_id": "x", "decided_by": "h", "approval_key": "approval:v1:" + "0" * 64}),
            "201": (201, {"status": "allowed", "approval_request_id": "x", "decided_by": "h"}),
            "garbage": (200, None),
        }
        for label, response in cases.items():
            self.fake.override = response if response[1] is not None else (200, "not an object")
            with self.assertRaises(CompanyOSApprovalError, msg=label) as caught:
                self.grant()
            self.assertNotIsInstance(caught.exception, (CompanyOSApprovalPending, CompanyOSApprovalRejected), label)
            self.assertIsInstance(caught.exception, CompanyOSUnavailable, label)

    def test_timeout_and_unreachable_fail_closed(self):
        class Slow(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                time.sleep(1.5)

        slow = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        thread = threading.Thread(target=slow.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (slow.shutdown(), slow.server_close()))
        config = CompanyOSConfig("http://127.0.0.1:{}".format(slow.server_address[1]), "co", "token")
        started = time.monotonic()
        with self.assertRaises(CompanyOSUnavailable):
            require_company_os_grant("a.b", {}, "x", "s", mailops_company="m", config=config, timeout=0.3)
        self.assertLess(time.monotonic() - started, 1.4)
        dead = CompanyOSConfig("http://127.0.0.1:9", "co", "token")
        with self.assertRaises(CompanyOSUnavailable):
            require_company_os_grant("a.b", {}, "x", "s", mailops_company="m", config=dead, timeout=2)

    def test_redirects_are_not_followed_so_the_token_stays_put(self):
        landing = FakeCompanyOS()
        landing.start()
        self.addCleanup(landing.stop)

        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                self.send_response(307)
                self.send_header("location", landing.url + "/elsewhere")
                self.send_header("content-length", "0")
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        config = CompanyOSConfig("http://127.0.0.1:{}".format(server.server_address[1]), "co", "secret-token")
        with self.assertRaises(CompanyOSUnavailable):
            require_company_os_grant("a.b", {}, "x", "s", mailops_company="m", config=config)
        self.assertEqual(landing.posts, [])

    def test_errors_never_contain_the_token(self):
        self.fake.override = (500, {"status": "error"})
        with self.assertRaises(CompanyOSUnavailable) as caught:
            self.grant()
        self.assertNotIn(self.fake.token, str(caught.exception))

    def test_summary_and_tool_name_respect_the_contract_limits(self):
        with self.assertRaises(CompanyOSApprovalPending):
            require_company_os_grant("x" * 400, ARGS, "approval-abc", "s" * 5000, mailops_company="m", config=self.fake.config)
        body = self.fake.posts[0]["body"]
        self.assertLessEqual(len(body["tool_name"]), 128)
        self.assertLessEqual(len(body["summary"]), 2000)


class ConfigTests(unittest.TestCase):
    def test_unconfigured_fails_closed_and_names_the_fix(self):
        with self.assertRaises(CompanyOSNotConfigured) as caught:
            load_config(MemorySecrets(), {})
        message = str(caught.exception)
        for needle in ("disabled", "COMPANY_OS_URL", "COMPANY_OS_COMPANY_ID", TOKEN_ALIAS, "COMPANY_OS_PRINCIPAL_TOKEN", "company-os-connect"):
            self.assertIn(needle, message)

    def test_partial_configuration_is_still_unconfigured(self):
        with self.assertRaises(CompanyOSNotConfigured):
            load_config(MemorySecrets(), {"COMPANY_OS_URL": "https://os.example.test", "COMPANY_OS_COMPANY_ID": "co"})

    def test_environment_is_a_fallback_and_the_secret_store_wins(self):
        env = {"COMPANY_OS_URL": "https://env.example.test", "COMPANY_OS_COMPANY_ID": "env-co", "COMPANY_OS_PRINCIPAL_TOKEN": "env-token"}
        config = load_config(MemorySecrets(), env)
        self.assertEqual((config.url, config.company_id, config.token), ("https://env.example.test", "env-co", "env-token"))
        stored = MemorySecrets(**{URL_ALIAS: "https://stored.example.test", COMPANY_ID_ALIAS: "stored-co", TOKEN_ALIAS: "stored-token"})
        config = load_config(stored, env)
        self.assertEqual((config.url, config.company_id, config.token), ("https://stored.example.test", "stored-co", "stored-token"))
        self.assertEqual(
            config.endpoint(), "https://stored.example.test/api/company/companies/stored-co/external-effect-approvals",
        )

    def test_plain_http_is_only_allowed_on_loopback(self):
        env = {"COMPANY_OS_COMPANY_ID": "co", "COMPANY_OS_PRINCIPAL_TOKEN": "t"}
        load_config(MemorySecrets(), dict(env, COMPANY_OS_URL="http://127.0.0.1:8080"))
        with self.assertRaises(CompanyOSNotConfigured):
            load_config(MemorySecrets(), dict(env, COMPANY_OS_URL="http://os.example.test"))
        with self.assertRaises(CompanyOSNotConfigured):
            load_config(MemorySecrets(), dict(env, COMPANY_OS_URL="ftp://os.example.test"))

    def test_unconfigured_executor_runs_nothing(self):
        # No fake installed and an empty store: the real load_config path must refuse.
        with patch("velora_mailops.company_os_approvals.SecretStore", return_value=MemorySecrets()), \
                patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(CompanyOSNotConfigured):
                require_company_os_grant("a.b", {}, "x", "s", mailops_company="m")


class ConnectCommandTests(unittest.TestCase):
    def test_token_comes_from_stdin_never_argv_and_is_stored_with_the_location(self):
        secrets = MemorySecrets()
        argv = ["company-os-connect", "--url", "https://os.example.test/", "--company-id", "co-uuid"]
        with patch("velora_mailops.company_os_approvals.SecretStore", return_value=secrets), \
                patch.object(sys, "stdin", StringIO("super-secret-token\n")), \
                patch("sys.stdout", new_callable=StringIO) as out:
            code = cli.main(argv)
        self.assertEqual(code, 0)
        self.assertEqual(secrets.values, {
            URL_ALIAS: "https://os.example.test", COMPANY_ID_ALIAS: "co-uuid", TOKEN_ALIAS: "super-secret-token",
        })
        self.assertNotIn("super-secret-token", out.getvalue())
        self.assertFalse(any("super-secret-token" in item for item in argv))

    def test_empty_token_and_unsafe_url_are_refused(self):
        secrets = MemorySecrets()
        with patch("velora_mailops.company_os_approvals.SecretStore", return_value=secrets), \
                patch.object(sys, "stdin", StringIO("\n")), patch("sys.stderr", new_callable=StringIO):
            self.assertEqual(cli.main(["company-os-connect", "--url", "https://os.example.test", "--company-id", "c"]), 2)
        with self.assertRaises(CompanyOSNotConfigured):
            store_config("http://os.example.test", "c", "t", MemorySecrets())
        self.assertEqual(secrets.values, {})


class SecretStoreArgvTests(unittest.TestCase):
    def test_macos_secret_never_appears_in_argv(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append((list(command), kwargs))

            class Result:
                returncode = 0
                stdout = "tok/en+1\n"
                stderr = ""

            return Result()

        store = SecretStore(Path(tempfile.mkdtemp()))
        with patch("velora_mailops.secret_store.sys.platform", "darwin"), \
                patch("velora_mailops.secret_store.shutil.which", return_value="/usr/bin/security"), \
                patch("velora_mailops.secret_store.subprocess.run", side_effect=fake_run):
            store.set("company_os_principal_token", "tok/en+1")
        for command, _ in calls:
            self.assertNotIn("tok/en+1", " ".join(command))
            if command[1:2] == ["-i"]:
                self.assertNotIn("-w", command, "no -w value on the command line")
        write = next(item for item in calls if item[0][:2] == ["security", "-i"])
        self.assertEqual(write[0], ["security", "-i"])
        self.assertIn("tok/en+1".encode("utf-8").hex(), write[1]["input"])
        self.assertNotIn("tok/en+1", write[1]["input"], "the value travels hex-encoded on stdin")

    def test_macos_write_that_did_not_stick_is_an_error(self):
        class Result:
            returncode = 44
            stdout = ""
            stderr = "not found"

        store = SecretStore(Path(tempfile.mkdtemp()))
        with patch("velora_mailops.secret_store.sys.platform", "darwin"), \
                patch("velora_mailops.secret_store.shutil.which", return_value="/usr/bin/security"), \
                patch("velora_mailops.secret_store.subprocess.run", return_value=Result()):
            with self.assertRaises(RuntimeError):
                store.set("company_os_principal_token", "tok")


if __name__ == "__main__":
    unittest.main()
