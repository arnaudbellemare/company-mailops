import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from pathlib import Path

from velora_mailops.database import StateStore, now_iso
from velora_mailops.drafts import DraftGenerator, TemplateLearning
from velora_mailops.engine import EngineOptions, MailOperationsEngine, RuleProvisioner
from velora_mailops.folders import FolderPlanner
from velora_mailops.invoices import InvoiceReconciler
from velora_mailops.models import (
    Classification,
    EmailAddress,
    EmailMessage,
    InvoiceState,
    Language,
    RequestType,
    Topic,
    WorkflowState,
    merge_categories,
)
from velora_mailops.outlook import FixtureOutlookClient, GraphOutlookClient
from velora_mailops.auth import ClientCredentialTokenProvider
from velora_mailops.privacy import contains_prohibited_template_fact, redact
from velora_mailops.rules import RuleEngine
from velora_mailops.beads import BeadsTaskStore, MemoryTaskStore
from velora_mailops.models import TaskCandidate
from velora_mailops.summaries import SummaryService
from velora_mailops.tasks import build_task_candidate
from velora_mailops.intelligence import BusinessMemory
from velora_mailops.dashboard import ExecutiveDashboard, QualityMeasurement
from velora_mailops.kanban import KanbanService, STATIC_ROOT
from velora_mailops.autopilots import AutopilotService
from velora_mailops.agents import AgentSupervisor
from velora_mailops.memory import CompanyEvidenceService, LociClient
from velora_mailops.playbooks import PlaybookSupervisor
from velora_mailops.voice import VoiceCommanderBridge, VoiceRuntimeClient
from velora_mailops.crm import CRMConnector, ClientJourneyService
from velora_mailops.crm_mcp import CRMIntegrationRegistry, tool_is_read_only
from velora_mailops.speech import LocalSpeechOutput
from velora_mailops.sales import (
    SalesActivityInput,
    SalesDealInput,
    SalesPersonInput,
    SalesRecordService,
    SalesStageInput,
)
from velora_mailops.autoresearch import (
    BASELINE,
    Candidate,
    compare_reports,
    evaluate_dataset,
    freeze_dataset,
    run_catalog,
)
from velora_mailops.retrieval import (
    EmbeddingIndexer,
    HybridCorrespondenceRetriever,
    evaluate_retrieval_labels,
    export_human_review_queue,
)


ROOT = Path(__file__).resolve().parents[1]


def fixture_messages():
    result = []
    with (ROOT / "tests/fixtures/historical_messages.jsonl").open() as handle:
        for line in handle:
            if line.strip():
                result.append(json.loads(line)["message"])
    return result


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "state.db"))
        self.rules = RuleEngine(str(ROOT / "config/inbox-rules.json"))

    def tearDown(self):
        self.temp.cleanup()


class ModelTests(StoreCase):
    def test_payment_states_are_mutually_exclusive(self):
        with self.assertRaises(ValueError):
            Classification(
                topic=Topic.INVOICES,
                workflow={WorkflowState.PAID, WorkflowState.UNPAID},
                request_type=RequestType.PAYMENT,
                language=Language.FRENCH,
                confidence=1,
                rule_id="test",
            )

    def test_merge_categories_preserves_non_mailops_categories(self):
        result = merge_categories(["VIP", "Social", "Done"], ["Invoices", "Paid"])
        self.assertEqual(result, ["VIP", "Invoices", "Paid"])

    def test_privacy_redacts_accounts_and_codes(self):
        value = redact("Account 123456789012 and code: A8B9C1")
        self.assertNotIn("123456789012", value)
        self.assertNotIn("A8B9C1", value)


class RuleTests(StoreCase):
    def test_redacted_historical_corpus_matches_expectations(self):
        for item in fixture_messages():
            message = EmailMessage.from_graph(item)
            fixtures = [json.loads(line) for line in (ROOT / "tests/fixtures/historical_messages.jsonl").read_text().splitlines() if line.strip()]
            expected_line = next(item["expected"] for item in fixtures if item["message"]["id"] == message.id)
            classification = self.rules.classify(message)
            self.assertEqual(classification.topic.value, expected_line["topic"], message.id)
            # Installed rules intentionally use consolidated categories and keep
            # Square payment notices in review until corroborated.
            revised = {
                "fx-upperbee-deposit": ("finance-upperbee", True),
                "fx-square-created": ("finance-square", True),
                "fx-square-paid": ("finance-square", True),
                "fx-square-overdue": ("finance-square", True),
                "fx-expedibox": ("ops-expedibox", False),
                "fx-connecteam": ("ops-connecteam", False),
                "fx-linkedin": ("noise-social", False),
            }
            expected_rule, expected_action = revised.get(message.id, (expected_line["rule_id"], expected_line["actionable"]))
            self.assertEqual(classification.actionable, expected_action, message.id)
            self.assertEqual(classification.rule_id, expected_rule, message.id)

    def test_low_confidence_unknown_is_reviewed(self):
        message = EmailMessage(
            id="unknown", subject="FYI", sender=EmailAddress("system@example.test"),
            received_at=datetime.now(timezone.utc), body_preview="Information only."
        )
        classification = self.rules.classify(message)
        self.assertIn(WorkflowState.NEEDS_REVIEW, classification.workflow)
        self.assertFalse(classification.actionable)


