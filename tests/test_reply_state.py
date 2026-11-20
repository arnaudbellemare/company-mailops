import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from velora_mailops.dashboard import ExecutiveDashboard
from velora_mailops.database import StateStore
from velora_mailops.intelligence import BusinessMemory
from velora_mailops.models import (
    Classification, EmailAddress, EmailMessage, Language, ReplyState,
    RequestType, Topic, WorkflowState,
)
from velora_mailops.reply_state import authored_text, decide_reply_state, response_expectation


NOW = datetime(2026, 9, 10, 14, 0, tzinfo=timezone.utc)


def message(body, *, message_id="m1", direction="inbound", when=NOW, is_read=False):
    outbound = direction == "outbound"
    return EmailMessage(
        id=message_id,
        subject="Window repair",
        sender=EmailAddress("info@gestionvelora.com" if outbound else "vendor@example.com"),
        recipients=[EmailAddress("vendor@example.com")] if outbound else [EmailAddress("info@gestionvelora.com")],
        received_at=when,
        body_text=body,
        body_preview=body,
        conversation_id="conversation-1",
        source_folder="sentitems" if outbound else "inbox",
        is_read=is_read,
    )


def classification(*, actionable=False, confidence=0.95, request_type=RequestType.CONTRACTOR):
    return Classification(
        topic=Topic.CONTRACTORS,
        workflow={WorkflowState.ACTION_NEEDED} if actionable else set(),
        request_type=request_type,
        language=Language.ENGLISH,
        confidence=confidence,
        rule_id="test-rule",
        actionable=actionable,
        task_key="case-window",
    )


class ReplyStateRulesTest(unittest.TestCase):
    def test_actionable_inbound_needs_reply_even_when_read(self):
        result = decide_reply_state(
            message("Can you confirm the repair date?", is_read=True),
            classification(actionable=True),
            reply_due_at="2026-09-11T14:00:00+00:00",
        )
        self.assertEqual(result.state, ReplyState.NEEDS_REPLY)
        self.assertEqual(result.reply_due_at, "2026-09-11T14:00:00+00:00")

    def test_unread_informational_message_needs_no_reply(self):
        result = decide_reply_state(message("FYI, the report is attached."), classification())
        self.assertEqual(result.state, ReplyState.NO_REPLY_NEEDED)

    def test_outbound_question_waits_for_external_reply(self):
        result = decide_reply_state(
            message("Could you confirm the installation date?", direction="outbound"),
            classification(),
            participant="vendor@example.com",
        )
        self.assertEqual(result.state, ReplyState.WAITING_EXTERNAL)
        self.assertTrue(result.response_expected)
        self.assertEqual(result.waiting_for, "vendor@example.com")
        self.assertEqual(datetime.fromisoformat(result.follow_up_at), NOW + timedelta(hours=72))

    def test_outbound_thank_you_and_fyi_do_not_create_waiting(self):
        for body in ("Thank you!", "FYI — the report is attached."):
            with self.subTest(body=body):
                result = decide_reply_state(message(body, direction="outbound"), classification())
                self.assertEqual(result.state, ReplyState.NO_REPLY_NEEDED)
                self.assertFalse(result.response_expected)

    def test_no_reply_instruction_overrides_quoted_question(self):
        result = response_expectation(
            message("No reply required.\n\nFrom: Vendor\nDid you approve the quote?", direction="outbound")
        )
        self.assertFalse(result[0])

    def test_quoted_question_does_not_turn_acknowledgement_into_waiting(self):
        item = message(
            "Thank you!<div id=\"divRplyFwdMsg\">Could you approve the quote?</div>",
            direction="outbound",
        )
        self.assertEqual(authored_text(item), "Thank you!")
        self.assertFalse(response_expectation(item)[0])

    def test_outbound_acknowledgement_preserves_internal_work(self):
        previous = {"reply_state": "needs_reply", "status": "action_needed"}
        result = decide_reply_state(
            message("Thank you, we are reviewing this.", direction="outbound"),
            classification(), previous=previous,
        )
        self.assertEqual(result.state, ReplyState.INTERNAL_ACTION)

    def test_inbound_acknowledgement_preserves_waiting_expectation(self):
        previous = {
            "reply_state": "waiting_external", "status": "waiting", "response_expected": 1,
            "expected_response": "Please send the service date.",
            "waiting_for": "vendor@example.com",
            "follow_up_at": "2026-09-13T14:00:00+00:00",
        }
        result = decide_reply_state(message("Received, thank you."), classification(), previous=previous)
        self.assertEqual(result.state, ReplyState.WAITING_EXTERNAL)
        self.assertEqual(result.expected_response, "Please send the service date.")

    def test_low_confidence_actionable_inbound_needs_review(self):
        result = decide_reply_state(
            message("Can somebody look at this?"), classification(actionable=True, confidence=0.65)
        )
        self.assertEqual(result.state, ReplyState.NEEDS_REVIEW)


class ReplyStatePersistenceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "mailops.db"))
        self.memory = BusinessMemory(self.state)

    def tearDown(self):
        self.temp.cleanup()

    def ingest(self, item, result):
        self.state.upsert_message(item, result)
        self.memory.ingest(item, result)

    def test_read_state_is_persisted_but_not_used_as_reply_state(self):
        self.ingest(message("Can you confirm the date?", is_read=True), classification(actionable=True))
        stored_message = self.state.rows("SELECT is_read,read_state_known FROM messages")[0]
        stored_case = self.state.rows("SELECT reply_state FROM cases")[0]
        self.assertEqual(dict(stored_message), {"is_read": 1, "read_state_known": 1})
        self.assertEqual(stored_case["reply_state"], "needs_reply")

    def test_older_backfill_cannot_overwrite_newer_reply_state(self):
        newer = message("Can you confirm the final date?", message_id="newer", when=NOW)
        older = message(
            "FYI — preliminary note.", message_id="older", direction="outbound",
            when=NOW - timedelta(days=2),
        )
        self.ingest(newer, classification(actionable=True))
        self.ingest(older, classification())
        stored = self.state.rows(
            "SELECT reply_state,reply_state_message_id,last_inbound_at,last_outbound_at FROM cases"
        )[0]
        self.assertEqual(stored["reply_state"], "needs_reply")
        self.assertEqual(stored["reply_state_message_id"], "newer")
        self.assertEqual(stored["last_inbound_at"], NOW.isoformat())
        self.assertEqual(stored["last_outbound_at"], (NOW - timedelta(days=2)).isoformat())

    def test_dashboard_reports_unread_separately_from_reply_obligation(self):
        self.ingest(message("FYI — attached.", message_id="unread-info"), classification())
        self.ingest(
            message("Historical state not refreshed.", message_id="unknown-read-state", when=NOW - timedelta(minutes=1)),
            classification(),
        )
        with self.state.connect(immediate=True) as connection:
            connection.execute(
                "UPDATE messages SET read_state_known=0 WHERE id='unknown-read-state'"
            )
        self.ingest(
            message("Please confirm receipt.", message_id="needs-reply", is_read=True, when=NOW + timedelta(minutes=1)),
            classification(actionable=True),
        )
        data = ExecutiveDashboard(self.state).data(now=NOW + timedelta(hours=1))
        self.assertEqual(data["counts"]["unread"], 1)
        self.assertEqual(data["counts"]["needs_reply"], 1)
        self.assertEqual(data["unread_messages"][0]["id"], "unread-info")
        self.assertEqual(data["needs_reply"][0]["case_key"], "case-window")

    def test_legacy_wait_without_explicit_expectation_is_routed_to_review(self):
        self.ingest(message("Legacy waiting case."), classification())
        with self.state.connect(immediate=True) as connection:
            connection.execute(
                """UPDATE cases SET reply_state='waiting_external',
                reply_state_reason='Migrated from legacy case status',
                response_expected=1,expected_response='',follow_up_at=''
                WHERE case_key='case-window'"""
            )
            connection.execute("DELETE FROM schema_migrations WHERE version=14")
            connection.execute("PRAGMA user_version=13")

        migrated = StateStore(str(self.state.path))
        stored = migrated.rows(
            "SELECT reply_state,reply_state_reason,response_expected FROM cases WHERE case_key='case-window'"
        )[0]
        self.assertEqual(stored["reply_state"], "needs_review")
        self.assertIn("explicit response expectation", stored["reply_state_reason"])
        self.assertEqual(stored["response_expected"], 0)


if __name__ == "__main__":
    unittest.main()
