"""Acceptance proof using real MailOps processing and a fixture Company OS transport.

This proves adapter behavior, not the deployed Rust server or human approvals.
"""

import io
import os
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlparse

from velora_mailops.beads import MemoryTaskStore
from velora_mailops.cli import command_mail_sync, parser
from velora_mailops.company_os_gateway import CompanyOsGatewayClient
from velora_mailops.company_os_maintenance import CanonicalMaintenanceEngine, CompanyOsMaintenance
from velora_mailops.database import StateStore
from velora_mailops.engine import EngineOptions, MailOperationsEngine
from velora_mailops.mail_sync import MailSyncService
from velora_mailops.models import EmailAddress, EmailMessage, MessageSyncPage
from velora_mailops.rules import RuleEngine


COMPANY = "00000000-0000-4000-8000-000000000001"
BINDING = {"company_id": COMPANY, "property_ref": "property:enticy-fixture",
           "unit_ref": "unit:fixture-4B", "evidence_ref": "fixture:approved-unit-register",
           "owner": "maintenance-coordinator"}


def message(identity="fixture-message-1"):
    return EmailMessage(id=identity, conversation_id="fixture-leak-thread",
                        subject="Enticy fixture — leak in unit 4B",
                        sender=EmailAddress("resident@example.invalid"),
                        received_at=datetime(2026, 10, 8, tzinfo=timezone.utc),
                        body_preview="Please arrange a plumber; leak under the sink in unit 4B.")


class FixtureProvider:
    def __init__(self):
        self.messages = [message()]

    def list_message_changes(self, cursor="", folder="inbox", limit=100):
        return MessageSyncPage(messages=self.messages, next_cursor="fixture-cursor",
                               folder=folder)

    def list_attachments(self, *args, **kwargs):
        return []


class FixtureCompanyOs:
    """External-service fixture; no local simulation is presented as server proof."""

    def __init__(self):
        self.records = {}
        self.tasks = {}
        self.messages = set()
        self.approvals = set()
        self.queued = {}
        self.fail_publish = False
        self.lose_publish_ack = False
        self.conflict_publish = False

    def urlopen(self, request, timeout=None):
        path = unquote(urlparse(request.full_url).path)
        body = json.loads(request.data) if request.data else {}
        if path.endswith("/gateway/inbound"):
            required = {"platform", "externalWorkspaceId", "externalThreadId",
                        "externalMessageId", "senderRef", "text", "connectorKey"}
            if not required.issubset(body):
                raise AssertionError("Inbound body violates Rust camelCase contract")
            thread = body["externalThreadId"]
            self.tasks.setdefault(thread, {"id": "fixture-task-1", "state": "open"})
            self.messages.add(body["externalMessageId"])
            result = {"task_id": self.tasks[thread]["id"]}
        elif path.endswith("/external-records"):
            result = {"records": list(self.records.values()), "next_after_id": None}
        elif "/external-records/case/" in path:
            if self.fail_publish:
                raise URLError("fixture canonical service unavailable")
            ref = path.rsplit("/", 1)[-1]
            old = self.records.get(ref)
            if self.conflict_publish or (old and body["source_version"] <= old["source_version"]):
                raise HTTPError(request.full_url, 409, "version conflict", {}, io.BytesIO(b'{"error":"conflict"}'))
            self.records[ref] = dict(body, external_ref=ref, deleted_at=None)
            if self.lose_publish_ack:
                self.lose_publish_ack = False
                raise URLError("fixture response lost after commit")
            result = {"record_id": "fixture-case-1", "source_version": body["source_version"]}
        elif path.endswith("/gateway/outbox"):
            required = {"externalWorkspaceId", "externalThreadId", "idempotencyKey", "taskId", "artifactRefs", "connectorKey"}
            if not required.issubset(body):
                raise AssertionError("Outbound body violates Rust camelCase contract")
            exact = json.dumps({key: value for key, value in body.items() if key != "idempotencyKey"}, sort_keys=True)
            if exact not in self.approvals:
                raise HTTPError(request.full_url, 428, "approval required", {}, io.BytesIO(json.dumps({
                    "status": "approval_required", "approval_key": exact,
                    "approval_request_id": "fixture-approval",
                }).encode()))
            reused = body["idempotencyKey"] in self.queued
            self.queued[body["idempotencyKey"]] = body
            result = {"outbox_id": "fixture-outbox", "reused": reused}
        elif "/tasks/" in path:
            result = next(task for task in self.tasks.values() if task["id"] == path.rsplit("/", 1)[-1])
        else:
            raise AssertionError("Unexpected endpoint: " + path)
        return io.BytesIO(json.dumps(result).encode())


class MaintenanceAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="enticy-proof-")
        self.addCleanup(self.temp.cleanup)
        self.backend = FixtureCompanyOs()
        transport = patch("urllib.request.urlopen", self.backend.urlopen)
        transport.start()
        self.addCleanup(transport.stop)
        self.gateway = CompanyOsGatewayClient("http://127.0.0.1:3847", "fixture-token")
        self.workflow = CompanyOsMaintenance(self.gateway, COMPANY, "fixture@example.invalid", "fixture-outlook")
        self.ref = self.workflow.case_ref(message().conversation_id)
        self.provider = FixtureProvider()
        self.rules_path = Path(self.temp.name) / "rules.json"
        self.rules_path.write_text(json.dumps({"rules": []}))

    def sync_service(self):
        state = StateStore(str(Path(self.temp.name) / "state.db"))
        tasks = MemoryTaskStore()
        engine = MailOperationsEngine(self.provider, tasks, state,
                                      RuleEngine(str(self.rules_path)), company_id=COMPANY)
        canonical = CanonicalMaintenanceEngine(engine, self.workflow, lambda _: BINDING)
        return state, tasks, MailSyncService(state, canonical, COMPANY, "outlook", "fixture@example.invalid")

    def test_complete_maintenance_workflow(self):
        _, local_tasks, service = self.sync_service()
        self.assertEqual(service.sync(folders=("inbox",))["status"], "succeeded")
        self.assertEqual(local_tasks.tasks, {}, "Canonical intake must not create a second task list")
        case = self.workflow.case(self.ref)["payload"]
        self.assertEqual(case["binding"]["unit_ref"], BINDING["unit_ref"])
        reply = self.workflow.propose_reply(self.ref, "Bonjour, votre demande a été reçue.")
        self.assertFalse(reply["queued"])
        self.backend.approvals.add(reply["approval_key"])  # fixture human decision
        self.assertTrue(self.workflow.propose_reply(self.ref, "Bonjour, votre demande a été reçue.")["queued"])
        followup = self.workflow.propose_reply(self.ref, "Please provide a repair quote.", thread_id="fixture-contractor-thread")
        self.assertFalse(followup["queued"], "Contractor follow-up requires its own approval")
        self.backend.approvals.add(followup["approval_key"])
        self.assertTrue(self.workflow.propose_reply(self.ref, "Please provide a repair quote.", thread_id="fixture-contractor-thread")["queued"])
        self.workflow.record_followup(self.ref, "fixture:delivered-contractor-message", "2026-10-09T12:00:00Z")
        with self.assertRaisesRegex(ValueError, "verified and closed"):
            self.workflow.record_completion(self.ref, "fixture:repair-photo-and-confirmation")
        self.backend.tasks[message().conversation_id]["state"] = "done"  # fixture canonical verification
        completed = self.workflow.record_completion(self.ref, "fixture:repair-photo-and-confirmation")
        self.assertEqual(completed["payload"]["status"], "completed")
        self.assertEqual(completed["payload"]["completion_evidence_ref"], "fixture:repair-photo-and-confirmation")

    def test_gateway_client_serializes_the_server_contract(self):
        result = self.gateway.queue_outbound(
            COMPANY, platform="email", external_workspace_id="fixture@example.invalid",
            external_thread_id="fixture-thread", idempotency_key="fixture-request",
            task_id="fixture-task", text="Review this reply", connector_key="fixture-outlook",
            artifact_refs=["fixture:source"],
        )
        self.assertTrue(result["approval_required"])
        self.assertFalse(result["queued"])

    def test_gateway_endpoint_cannot_redirect_service_credentials(self):
        for endpoint in ("http://localhost:3847@evil.example", "http://example.com:3847",
                         "http://127.0.0.1:3847/path", "http://localhost:3847?next=evil"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                CompanyOsGatewayClient(endpoint, "fixture-token")

    def test_duplicates_and_restart_preserve_one_task_and_case(self):
        self.provider.messages = [message(), message(), message("fixture-message-2")]
        state, _, service = self.sync_service()
        self.assertEqual(service.sync(folders=("inbox",))["status"], "succeeded")
        # A new store/engine/service reads persisted cursor and canonical state.
        self.provider.messages = []
        restarted_state, _, restarted = self.sync_service()
        self.assertEqual(restarted_state.get_sync_cursor(restarted.cursor_key("inbox")), "fixture-cursor")
        self.assertEqual(restarted.sync(folders=("inbox",))["status"], "succeeded")
        self.assertEqual(len(self.backend.tasks), 1)
        self.assertEqual(len(self.backend.records), 1)
        self.assertEqual(len(self.workflow.case(self.ref)["payload"]["source_messages"]), 2)

    def test_failed_sync_retains_cursor_and_retries_without_duplicate_task(self):
        state, _, service = self.sync_service()
        self.backend.fail_publish = True
        self.assertEqual(service.sync(folders=("inbox",))["status"], "failed")
        self.assertEqual(state.get_sync_cursor(service.cursor_key("inbox")), "")
        self.assertEqual(len(self.backend.tasks), 1, "Task may commit before case export fails")
        self.backend.fail_publish = False
        self.assertEqual(service.sync(folders=("inbox",))["status"], "succeeded")
        self.assertEqual(len(self.backend.tasks), 1)
        self.assertEqual(len(self.backend.records), 1)

    def test_lost_publish_ack_recovers_committed_case(self):
        state, _, service = self.sync_service()
        self.backend.lose_publish_ack = True
        self.assertEqual(service.sync(folders=("inbox",))["status"], "failed")
        self.assertEqual(state.get_sync_cursor(service.cursor_key("inbox")), "")
        self.assertEqual(service.sync(folders=("inbox",))["status"], "succeeded")
        self.assertEqual(self.workflow.case(self.ref)["source_version"], 1)

    def test_changed_proposal_after_approval_requires_new_decision(self):
        self.workflow.intake(message(), BINDING)
        proposal = self.workflow.propose_reply(self.ref, "Please provide a quote.")
        self.backend.approvals.add(proposal["approval_key"])
        changed = self.workflow.propose_reply(self.ref, "Proceed with repairs for $500.")
        self.assertFalse(changed["queued"])
        self.assertEqual(len(self.backend.queued), 0)
        self.assertNotEqual(proposal["approval_key"], changed["approval_key"])

    def test_approved_outbound_retry_reuses_queue_identity(self):
        self.workflow.intake(message(), BINDING)
        proposal = self.workflow.propose_reply(self.ref, "Please provide a quote.")
        self.backend.approvals.add(proposal["approval_key"])
        first = self.workflow.propose_reply(self.ref, "Please provide a quote.")
        second = self.workflow.propose_reply(self.ref, "Please provide a quote.")
        self.assertTrue(first["queued"])
        self.assertTrue(second["reused"])
        self.assertEqual(len(self.backend.queued), 1)

    def test_missing_unit_and_cross_company_binding_refuse_before_task_creation(self):
        for changes in ({"unit_ref": ""}, {"company_id": "other-company"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.workflow.intake(message(), dict(BINDING, **changes))
        self.assertEqual(self.backend.tasks, {})

    def test_conflict_does_not_overwrite_case_or_checkpoint(self):
        state, _, service = self.sync_service()
        self.backend.conflict_publish = True
        self.assertEqual(service.sync(folders=("inbox",))["status"], "failed")
        self.assertEqual(state.get_sync_cursor(service.cursor_key("inbox")), "")
        self.assertEqual(self.backend.records, {})

    def test_replayed_intake_does_not_reopen_completed_case(self):
        self.workflow.intake(message(), BINDING)
        self.backend.tasks[message().conversation_id]["state"] = "done"
        self.workflow.record_completion(self.ref, "fixture:completion")
        self.workflow.intake(message(), BINDING)
        self.assertEqual(self.workflow.case(self.ref)["payload"]["status"], "completed")

    def test_new_request_on_completed_case_requires_review(self):
        self.workflow.intake(message(), BINDING)
        self.backend.tasks[message().conversation_id]["state"] = "done"
        self.workflow.record_completion(self.ref, "fixture:completion")
        with self.assertRaisesRegex(ValueError, "operator review"):
            self.workflow.intake(message("new-request"), BINDING)
        self.assertNotIn("new-request", self.backend.messages)

    def test_cli_uses_canonical_boundary(self):
        config = Path(self.temp.name) / "bindings.json"
        config.write_text(json.dumps({"company_id": COMPANY, "mailbox": "fixture@example.invalid",
                                     "connector_key": "fixture-outlook",
                                     "conversations": {message().conversation_id: BINDING}}))
        args = parser().parse_args(["--company", COMPANY, "mail-sync", "--mailbox", "fixture@example.invalid",
                                    "--maintenance-bindings", str(config), "--folders", "inbox"])
        state, local_tasks, service = self.sync_service()
        with patch("velora_mailops.cli.make_engine", return_value=service.engine.engine), \
                patch.dict(os.environ, {"COMPANY_OS_MAILOPS_TOKEN": "fixture-token"}), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(command_mail_sync(args), 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "succeeded")
        self.assertEqual(local_tasks.tasks, {})
        self.assertEqual(len(self.backend.tasks), 1)

    def test_cli_partial_canonical_sync_has_nonzero_exit(self):
        config = Path(self.temp.name) / "bindings.json"
        config.write_text(json.dumps({"company_id": COMPANY, "mailbox": "fixture@example.invalid",
                                     "connector_key": "fixture-outlook",
                                     "conversations": {message().conversation_id: BINDING}}))
        args = parser().parse_args(["--company", COMPANY, "mail-sync", "--mailbox", "fixture@example.invalid",
                                    "--maintenance-bindings", str(config)])
        _, _, service = self.sync_service()
        self.backend.fail_publish = True

        def pages(cursor="", folder="inbox", limit=100):
            return MessageSyncPage(messages=[message()] if folder == "inbox" else [],
                                   next_cursor="fixture-cursor", folder=folder)

        with patch("velora_mailops.cli.make_engine", return_value=service.engine.engine), \
                patch.object(self.provider, "list_message_changes", pages), \
                patch.dict(os.environ, {"COMPANY_OS_MAILOPS_TOKEN": "fixture-token"}), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(command_mail_sync(args), 1)
        self.assertEqual(json.loads(output.getvalue())["status"], "partial")

    def test_legacy_writes_and_empty_completion_evidence_are_refused(self):
        _, _, service = self.sync_service()
        result = service.sync(folders=("inbox",), options=EngineOptions(create_tasks=True))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.backend.tasks, {})
        with self.assertRaisesRegex(ValueError, "Completion evidence"):
            self.workflow.record_completion(self.ref, "")


if __name__ == "__main__":
    unittest.main()