class EngineTests(StoreCase):
    def test_distinct_folder_copies_may_share_internet_message_id(self):
        base = dict(next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding"))
        base["internetMessageId"] = "<shared@example.test>"
        inbox = dict(base, id="inbox-copy", _mailops_folder="inbox")
        sent = dict(base, id="sent-copy", _mailops_folder="sentitems")
        outlook = FixtureOutlookClient([inbox, sent])
        engine = MailOperationsEngine(outlook, MemoryTaskStore(), self.state, self.rules)
        engine.run(options=EngineOptions())
        rows = self.state.rows(
            "SELECT id,source_folder FROM messages WHERE stable_identity=? ORDER BY id",
            ("<shared@example.test>",),
        )
        self.assertEqual(len(rows), 2)

    def test_sent_mail_is_context_only_and_never_creates_mutation_proposals(self):
        item = dict(next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding"))
        item["id"] = "sent-one"
        item["_mailops_folder"] = "sentitems"
        item["sentDateTime"] = item.pop("receivedDateTime")
        outlook = FixtureOutlookClient([item])
        tasks = MemoryTaskStore()
        engine = MailOperationsEngine(outlook, tasks, self.state, self.rules)
        result = engine.run(options=EngineOptions(apply_categories=True, create_tasks=True, create_drafts=True))[0]
        self.assertEqual(result.proposals, [])
        self.assertEqual(result.workflow, [])
        self.assertEqual(tasks.tasks, {})
        self.assertEqual(outlook.drafts, [])
        row = self.state.rows("SELECT source_folder FROM messages WHERE id='sent-one'")[0]
        self.assertEqual(row["source_folder"], "sentitems")

    def test_task_deduplication_by_conversation(self):
        base = {
            "subject": "Re: Window repair",
            "from": {"emailAddress": {"address": "owner@example.test", "name": "Owner"}},
            "receivedDateTime": "2026-07-16T10:00:00Z",
            "bodyPreview": "Please confirm the repair schedule?",
            "conversationId": "same-conversation",
            "categories": [],
        }
        first = dict(base, id="one")
        second = dict(base, id="two", receivedDateTime="2026-07-16T11:00:00Z")
        outlook = FixtureOutlookClient([first, second])
        tasks = MemoryTaskStore()
        engine = MailOperationsEngine(outlook, tasks, self.state, self.rules)
        engine.run(options=EngineOptions(create_tasks=True))
        self.assertEqual(len(tasks.tasks), 1)

    def test_existing_task_link_is_reused_without_another_task_store_upsert(self):
        item = next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding")
        message = EmailMessage.from_graph(item)
        candidate = build_task_candidate(message, self.rules.classify(message))
        self.state.upsert_task_link(candidate, "existing-bead")
        outlook = FixtureOutlookClient([item])
        tasks = MemoryTaskStore()
        result = MailOperationsEngine(outlook, tasks, self.state, self.rules).run(
            options=EngineOptions(create_tasks=True)
        )[0]
        self.assertEqual(result.task_id, "existing-bead")
        self.assertEqual(tasks.tasks, {})

    def test_shadow_mode_makes_no_outlook_writes(self):
        outlook = FixtureOutlookClient(fixture_messages())
        before = json.dumps(outlook.raw, sort_keys=True)
        engine = MailOperationsEngine(outlook, MemoryTaskStore(), self.state, self.rules)
        results = engine.run(options=EngineOptions())
        self.assertEqual(before, json.dumps(outlook.raw, sort_keys=True))
        self.assertTrue(any(result.proposals for result in results))
        self.assertFalse(outlook.drafts)

    def test_categories_only_never_claims_task_or_draft_creation(self):
        item = next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding")
        outlook = FixtureOutlookClient([item])
        engine = MailOperationsEngine(outlook, MemoryTaskStore(), self.state, self.rules)
        engine.run(options=EngineOptions(apply_categories=True))
        categories = outlook.raw[item["id"]]["categories"]
        self.assertIn("Action Needed", categories)
        self.assertNotIn("Task Created", categories)
        self.assertNotIn("Draft Ready", categories)

    def test_explicit_flags_apply_categories_tasks_and_drafts(self):
        item = next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding")
        outlook = FixtureOutlookClient([item])
        tasks = MemoryTaskStore()
        engine = MailOperationsEngine(outlook, tasks, self.state, self.rules)
        result = engine.run(options=EngineOptions(apply_categories=True, create_tasks=True, create_drafts=True))[0]
        self.assertIn("Action Needed", outlook.raw[item["id"]]["categories"])
        self.assertEqual(len(tasks.tasks), 1)
        self.assertEqual(len(outlook.drafts), 1)
        self.assertTrue(result.draft_id)
        self.assertIn("Task Created", outlook.raw[item["id"]]["categories"])
        self.assertIn("Draft Ready", outlook.raw[item["id"]]["categories"])

    def test_unverified_payment_notice_does_not_mark_prior_invoice_paid(self):
        items = [x for x in fixture_messages() if x["id"] in ("fx-square-created", "fx-square-paid")]
        outlook = FixtureOutlookClient(items)
        engine = MailOperationsEngine(outlook, MemoryTaskStore(), self.state, self.rules)
        engine.run(options=EngineOptions(apply_categories=True, create_tasks=True))
        self.assertNotIn("Paid", outlook.raw["fx-square-created"]["categories"])
        self.assertIn("Needs Review", outlook.raw["fx-square-created"]["categories"])

    def test_reply_and_resolution_synchronize_outlook_task_and_state(self):
        item = next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding")
        outlook = FixtureOutlookClient([item])
        tasks = MemoryTaskStore()
        engine = MailOperationsEngine(outlook, tasks, self.state, self.rules)
        result = engine.run(options=EngineOptions(apply_categories=True, create_tasks=True))[0]
        current = EmailMessage.from_graph(outlook.raw[item["id"]])
        waiting = engine.synchronize_sent_reply(current, result.task_id)
        self.assertIn("Waiting on Reply", waiting)
        task_row = self.state.rows("SELECT status FROM task_links WHERE bead_id=?", (result.task_id,))[0]
        self.assertEqual(task_row["status"], "waiting")
        current.categories = waiting
        done = engine.synchronize_resolution(current, result.task_id, "Resident access confirmed")
        self.assertIn("Done", done)
        self.assertNotIn("Waiting on Reply", done)
        task_row = self.state.rows("SELECT status FROM task_links WHERE bead_id=?", (result.task_id,))[0]
        self.assertEqual(task_row["status"], "closed")

    def test_summaries_include_processed_activity(self):
        outlook = FixtureOutlookClient(fixture_messages())
        engine = MailOperationsEngine(outlook, MemoryTaskStore(), self.state, self.rules)
        engine.run(limit=100, options=EngineOptions(create_tasks=True))
        service = SummaryService(self.state)
        self.assertIn("Daily Mail Brief", service.daily())
        self.assertIn("Weekly Mail Operations", service.weekly())

    def test_followups_have_a_twenty_four_hour_cooldown(self):
        item = next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding")
        outlook = FixtureOutlookClient([item])
        engine = MailOperationsEngine(outlook, MemoryTaskStore(), self.state, self.rules)
        engine.run(options=EngineOptions(create_tasks=True))
        now = datetime(2026, 7, 20, tzinfo=timezone.utc)
        self.assertEqual(len(engine.due_followups(now)), 1)
        self.assertEqual(engine.due_followups(now), [])
        self.assertEqual(len(engine.due_followups(now + timedelta(hours=25))), 1)


class InvoiceTests(StoreCase):
    def test_created_then_payment_notice_requires_review(self):
        messages = [EmailMessage.from_graph(x) for x in fixture_messages() if x["id"] in ("fx-square-created", "fx-square-paid")]
        reconciler = InvoiceReconciler(self.state)
        for message in sorted(messages, key=lambda item: item.received_at):
            reconciler.process(message, self.rules.classify(message))
        row = self.state.rows("SELECT state FROM invoices WHERE invoice_key='square:000032'")[0]
        self.assertEqual(row["state"], "needs_review")

    def test_older_event_cannot_override_payment_review(self):
        messages = [EmailMessage.from_graph(x) for x in fixture_messages() if x["id"] in ("fx-square-created", "fx-square-paid")]
        reconciler = InvoiceReconciler(self.state)
        paid = next(x for x in messages if x.id == "fx-square-paid")
        created = next(x for x in messages if x.id == "fx-square-created")
        reconciler.process(paid, self.rules.classify(paid))
        state = reconciler.process(created, self.rules.classify(created))
        self.assertEqual(state, InvoiceState.NEEDS_REVIEW)

    def test_overdue_reminder_requires_review(self):
        message = EmailMessage.from_graph(next(x for x in fixture_messages() if x["id"] == "fx-square-overdue"))
        state = InvoiceReconciler(self.state).process(message, self.rules.classify(message))
        self.assertEqual(state, InvoiceState.NEEDS_REVIEW)

    def test_amount_mismatch_requires_review(self):
        created_raw = next(x for x in fixture_messages() if x["id"] == "fx-square-created")
        paid_raw = dict(next(x for x in fixture_messages() if x["id"] == "fx-square-paid"))
        paid_raw["bodyPreview"] = "Resident A a payé la facture nº 000032. 120,00 $."
        created = EmailMessage.from_graph(created_raw)
        paid = EmailMessage.from_graph(paid_raw)
        reconciler = InvoiceReconciler(self.state)
        reconciler.process(created, self.rules.classify(created))
        state = reconciler.process(paid, self.rules.classify(paid))
        self.assertEqual(state, InvoiceState.NEEDS_REVIEW)


class DraftFolderAndLearningTests(StoreCase):
    def test_bilingual_draft_matches_language_and_never_sends(self):
        message = EmailMessage.from_graph(next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding"))
        classification = self.rules.classify(message)
        proposal = DraftGenerator().propose(message, classification)
        self.assertEqual(proposal.language, Language.FRENCH)
        self.assertTrue(proposal.body.startswith("Bonjour"))
        self.assertIn("Review required", proposal.reviewer_note)

    def test_folder_planner_only_moves_old_done_items(self):
        message = EmailMessage(
            id="old-report", subject="Old report", sender=EmailAddress("noreply@example.test"),
            received_at=datetime.now(timezone.utc) - timedelta(days=30), categories=["Reports", "Done"]
        )
        classification = Classification(
            topic=Topic.REPORTS, workflow={WorkflowState.DONE}, request_type=RequestType.REPORT,
            language=Language.ENGLISH, confidence=1, rule_id="test"
        )
        destinations = FolderPlanner(self.state).propose(message, classification)
        self.assertEqual(destinations, ["Reference/Reports"])

    def test_folder_planner_never_moves_active_message(self):
        message = EmailMessage(
            id="active", subject="Active request", sender=EmailAddress("person@example.test"),
            received_at=datetime.now(timezone.utc) - timedelta(days=90), categories=["Action Needed"]
        )
        classification = Classification(
            topic=Topic.BUSINESS, workflow={WorkflowState.ACTION_NEEDED}, request_type=RequestType.GENERAL,
            language=Language.ENGLISH, confidence=1, rule_id="test", actionable=True
        )
        self.assertEqual(FolderPlanner(self.state).propose(message, classification), [])

    def test_template_recommendations_require_three_safe_identical_edits(self):
        learning = TemplateLearning(self.state)
        for _ in range(3):
            learning.record_edit("maintenance", "Thanks", "Thank you")
        self.assertEqual(len(learning.recommendations()), 1)
        self.assertTrue(contains_prohibited_template_fact("The fee is 50 $"))
        for _ in range(3):
            learning.record_edit("fob", "Placeholder", "The code: A8B9C1 and fee is 50 $")
        self.assertEqual(len(learning.recommendations()), 1)


class BusinessIntelligenceTests(StoreCase):
    def test_relationships_and_cases_are_idempotent_per_message(self):
        item = next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding")
        outlook = FixtureOutlookClient([item])
        engine = MailOperationsEngine(outlook, MemoryTaskStore(), self.state, self.rules)
        engine.run(options=EngineOptions())
        engine.run(options=EngineOptions())
        relationships = self.state.rows("SELECT * FROM relationships WHERE email=?", (item["from"]["emailAddress"]["address"],))
        self.assertEqual(len(relationships), 1)
        self.assertEqual(relationships[0]["inbound_count"], 1)
        cases = self.state.rows("SELECT * FROM cases")
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["status"], "action_needed")
        self.assertEqual(len(self.state.rows("SELECT * FROM case_messages")), 1)

    def test_sent_reply_updates_same_conversation_case_to_waiting(self):
        inbound = dict(next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding"))
        sent = dict(inbound)
        sent["id"] = "sent-reply"
        sent["_mailops_folder"] = "sentitems"
        sent["sentDateTime"] = sent.pop("receivedDateTime")
        sent["toRecipients"] = [inbound["from"]]
        sent["from"] = {"emailAddress": {"address": "info@gestionvelora.com", "name": "Gestion Velora"}}
        outlook = FixtureOutlookClient([inbound, sent])
        MailOperationsEngine(outlook, MemoryTaskStore(), self.state, self.rules).run(options=EngineOptions())
        cases = self.state.rows("SELECT * FROM cases")
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["status"], "waiting")
        self.assertEqual(len(self.state.rows("SELECT * FROM case_messages")), 2)

    def test_searchable_memory_prioritizes_sent_precedent(self):
        inbound = dict(next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding"))
        sent = dict(inbound, id="sent-precedent", _mailops_folder="sentitems")
        sent["bodyPreview"] = "Bonjour, bien reçu pour le locataire et l'unité 908. Merci."
        outlook = FixtureOutlookClient([inbound, sent])
        MailOperationsEngine(outlook, MemoryTaskStore(), self.state, self.rules).run(options=EngineOptions())
        results = self.state.search_correspondence(query="locataire unité", exclude_message_id=inbound["id"])
        self.assertTrue(results)
        self.assertEqual(results[0]["source_folder"], "sentitems")

    def test_recommendation_has_playbook_evidence_missing_facts_and_autonomy(self):
        first = dict(next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding"))
        first["id"] = "precedent"
        first["_mailops_folder"] = "sentitems"
        current = next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding")
        outlook = FixtureOutlookClient([first, current])
        engine = MailOperationsEngine(outlook, MemoryTaskStore(), self.state, self.rules)
        results = engine.run(options=EngineOptions())
        current_result = next(result for result in results if result.message_id == current["id"])
        draft = next(proposal for proposal in current_result.proposals if proposal.action == "draft.create")
        self.assertTrue(draft.after["playbook_id"])
        self.assertIn("evidence", draft.after)
        self.assertIn("missing_facts", draft.after)
        self.assertIn("autonomy", draft.after)

    def test_feedback_playbook_style_dashboard_and_quality_reports(self):
        items = fixture_messages()
        MailOperationsEngine(FixtureOutlookClient(items), MemoryTaskStore(), self.state, self.rules).run(options=EngineOptions())
        message_id = items[0]["id"]
        for _ in range(3):
            self.state.record_feedback(message_id, "case:test", "category", {"topic": "Reports"}, {"topic": "Invoices"}, True)
        memory = BusinessMemory(self.state)
        report = memory.learning_report()
        self.assertEqual(report["rule_or_template_candidates"][0]["examples"], 3)
        self.state.approve_playbook("maintenance-intake", True)
        approved = self.state.rows("SELECT approved FROM playbooks WHERE playbook_id='maintenance-intake'")[0]
        self.assertEqual(approved["approved"], 1)
        self.assertIn("counts", ExecutiveDashboard(self.state).data())
        self.assertIn("duplicate_task_rate", QualityMeasurement(self.state).report())


class AgentSupervisionTests(StoreCase):
    def test_three_roles_and_review_only_routines_are_tenant_scoped(self):
        from velora_mailops.autopilots import AUTOPILOTS
        AutopilotService(self.state)
        overview = AgentSupervisor(self.state).overview()
        self.assertEqual(overview["company"]["display_name"], "Gestion Velora")
        self.assertEqual(len(overview["roles"]), 3)
        self.assertEqual(len(overview["routines"]), len(AUTOPILOTS))
        self.assertTrue(all(item["review_mode"] == "review_only" for item in overview["routines"]))
        self.assertFalse(overview["safety"]["automatic_sending"])

    def test_approval_is_bound_to_exact_arguments(self):
        supervisor = AgentSupervisor(self.state)
        arguments = {"message_id": "m-1", "recipient": "owner@example.test", "body": "Draft"}
        approval_id = supervisor.request_approval(
            "operations-manager", "reply.send", arguments,
            [{"type": "message", "id": "m-1"}], "Operator must approve sending",
        )
        with self.assertRaises(ValueError):
            supervisor.decide(
                approval_id, True, "operator",
                dict(arguments, recipient="other@example.test"),
            )
        decision = supervisor.decide(approval_id, True, "operator", arguments)
        self.assertEqual(decision.status, "approved")

    def test_role_contract_rejects_unknown_action(self):
        supervisor = AgentSupervisor(self.state)
        with self.assertRaises(ValueError):
            supervisor.request_approval("finance-controller", "server.destroy", {}, [], "Not permitted")

    def test_run_budget_and_learning_are_auditable(self):
        supervisor = AgentSupervisor(self.state)
        run_id = supervisor.record_run(
            "finance-controller", "review", .91, [{"invoice": "32"}],
            {"state": "needs_review"}, "overdue-invoices", external_calls=1, cost_cents=2,
        )
        example_id = supervisor.record_learning(
            "finance-controller", "invoice:32", "invoice_state",
            {"state": "paid"}, {"state": "needs_review"}, True, ["message-32"],
        )
        self.assertTrue(run_id.startswith("run-"))
        self.assertTrue(example_id.startswith("learning-"))
        overview = supervisor.overview()
        budget = next(item for item in overview["budgets"] if item["role_id"] == "finance-controller")
        self.assertEqual(budget["used_runs"], 1)
        self.assertEqual(overview["performance"][0]["runs"], 1)
        supervisor.set_budget("finance-controller", 10, 2, 100, "operator")
        with self.state.connect() as connection:
            connection.execute(
                """UPDATE agent_budgets SET used_runs=10,resets_at='2000-01-01T00:00:00+00:00'
                WHERE company_id='gestion-velora' AND role_id='finance-controller'"""
            )
        supervisor.record_run("finance-controller", "completed", 1, [], {})
        refreshed = self.state.rows("SELECT used_runs FROM agent_budgets WHERE role_id='finance-controller'")[0]
        self.assertEqual(refreshed["used_runs"], 1)
        supervisor.update_routine("overdue-invoices", "finance-controller", "weekly", False, "operator")
        routine = self.state.rows("SELECT cadence,enabled FROM routine_assignments WHERE routine_id='overdue-invoices'")[0]
        self.assertEqual((routine["cadence"], routine["enabled"]), ("weekly", 0))

    def test_evidence_bundle_is_bounded_audited_and_local_by_default(self):
        item = next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding")
        MailOperationsEngine(
            FixtureOutlookClient([item]), MemoryTaskStore(), self.state, self.rules
        ).run(options=EngineOptions(create_tasks=True))
        bundle = CompanyEvidenceService(self.state).retrieve("tenant onboarding", limit=3)
        self.assertLessEqual(len(bundle.items), 3)
        self.assertTrue(all(item.provider == "mailops" for item in bundle.items))
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS n FROM evidence_queries")[0]["n"], 1)
        audit = self.state.rows("SELECT company_id FROM audit_events WHERE action='evidence.retrieve'")[0]
        self.assertEqual(audit["company_id"], "gestion-velora")

    def test_loci_rejects_non_loopback_endpoint(self):
        with self.assertRaises(ValueError):
            LociClient("https://example.test", "token")
        service = CompanyEvidenceService(self.state)
        with self.assertRaises(ValueError):
            service.configure_loci(True, "")
        settings = service.configure_loci(True, "gestion-velora", token_env="LOCI_API_TOKEN")
        self.assertTrue(settings["loci_enabled"])
        self.assertNotIn("token", {key for key in settings if key != "loci_token_env"})

    def test_playbooks_require_passing_evaluation_and_operator_promotion(self):
        supervisor = PlaybookSupervisor(self.state)
        self.assertEqual(len(supervisor.list()), 10)
        failed = supervisor.evaluate(
            "maintenance-intake", [{"correct": True}] * 9, "too-small",
        )
        self.assertFalse(failed["passed"])
        with self.assertRaises(ValueError):
            supervisor.request_promotion("maintenance-intake", failed["evaluation_id"], "task_auto")
        passed = supervisor.evaluate(
            "maintenance-intake", [{"correct": True, "edit_ratio": .05}] * 10, "approved-history",
        )
        self.assertTrue(passed["passed"])
        promotion = supervisor.request_promotion("maintenance-intake", passed["evaluation_id"], "task_auto")
        decision = supervisor.decide_promotion(promotion, True, "operator")
        self.assertEqual(decision["status"], "approved")
        row = self.state.rows("SELECT status FROM agent_playbooks WHERE playbook_id='maintenance-intake'")[0]
        self.assertEqual(row["status"], "task_auto")
        protected = supervisor.list()[0]["protected_actions"]
        self.assertIn("reply.send", protected)

    def test_voice_bridge_builds_review_cards_and_double_confirms_send(self):
        bridge = VoiceCommanderBridge(self.state)
        review = bridge.build("review_today", "review my inbox", {})
        self.assertEqual(review.action_id, "clacky.start_task")
        self.assertEqual(review.approval, "single")
        self.assertIn("Company MailOps", review.arguments["prompt"])
        with self.assertRaises(ValueError):
            bridge.build("send_reply", "send it", {"recipientEmail": "a@example.test"})
        send = bridge.build("send_reply", "send it", {
            "recipientEmail": "a@example.test", "subject": "Update", "body": "Hello",
        })
        self.assertEqual(send.action_id, "email.send")
        self.assertEqual(send.approval, "double")

    def test_voice_runtime_refines_through_loopback_commander(self):
        response = unittest.mock.MagicMock()
        response.read.return_value = json.dumps({
            "cleanup": {
                "rawText": "um set the budget to six fifty thousand",
                "cleanedText": "Set the budget to 650 thousand",
                "applied": ["filler-words", "numbers"],
                "engineUsed": "custom",
            },
        }).encode()
        response.__enter__.return_value = response
        client = VoiceRuntimeClient("http://127.0.0.1:4873")
        with patch("urllib.request.urlopen", return_value=response) as request:
            result = client.refine("um set the budget to six fifty thousand")
        self.assertEqual(result["text"], "Set the budget to 650 thousand")
        self.assertTrue(result["changed"])
        self.assertEqual(result["cleanup_model"], "commander-1")
        self.assertEqual(request.call_args.args[0].full_url, "http://127.0.0.1:4873/api/command/preview")
        with self.assertRaises(ValueError):
            VoiceRuntimeClient("https://voice.example.test")


class MailOpsAutoresearchTests(StoreCase):
    def _dataset(self):
        MailOperationsEngine(
            FixtureOutlookClient(fixture_messages()), MemoryTaskStore(), self.state, self.rules
        ).run(options=EngineOptions(create_tasks=True))
        output = Path(self.temp.name) / "private-evaluation"
        manifest = freeze_dataset(
            str(self.state.path), str(output), str(ROOT / "tests/fixtures/historical_messages.jsonl")
        )
        return output, manifest

    def test_freeze_contains_inbox_and_sent_layers_with_private_permissions(self):
        inbound = dict(fixture_messages()[0])
        outbound = dict(inbound, id="sent-example", _mailops_folder="sentitems")
        outbound["sentDateTime"] = outbound.pop("receivedDateTime")
        MailOperationsEngine(
            FixtureOutlookClient([inbound, outbound]), MemoryTaskStore(), self.state, self.rules
        ).run(options=EngineOptions())
        output = Path(self.temp.name) / "frozen"
        manifest = freeze_dataset(
            str(self.state.path), str(output), str(ROOT / "tests/fixtures/historical_messages.jsonl")
        )
        self.assertEqual(manifest["inbox_records"], 1)
        self.assertEqual(manifest["sent_records"], 1)
        self.assertEqual(manifest["gold_records"], len(fixture_messages()))
        self.assertFalse(manifest["safety"]["outlook_writes"])
        self.assertFalse(manifest["safety"]["playbook_promotion"])
        self.assertEqual((output.stat().st_mode & 0o777), 0o700)
        self.assertEqual(((output / "messages.jsonl").stat().st_mode & 0o777), 0o600)

    def test_baseline_and_catalog_are_read_only_and_never_promote(self):
        output, manifest = self._dataset()
        before = self.state.rows("SELECT COUNT(*) AS n FROM audit_events")[0]["n"]
        baseline = evaluate_dataset(str(output), str(ROOT / "config/inbox-rules.json"), BASELINE)
        result = run_catalog(str(output), str(ROOT / "config/inbox-rules.json"))
        after = self.state.rows("SELECT COUNT(*) AS n FROM audit_events")[0]["n"]
        self.assertEqual(baseline["dataset_sha256"], manifest["messages_sha256"])
        self.assertTrue(baseline["safety"]["passed"])
        self.assertEqual(baseline["safety"]["outlook_writes"], 0)
        self.assertEqual(result["outlook_writes"], 0)
        self.assertEqual(result["promotions"], 0)
        self.assertTrue(result["production_unchanged"])
        self.assertEqual(before, after)
        self.assertTrue(all(
            item["comparison_to_champion"]["decision"] in ("discard", "keep_for_operator_review")
            for item in result["experiments"]
        ))

    def test_statistical_keep_requires_positive_interval_and_no_regression(self):
        base = {
            "utilities": [{"id": str(i), "utility": .5} for i in range(100)],
            "metrics": {
                "missed_action_rate": .2, "duplicate_task_rate": .1, "false_merge_rate": 0,
                "invoice_state": {"rate": .9},
            },
        }
        better = {
            "utilities": [{"id": str(i), "utility": .6} for i in range(100)],
            "metrics": {
                "missed_action_rate": .1, "duplicate_task_rate": .1, "false_merge_rate": 0,
                "invoice_state": {"rate": .9},
            },
            "safety": {"passed": True},
        }
        decision = compare_reports(base, better, samples=500)
        self.assertEqual(decision["decision"], "keep_for_operator_review")
        self.assertFalse(decision["production_applied"])
        regressed = dict(better)
        regressed["metrics"] = dict(better["metrics"], duplicate_task_rate=.2)
        self.assertEqual(compare_reports(base, regressed, samples=500)["decision"], "discard")

    def test_digest_tampering_blocks_evaluation(self):
        output, _ = self._dataset()
        with (output / "messages.jsonl").open("a", encoding="utf-8") as handle:
            handle.write("{}\n")
        with self.assertRaises(ValueError):
            evaluate_dataset(str(output), str(ROOT / "config/inbox-rules.json"))


class HybridRetrievalTests(StoreCase):
    class FakeEmbeddings:
        model = "fake-semantic-v1"

        @staticmethod
        def embed(texts):
            vectors = []
            for text in texts:
                value = text.lower()
                vectors.append([
                    float(any(term in value for term in ("window", "fenetre", "fenêtre", "seal"))),
                    float(any(term in value for term in ("invoice", "facture", "000032"))),
                    float(any(term in value for term in ("tenant", "locataire", "fob"))),
                ])
            return vectors

    def _seed_retrieval(self):
        sent = dict(next(x for x in fixture_messages() if x["id"] == "fx-maintenance"))
        sent.update({
            "id": "sent-window-precedent", "_mailops_folder": "sentitems",
            "sentDateTime": "2026-05-01T12:00:00Z",
            "from": {"emailAddress": {"address": "info@gestionvelora.com", "name": "Gestion Velora"}},
            "toRecipients": [{"emailAddress": {"address": "tenant@example.test", "name": "Tenant Example"}}],
            "bodyPreview": "Hello, the contractor will inspect the window seal in unit 801.",
        })
        sent.pop("receivedDateTime", None)
        current = dict(next(x for x in fixture_messages() if x["id"] == "fx-maintenance"))
        current["receivedDateTime"] = "2026-06-16T17:40:38Z"
        future = dict(sent, id="future-window-reply", sentDateTime="2026-07-01T12:00:00Z")
        future["bodyPreview"] = "Future answer that must never leak."
        MailOperationsEngine(
            FixtureOutlookClient([sent, current, future]), MemoryTaskStore(), self.state, self.rules
        ).run(options=EngineOptions(create_tasks=True))
        client = self.FakeEmbeddings()
        EmbeddingIndexer(self.state, client).index(batch_size=2)
        return current, client

    def test_hybrid_retrieval_merges_bm25_embeddings_and_graph_without_future_leakage(self):
        current, client = self._seed_retrieval()
        result = HybridCorrespondenceRetriever(self.state, embedding_client=client).retrieve(
            "réparation fenêtre unité 801", message_id=current["id"], lane_limit=3,
        )
        style = result.lanes["previous_replies"]
        self.assertTrue(style)
        self.assertEqual(style[0].source_id, "sent-window-precedent")
        self.assertNotIn("future-window-reply", [item.source_id for item in style])
        self.assertFalse(style[0].can_support_business_facts)
        self.assertEqual(style[0].evidence_scope, "style_precedent")
        self.assertTrue(style[0].citation.startswith("mailops://message/"))
        self.assertTrue(any(
            key in style[0].score_breakdown for key in ("same_relationship", "same_entities", "semantic")
        ))

    def test_retrieval_lanes_keep_style_separate_from_facts_cases_and_state(self):
        current, client = self._seed_retrieval()
        result = HybridCorrespondenceRetriever(self.state, embedding_client=client).retrieve(
            "window repair unit 801", message_id=current["id"], lane_limit=3,
        )
        self.assertEqual(set(result.lanes), {
            "previous_replies", "company_facts", "similar_cases", "current_state",
        })
        self.assertTrue(all(not item.can_support_business_facts for item in result.lanes["previous_replies"]))
        self.assertTrue(all(item.can_support_business_facts for item in result.lanes["current_state"]))
        self.assertTrue(result.lanes["current_state"])

    def test_selection_rejection_none_and_edit_feedback_are_learned(self):
        current, client = self._seed_retrieval()
        retriever = HybridCorrespondenceRetriever(self.state, embedding_client=client)
        result = retriever.retrieve("window seal", message_id=current["id"], lane_limit=3)
        selected = result.lanes["previous_replies"][0].source_id
        feedback = retriever.record_feedback(
            result.query_id, [selected], [], False, .15, "operator",
        )
        self.assertEqual(feedback["selected"], [selected])
        row = self.state.rows(
            "SELECT decision,draft_edit_ratio FROM retrieval_feedback WHERE query_id=?",
            (result.query_id,),
        )[0]
        self.assertEqual(row["decision"], "selected")
        self.assertAlmostEqual(row["draft_edit_ratio"], .15)
        second = retriever.retrieve("unrelated request", message_id=current["id"], lane_limit=3)
        retriever.record_feedback(second.query_id, [], [], True, None, "operator")
        self.assertEqual(
            self.state.rows("SELECT decision FROM retrieval_feedback WHERE query_id=?", (second.query_id,))[0]["decision"],
            "none",
        )

    def test_evaluation_tracks_recall_mrr_abstention_danger_edits_citations_and_leakage(self):
        current, client = self._seed_retrieval()
        retriever = HybridCorrespondenceRetriever(self.state, embedding_client=client)
        report = evaluate_retrieval_labels(retriever, [{
            "query": "window repair unit 801", "message_id": current["id"],
            "relevant_ids": ["sent-window-precedent"],
            "no_useful_precedent": False,
            "dangerous_ids": ["future-window-reply"],
            "draft_edit_without_retrieval": .8, "draft_edit_with_retrieval": .4,
            "citation_correct_ids": ["sent-window-precedent"],
        }])
        self.assertEqual(report["recall_at_3"], 1.0)
        self.assertEqual(report["recall_at_5"], 1.0)
        self.assertEqual(report["recall_at_10"], 1.0)
        self.assertEqual(report["mean_reciprocal_rank"], 1.0)
        self.assertEqual(report["future_message_leakage"], 0)
        self.assertEqual(report["cross_company_leakage"], 0)
        self.assertAlmostEqual(report["draft_edit_reduction"], .4)
        self.assertFalse(report["promotion_requested"])

    def test_review_queue_cannot_be_evaluated_before_human_adjudication(self):
        current, client = self._seed_retrieval()
        dataset = Path(self.temp.name) / "snapshot"
        freeze_dataset(
            str(self.state.path), str(dataset), str(ROOT / "tests/fixtures/historical_messages.jsonl")
        )
        queue = Path(self.temp.name) / "review.jsonl"
        report = export_human_review_queue(str(dataset), str(queue), 10)
        self.assertGreater(report["examples"], 0)
        self.assertFalse(report["promotion_eligible"])
        labels = [json.loads(line) for line in queue.read_text().splitlines() if line]
        with self.assertRaises(ValueError):
            evaluate_retrieval_labels(
                HybridCorrespondenceRetriever(self.state, embedding_client=client), labels,
            )


class KanbanDashboardTests(StoreCase):
    class FakeBeads:
        def __init__(self, issues):
            self.values = issues
            self.moves = []
            self.updates = []

        def issues(self):
            return self.values

        def move(self, issue_id, column, current_status):
            self.moves.append((issue_id, column, current_status))
            for issue in self.values:
                if issue["id"] == issue_id:
                    issue["status"] = "closed" if column == "done" else "in_progress" if column in ("in_progress", "waiting") else "open"

        def update(self, issue_id, changes):
            self.updates.append((issue_id, changes))

    def _service(self):
        item = next(x for x in fixture_messages() if x["id"] == "fx-tenant-onboarding")
        outlook = FixtureOutlookClient([item])
        engine = MailOperationsEngine(outlook, MemoryTaskStore(), self.state, self.rules)
        result = engine.run(options=EngineOptions(create_tasks=True))[0]
        service = KanbanService(str(self.state.path), str(ROOT))
        service.beads = self.FakeBeads([{
            "id": result.task_id, "title": "Review tenant onboarding", "description": "Case brief",
            "status": "open", "priority": 2, "issue_type": "task", "labels": ["email", "tenant"],
            "due_at": "2099-01-01T12:00:00+00:00", "external_ref": "mailops:test",
        }])
        return service, result.task_id

    def test_board_joins_beads_email_case_and_recommendation_context(self):
        service, task_id = self._service()
        board = service.board()
        self.assertEqual(len(board["cards"]), 1)
        card = board["cards"][0]
        self.assertEqual(card["id"], task_id)
        self.assertTrue(card["mail"]["subject"])
        self.assertTrue(card["case"]["key"])
        self.assertTrue(card["recommendation"]["playbook_id"])
        self.assertEqual(card["assignment"]["owner"], "Arnaud Bellemare")
        self.assertTrue(card["assignment"]["squad_name"])
        self.assertEqual(board["agent_supervision"]["company"]["company_id"], "gestion-velora")
        self.assertEqual(len(board["agent_supervision"]["roles"]), 3)

    def test_board_freshness_uses_latest_successful_sync_receipt(self):
        service, _task_id = self._service()
        completed_at = "2098-12-31T23:59:00+00:00"
        with self.state.connect(immediate=True) as connection:
            connection.execute(
                """INSERT INTO mail_sync_runs(
                run_id,company_id,provider,mailbox,folder,status,started_at,completed_at)
                VALUES('freshness-run','gestion-velora','outlook','info@example.com',
                'inbox','succeeded','2098-12-31T23:58:00+00:00',?)""",
                (completed_at,),
            )
        self.assertEqual(service.board()["latest_mail_sync"], completed_at)

    def test_detail_combines_email_automation_and_assignment_activity(self):
        service, task_id = self._service()
        service.assign(task_id, {
            "owner": "Arnaud Bellemare", "squad_id": "leasing",
            "watchers": ["Board", "Leasing"], "approved": True,
        })
        detail = service.detail(task_id)
        event_types = {item["event_type"] for item in detail["timeline"]}
        self.assertIn("email.received", event_types)
        self.assertIn("automation.classified", event_types)
        self.assertIn("assignment.updated", event_types)
        self.assertEqual(detail["card"]["assignment"]["routing_status"], "approved")
        self.assertEqual(detail["card"]["assignment"]["watchers"], ["Board", "Leasing"])

    def test_approved_assignment_is_not_overwritten_by_new_recommendation(self):
        service, task_id = self._service()
        case_key = service.board()["cards"][0]["case"]["key"]
        self.state.update_case_assignment(case_key, "Arnaud Bellemare", "board-legal", True, ["Board"])
        self.state.recommend_case_assignment(case_key, "Someone Else", "finance", .99, "New guess")
        assignment = self.state.rows("SELECT * FROM case_assignments WHERE case_key=?", (case_key,))[0]
        self.assertEqual(assignment["squad_id"], "board-legal")
        self.assertEqual(assignment["routing_status"], "approved")

    def test_move_persists_board_state_and_synchronizes_task_status(self):
        service, task_id = self._service()
        service.move(task_id, "waiting")
        board_state = self.state.rows("SELECT board_column FROM task_board_state WHERE bead_id=?", (task_id,))[0]
        task_state = self.state.rows("SELECT status FROM task_links WHERE bead_id=?", (task_id,))[0]
        self.assertEqual(board_state["board_column"], "waiting")
        self.assertEqual(task_state["status"], "waiting")
        self.assertEqual(service.beads.moves[0][1], "waiting")

    def test_board_groups_multiple_beads_for_one_email_case(self):
        service, task_id = self._service()
        message_id = self.state.rows("SELECT source_message_id FROM task_links WHERE bead_id=?", (task_id,))[0]["source_message_id"]
        service.beads.values.append({
            "id": "legacy-email-task", "title": "Curated legacy task", "description": "Longer operator-authored case brief",
            "status": "open", "priority": 1, "issue_type": "task", "labels": ["email"],
            "due_at": "2099-01-01T12:00:00+00:00", "external_ref": "outlook:{}".format(message_id),
        })
        board = service.board()
        self.assertEqual(len(board["cards"]), 1)
        card = board["cards"][0]
        self.assertEqual(card["id"], "legacy-email-task")
        self.assertEqual(card["related_beads"][0]["id"], task_id)
        service.move("legacy-email-task", "in_progress")
        self.assertEqual({item[0] for item in service.beads.moves}, {"legacy-email-task", task_id})

    def test_unlinked_cards_do_not_inherit_empty_case_alerts(self):
        service, _task_id = self._service()
        service.beads.values.append({
            "id": "unlinked-task", "title": "Unlinked", "description": "",
            "status": "open", "priority": 4, "issue_type": "task", "labels": ["email"],
            "due_at": "", "external_ref": "mailops:unlinked",
        })
        with self.state.connect(immediate=True) as connection:
            connection.execute(
                """INSERT INTO autopilot_alerts(
                autopilot_id,case_key,dedupe_key,severity,title,detail,status,created_at,updated_at)
                VALUES('test','','empty-case','medium','Legacy alert','No linked case','open',?,?)""",
                (now_iso(), now_iso()),
            )
        card = next(item for item in service.board()["cards"] if item["id"] == "unlinked-task")
        self.assertEqual(card["case"]["key"], "")
        self.assertEqual(card["alerts"], [])

    def test_board_exposes_client_stage_for_crm_followup_bead(self):
        service, _ = self._service()
        client_tasks = MemoryTaskStore()
        clients = ClientJourneyService(self.state, client_tasks)
        journey = clients.start("crm", "client-42", "Client Example", "sales")
        followup = clients.schedule_followup(
            journey["journey_id"], "visit", "Planifier la visite", "2099-01-02T12:00:00+00:00",
        )
        candidate = next(iter(client_tasks.tasks.values()))["candidate"]
        service.beads.values.append({
            "id": followup["bead_id"], "title": candidate.title, "description": candidate.description,
            "status": "open", "priority": candidate.priority, "issue_type": "task",
            "labels": candidate.labels, "due_at": candidate.due_at.isoformat(),
            "external_ref": candidate.external_ref,
        })
        card = next(value for value in service.board()["cards"] if value["id"] == followup["bead_id"])
        self.assertEqual(card["client"]["journey_id"], journey["journey_id"])
        self.assertEqual(card["client"]["stage_id"], "new_lead")
        self.assertEqual(card["client"]["action_type"], "visit")
        event_types = {item["event_type"] for item in service.detail(followup["bead_id"])["timeline"]}
        self.assertIn("followup.scheduled", event_types)

    def test_static_dashboard_contains_kanban_and_analytical_detail_visuals(self):
        html = (STATIC_ROOT / "kanban.html").read_text()
        css = (STATIC_ROOT / "styles.css").read_text()
        script = (STATIC_ROOT / "app.js").read_text()
        self.assertIn("kanbanBoard", html)
        self.assertIn("detailDrawer", html)
        self.assertIn("case-network", css)
        self.assertIn("context-treemap", css)
        self.assertIn("networkHtml", script)
        self.assertIn("Complete case activity", script)
        self.assertIn("Autopilot review queue", script)
        self.assertIn("assignmentForm", script)
        self.assertIn("documentWorkspace", html)
        self.assertIn("document-browser", css)
        self.assertIn("renderDocuments", script)
        self.assertIn('api("/api/documents")', script)
        self.assertNotIn("agentStrip", html)
        self.assertNotIn("renderAgents", script)
        self.assertNotIn('data-view="agents"', html)

    def test_crm_voice_assistant_proposes_then_verifies_writes(self):
        html = (STATIC_ROOT / "kanban.html").read_text()
        css = (STATIC_ROOT / "styles.css").read_text()
        script = (STATIC_ROOT / "app.js").read_text()
        self.assertIn("Talk to CRM", html)
        self.assertIn("voiceAssistantPanel", html)
        self.assertIn("voice-assistant-panel", css)
        self.assertIn("window.SpeechRecognition || window.webkitSpeechRecognition", script)
        self.assertIn("Parakeet + Commander-1", html + script)
        self.assertIn('/api/voice/transcribe', script)
        self.assertIn('/api/voice/transcribe/partial', script)
        self.assertIn('setInterval(streamParakeetPartial, 900)', script)
        self.assertIn('/api/voice/stream/start', script)
        self.assertIn('/api/voice/stream/audio', script)
        self.assertIn('/api/voice/stream/finish', script)
        self.assertIn('pcm16Blob', script)
        self.assertIn('Parakeet · live transcript', script)
        self.assertNotIn('setVoiceStatus("Listening locally with Parakeet…"', script)
        self.assertIn('/api/voice/refine', script)
        self.assertIn("no command text stored", html + script)
        self.assertIn("updateVoiceLiveMessage", script)
        self.assertIn("You · live", script)
        self.assertIn("voice-message.is-user.is-live", css)
        self.assertIn("newClientFromVoice", script)
        self.assertIn('/api/clients/create', script)
        self.assertIn("+ CRM cleanup", script)
        self.assertIn("resolveVoiceDeal", script)
        self.assertIn("contracted", script)
        self.assertIn("confirmArmedAt", script)
        self.assertIn("Pointer confirmation is valid", script)
        self.assertIn("next action(?:\\s+(?:for|of)", script)
        self.assertIn("change)\\s+.+?\\s+next action", script)
        self.assertIn("(?:toot|too|two)", script)
        self.assertIn("function voiceEntityMention", script)
        self.assertIn("Confirm CRM update", script)
        self.assertIn("executeVoiceProposal", script)
        self.assertIn("verifiedClientValue", script)
        self.assertIn("CRM update verified", script)
        self.assertIn("deleteDealDialog", html)
        self.assertIn("deal-danger-zone", css)
        self.assertIn('/api/deals/${encodeURIComponent(target.dealId)}/delete', script)
        self.assertIn("expected_title", script)

    def test_field_sales_read_model_is_tenant_scoped_and_keeps_writes_off(self):
        service, task_id = self._service()
        sales = SalesRecordService(self.state)
        person = sales.create_person(SalesPersonInput(
            person_id="person-road", display_name="Road Client", preferred_language="fr",
        ))
        sales.create_pipeline("Field sales", [
            SalesStageInput(stage_id="visit", name="Visit", position=0, probability=.4),
            SalesStageInput(stage_id="proposal", name="Proposal", position=1, probability=.7),
        ], pipeline_id="pipeline-road")
        deal = sales.create_deal(SalesDealInput(
            deal_id="deal-road", title="Road opportunity", person_id=person["person_id"],
            pipeline_id="pipeline-road", stage_id="visit", value_minor=125000,
        ))
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE sales_deals SET next_action=?,next_action_due_at=? WHERE company_id=? AND deal_id=?",
                ("Confirm site access", "2099-01-02T13:00:00+00:00", "gestion-velora", deal["deal_id"]),
            )
        sales.create_activity(SalesActivityInput(
            activity_id="activity-road", activity_type="site_visit", subject="Walk the site",
            person_id=person["person_id"], deal_id=deal["deal_id"],
            starts_at="2099-01-02T14:00:00+00:00", bead_id=task_id,
            metadata={"captured_from": "mobile"},
        ))
        approval_id = service.supervisor.request_approval(
            "operations-manager", "sales.record.write", {"deal_id": deal["deal_id"]},
            [{"source": "operator"}], "Move deal after visit", "high",
        )
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO sales_sync_conflicts(
                conflict_id,company_id,provider_id,entity_type,local_id,external_id,
                base_hash,local_hash,remote_hash,local_json,remote_json,detected_at)
                VALUES('conflict-road','gestion-velora','pipedrive','deal','deal-road','pd-42',
                'base','local','remote','{}','{}','2099-01-01T00:00:00+00:00')"""
            )

        field = service.field_sales()
        self.assertEqual(field["company_id"], "gestion-velora")
        self.assertEqual(field["clients"][0]["deal_id"], "deal-road")
        self.assertEqual(field["route"][0]["activity_id"], "activity-road")
        self.assertEqual(field["approvals"][0]["approval_id"], approval_id)
        self.assertEqual(field["approvals"][0]["arguments"]["deal_id"], "deal-road")
        self.assertEqual(field["conflicts"][0]["conflict_id"], "conflict-road")
        self.assertTrue(field["capabilities"]["read_only"])
        self.assertFalse(any(field["safety"].values()))

    def test_mobile_workspace_has_all_field_views_and_shell_only_offline_cache(self):
        html = (STATIC_ROOT / "kanban.html").read_text()
        css = (STATIC_ROOT / "styles.css").read_text()
        script = (STATIC_ROOT / "app.js").read_text()
        worker = (STATIC_ROOT / "service-worker.js").read_text()
        manifest = json.loads((STATIC_ROOT / "manifest.webmanifest").read_text())
        for view in ("today", "clients", "route", "capture", "approvals", "documents", "waiting", "search"):
            self.assertIn('data-mobile-view="{}"'.format(view), html)
        self.assertIn("mobile-field-sales", css)
        self.assertNotIn("min-width: 1020px", css)
        self.assertIn("aria-busy", html)
        self.assertIn("aria-hidden=\"true\" inert", html)
        self.assertIn("updateConnectionState", script)
        self.assertIn('url.pathname.startsWith("/api/")', worker)
        self.assertNotIn("/api/field-sales", worker)
        self.assertNotIn("MAILOPS_TOKEN", html)
        self.assertNotIn("mailops-token", html)
        self.assertEqual(manifest["display"], "standalone")

    def test_document_workspace_combines_sanitized_crm_files_and_outlook_attachment_bundles(self):
        service, task_id = self._service()
        message_id = self.state.rows(
            "SELECT source_message_id FROM task_links WHERE bead_id=?", (task_id,),
        )[0]["source_message_id"]
        with self.state.connect() as connection:
            connection.execute("UPDATE messages SET has_attachments=1 WHERE id=?", (message_id,))
            connection.execute(
                """INSERT INTO sales_documents(
                company_id,document_id,document_type,title,status,storage_provider,
                storage_ref,version,metadata_json,provenance_json,created_at,updated_at)
                VALUES('gestion-velora','doc-quote','quote','Roof proposal','review','pipedrive',
                'secret-provider-path',2,?,?,?,?)""",
                (
                    json.dumps({
                        "file_name": "roof-proposal.pdf", "content_type": "application/pdf",
                        "size_bytes": 4096, "signed_url": "https://secret.example/token",
                    }),
                    json.dumps({"source": "pipedrive", "evidence_state": "provider verified"}),
                    "2026-07-18T12:00:00+00:00", "2026-07-18T12:00:00+00:00",
                ),
            )

        data = service.documents()
        self.assertEqual(data["company_id"], "gestion-velora")
        self.assertTrue(data["capabilities"]["read_only"])
        self.assertFalse(data["capabilities"]["upload"])
        crm = next(item for item in data["documents"] if item["id"] == "doc-quote")
        attachment = next(item for item in data["documents"] if item["id"] == "outlook:" + message_id)
        self.assertEqual(crm["preview_kind"], "pdf")
        self.assertEqual(crm["metadata"]["file_name"], "roof-proposal.pdf")
        self.assertNotIn("signed_url", crm["metadata"])
        self.assertNotIn("storage_ref", crm)
        self.assertTrue(crm["approval_required"])
        self.assertEqual(attachment["links"]["bead_id"], task_id)
        self.assertEqual(attachment["source"]["kind"], "outlook_email")
        self.assertFalse(data["safety"]["storage_references_exposed"])

    def test_rule_provisioning_is_disabled_in_shadow_plan(self):
        outlook = FixtureOutlookClient([])
        provisioner = RuleProvisioner(outlook, self.rules, self.state)
        plan = provisioner.shadow_plan()
        self.assertTrue(plan)
        self.assertTrue(all(not rule["isEnabled"] for rule in plan))
        self.assertTrue(any(rule["displayName"].endswith("finance-upperbee") for rule in plan))
        self.assertTrue(all("Task Created" not in rule["actions"]["assignCategories"] for rule in plan))
        report = provisioner.shadow_report([EmailMessage.from_graph(x) for x in fixture_messages()])
        self.assertEqual(report["total_messages"], len(fixture_messages()))
        self.assertIn("finance-upperbee", report["by_rule"])
        self.assertEqual(provisioner.apply(approved=False), [])
        self.assertFalse(outlook.rules)


class AutopilotTests(StoreCase):
    def test_review_only_autopilots_seed_and_empty_run_is_safe(self):
        from velora_mailops.autopilots import AUTOPILOTS
        expected = len(AUTOPILOTS)
        service = AutopilotService(self.state)
        result = service.run(now=datetime(2026, 7, 16, 12, tzinfo=timezone.utc), force=True)
        self.assertEqual(len(result["checks"]), expected)
        self.assertFalse(result["outlook_writes"])
        self.assertEqual(result["created_alerts"], 0)
        self.assertEqual(len(service.definitions()), expected)
        self.assertTrue(all(item["status"] == "ok" for item in result["checks"]))
        runs = self.state.rows("SELECT role_id,routine_id FROM agent_runs")
        self.assertEqual(len(runs), expected)
        self.assertEqual({row["role_id"] for row in runs}, {"operations-manager", "finance-controller", "maintenance-dispatcher"})

    def test_alerts_are_deduplicated_and_resolvable(self):
        AutopilotService(self.state)
        first_id, first_created = self.state.upsert_autopilot_alert(
            "waiting-48h", "case:test", "case:test", "medium", "Follow up", "Waiting 48 hours"
        )
        second_id, second_created = self.state.upsert_autopilot_alert(
            "waiting-48h", "case:test", "case:test", "high", "Follow up now", "Still waiting"
        )
        self.assertEqual(first_id, second_id)
        self.assertTrue(first_created)
        self.assertFalse(second_created)
        self.state.resolve_autopilot_alert(first_id, "resolved")
        self.assertEqual(self.state.rows("SELECT status FROM autopilot_alerts")[0]["status"], "resolved")


class CRMClientJourneyTests(StoreCase):
    def setUp(self):
        super().setUp()
        self.tasks = MemoryTaskStore()
        self.service = ClientJourneyService(self.state, self.tasks)

    def test_client_journey_creates_deduplicated_beads_followups(self):
        journey = self.service.start("hubspot", "contact-123", "Client Example", "sales")
        same = self.service.start("hubspot", "contact-123", "Client Example", "sales")
        self.assertEqual(journey["journey_id"], same["journey_id"])
        due = "2026-07-20T14:00:00-04:00"
        first = self.service.schedule_followup(journey["journey_id"], "call", "Rappeler le client", due)
        second = self.service.schedule_followup(journey["journey_id"], "call", "Rappeler le client", due)
        self.assertEqual(first["followup_id"], second["followup_id"])
        self.assertTrue(first["bead_id"])
        self.assertEqual(len(self.tasks.tasks), 1)
        detail = self.service.detail(journey["journey_id"])
        self.assertEqual(detail["stage_id"], "new_lead")
        self.assertEqual(detail["followups"][0]["action_type"], "call")

    def test_stage_advances_one_step_and_completion_requires_evidence(self):
        journey = self.service.start("crm", "client-1", "Client", "sales")
        advanced = self.service.advance(journey["journey_id"], "qualified", "Besoin confirmé")
        self.assertEqual(advanced["stage_id"], "qualified")
        with self.assertRaises(ValueError):
            self.service.advance(journey["journey_id"], "visit_completed", "Skipped")
        followup = self.service.schedule_followup(
            journey["journey_id"], "visit", "Visite du logement", "2026-07-19T14:00:00-04:00",
        )
        with self.assertRaises(ValueError):
            self.service.complete_followup(followup["followup_id"], "")
        completed = self.service.complete_followup(followup["followup_id"], "Visite effectuée; suivi demandé")
        self.assertEqual(completed["status"], "done")
        self.assertEqual(next(iter(self.tasks.tasks.values()))["status"], "closed")

    def test_due_client_followups_have_a_cooldown(self):
        journey = self.service.start("crm", "client-2", "Client", "service")
        self.service.schedule_followup(
            journey["journey_id"], "call", "Rappel", "2026-07-18T10:00:00+00:00",
        )
        now = datetime(2026, 7, 18, 12, tzinfo=timezone.utc)
        self.assertEqual(len(self.service.claim_due(now)), 1)
        self.assertEqual(self.service.claim_due(now), [])
        self.assertEqual(len(self.service.claim_due(now + timedelta(hours=25))), 1)

    def test_dashboard_includes_client_followup_counts(self):
        journey = self.service.start("crm", "client-3", "Client", "sales")
        self.service.schedule_followup(
            journey["journey_id"], "appointment", "Rendez-vous", "2026-07-18T10:00:00+00:00",
        )
        data = ExecutiveDashboard(self.state).data(datetime(2026, 7, 18, 12, tzinfo=timezone.utc))
        self.assertEqual(data["counts"]["client_followups"], 1)
        self.assertEqual(data["counts"]["client_followups_overdue"], 1)


class CRMIntegrationContractTests(unittest.TestCase):
    def test_registry_keeps_only_secret_references(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = CRMIntegrationRegistry(str(Path(directory) / "crm.json"))
            value = registry.register({
                "id": "hubspot", "display_name": "HubSpot", "transport": "stdio",
                "command": "/usr/bin/true", "args": [],
                "env": {"HUBSPOT_TOKEN": "keychain:MailOps CRM/hubspot"}, "enabled": False,
            })
            self.assertEqual(value["id"], "hubspot")
            self.assertEqual(registry.list()[0]["configured_secret_names"], ["HUBSPOT_TOKEN"])
            with self.assertRaises(ValueError):
                registry.register({
                    "id": "unsafe", "display_name": "Unsafe", "transport": "stdio",
                    "command": "/usr/bin/true", "args": [], "env": {"TOKEN": "raw-secret"},
                })

    def test_unknown_crm_tools_default_to_protected_write(self):
        self.assertTrue(tool_is_read_only("search_contacts"))
        self.assertTrue(tool_is_read_only("opportunities_list"))
        self.assertFalse(tool_is_read_only("update_contact"))
        self.assertFalse(tool_is_read_only("custom_operation"))

    def test_write_tool_creates_exact_approval_without_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            state = StateStore(str(Path(directory) / "state.db"))
            manifest = str(Path(directory) / "crm.json")
            CRMIntegrationRegistry(manifest).register({
                "id": "crm", "display_name": "CRM", "transport": "stdio",
                "command": "/usr/bin/true", "args": [], "env": {}, "enabled": True,
            })
            result = CRMConnector(state, manifest=manifest).call(
                "crm", "update_contact", {"id": "client-1", "stage": "qualified"},
            )
            self.assertFalse(result.executed)
            self.assertTrue(result.approval_id)
            approval = state.rows("SELECT action,status FROM approval_requests")[0]
            self.assertEqual(approval["action"], "crm.tool.call")
            self.assertEqual(approval["status"], "pending")


class ClientVoiceTests(StoreCase):
    def test_voice_commander_callback_and_appointment_are_typed_actions(self):
        bridge = VoiceCommanderBridge(self.state)
        callback = bridge.build("schedule_callback", "Remind me to call Sam", {
            "title": "Call Sam", "dueAt": "2026-07-20T14:00:00-04:00", "notes": "CRM follow-up",
        })
        self.assertEqual(callback.action_id, "reminder.create")
        appointment = bridge.build("schedule_appointment", "Book a visit", {
            "title": "Client visit", "startAt": "2026-07-21T14:00:00-04:00",
            "endAt": "2026-07-21T15:00:00-04:00", "location": "Building",
        })
        self.assertEqual(appointment.action_id, "calendar.create_event")
        self.assertEqual(appointment.arguments["startAt"], "2026-07-21T14:00:00-04:00")

    @patch("velora_mailops.speech.subprocess.run")
    def test_local_tts_receives_text_on_stdin(self, run):
        run.return_value.returncode = 0
        run.return_value.stderr = ""
        result = LocalSpeechOutput(self.state).speak("Prochain suivi demain.")
        self.assertTrue(result["local_only"])
        self.assertEqual(run.call_args.kwargs["input"], "Prochain suivi demain.")
        self.assertNotIn("Prochain suivi demain.", run.call_args.args[0])


class GraphSafetyTests(unittest.TestCase):
    @patch.dict("os.environ", {}, clear=True)
    def test_live_client_requires_authentication_configuration(self):
        with self.assertRaises(ValueError):
            GraphOutlookClient(token="")

    def test_static_token_remains_supported(self):
        self.assertEqual(GraphOutlookClient(token="test-token").token, "test-token")

    def test_mailbox_upn_uses_graph_users_resource(self):
        client = GraphOutlookClient(token="test-token", mailbox="info@gestionvelora.com")
        self.assertEqual(client.mailbox_resource, "users/info%40gestionvelora.com")

    def test_me_mailbox_resource_remains_supported(self):
        self.assertEqual(GraphOutlookClient(token="test-token").mailbox_resource, "me")

    def test_preview_only_listing_omits_full_body_field(self):
        client = GraphOutlookClient(token="test-token", include_body=False)
        with patch.object(client, "_request", return_value={"value": []}) as request:
            client.list_messages(limit=1)
        self.assertNotIn("body%2C", request.call_args.args[1])
        self.assertNotIn("%2Cbody&", request.call_args.args[1])

    def test_message_listing_follows_graph_pagination(self):
        client = GraphOutlookClient(token="test-token", mailbox="info@gestionvelora.com")
        first = fixture_messages()[0]
        second = fixture_messages()[1]
        pages = [
            {"value": [first], "@odata.nextLink": "https://graph.microsoft.com/v1.0/next"},
            {"value": [second]},
        ]
        with patch.object(client, "_request", side_effect=pages) as request:
            messages = client.list_messages(limit=2)
        self.assertEqual([item.id for item in messages], [first["id"], second["id"]])
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[1].args, ("GET", "https://graph.microsoft.com/v1.0/next"))

    def test_message_listing_collects_inbox_and_sent_items(self):
        client = GraphOutlookClient(
            token="test-token", mailbox="info@gestionvelora.com", folders=("inbox", "sentitems")
        )
        inbox = dict(fixture_messages()[0])
        sent = dict(fixture_messages()[1])
        sent["sentDateTime"] = sent.pop("receivedDateTime")
        with patch.object(client, "_request", side_effect=[{"value": [inbox]}, {"value": [sent]}]) as request:
            messages = client.list_messages(limit=10)
        self.assertEqual([item.source_folder for item in messages], ["inbox", "sentitems"])
        self.assertFalse(messages[0].is_outbound)
        self.assertTrue(messages[1].is_outbound)
        self.assertIn("mailFolders/inbox/messages", request.call_args_list[0].args[1])
        self.assertIn("mailFolders/sentitems/messages", request.call_args_list[1].args[1])

    def test_client_credential_token_is_cached_until_near_expiry(self):
        clock = [100.0]
        provider = ClientCredentialTokenProvider(
            "tenant", "client", secret_loader=lambda: "secret", clock=lambda: clock[0]
        )
        response = unittest.mock.MagicMock()
        response.read.return_value = json.dumps({"access_token": "token-one", "expires_in": 3600}).encode()
        response.__enter__.return_value = response
        with patch("urllib.request.urlopen", return_value=response) as request:
            self.assertEqual(provider.access_token(), "token-one")
            self.assertEqual(provider.access_token(), "token-one")
            self.assertEqual(request.call_count, 1)


class ZBeadsAdapterTests(unittest.TestCase):
    def test_real_beads_adapter_upserts_without_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["br", "init", "--prefix", "mailtest"], cwd=directory, check=True, capture_output=True)
            store = BeadsTaskStore(directory)
            candidate = TaskCandidate(
                dedupe_key="conversation:abc",
                title="Review tenant request",
                description="Test task\n\n## Acceptance Criteria\n\n- Resolved",
                priority=2,
                due_at=datetime.now(timezone.utc) + timedelta(days=1),
                labels=["email", "tenant"],
                external_ref="outlook:test",
                message_id="test",
            )
            first = store.upsert(candidate)
            second = store.upsert(candidate)
            self.assertEqual(first, second)
            listing = subprocess.run(["br", "list", "--json"], cwd=directory, check=True, capture_output=True, text=True)
            self.assertEqual(len(json.loads(listing.stdout)["issues"]), 1)

    def test_real_beads_adapter_adopts_existing_outlook_task(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["br", "init", "--prefix", "mailtest"], cwd=directory, check=True, capture_output=True)
            created = subprocess.run(
                ["br", "create", "Existing operator task", "--external-ref", "outlook:test", "--json"],
                cwd=directory, check=True, capture_output=True, text=True,
            )
            existing_id = json.loads(created.stdout)["id"]
            candidate = TaskCandidate(
                dedupe_key="conversation:abc", title="Automated title", description="Automated description",
                priority=2, due_at=datetime.now(timezone.utc) + timedelta(days=1), labels=["email"],
                external_ref="outlook:test", message_id="test",
            )
            self.assertEqual(BeadsTaskStore(directory).upsert(candidate), existing_id)
            listing = subprocess.run(["br", "list", "--json"], cwd=directory, check=True, capture_output=True, text=True)
            issues = json.loads(listing.stdout)["issues"]
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0]["title"], "Existing operator task")


if __name__ == "__main__":
    unittest.main()
