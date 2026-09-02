"""The real-estate pipeline, the mail-to-client bridge, and the next-action loop."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from velora_mailops.autopilots import AUTOPILOTS, AutopilotService
from velora_mailops.database import StateStore, now_iso
from velora_mailops.realestate import (
    REAL_ESTATE_STAGES, classify_inquiry, client_file, deal_health, delete_deal,
    display_name_for, extract_availability, find_person_by_email,
    is_client_sender, list_inquiries, move_deal_stage, record_visit_outcome,
    schedule_visit, seed_pipeline, set_next_action, sync_client_documents,
    sync_clients, update_client,
)
from velora_mailops.sales import SalesDealInput, SalesPersonInput, SalesRecordService

NOW = datetime(2026, 7, 21, 12, tzinfo=timezone.utc)
MAILBOX = "info@gestionvelora.com"


class PipelineSeedTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "s.db"))

    def tearDown(self):
        self.temp.cleanup()

    def test_stages_are_created_in_order(self):
        result = seed_pipeline(self.state, "gestion-velora", "tester")
        self.assertTrue(result["created"])
        rows = self.state.rows(
            "SELECT name,position FROM sales_stages WHERE company_id='gestion-velora' ORDER BY position"
        )
        self.assertEqual([r["name"] for r in rows], [s[1] for s in REAL_ESTATE_STAGES])

    def test_reseeding_leaves_an_existing_pipeline_alone(self):
        # Re-running must not duplicate stages or move deals already sitting on them.
        seed_pipeline(self.state, "gestion-velora", "tester")
        again = seed_pipeline(self.state, "gestion-velora", "tester")
        self.assertFalse(again["created"])
        count = self.state.rows("SELECT COUNT(*) AS n FROM sales_stages")[0]["n"]
        self.assertEqual(count, len(REAL_ESTATE_STAGES))

    def test_terminal_stages_carry_their_outcome(self):
        seed_pipeline(self.state, "gestion-velora", "tester")
        outcomes = {
            r["stage_id"]: r["terminal_outcome"]
            for r in self.state.rows("SELECT stage_id,terminal_outcome FROM sales_stages")
        }
        self.assertEqual(outcomes["stage-closed-won"], "won")
        self.assertEqual(outcomes["stage-closed-lost"], "lost")
        self.assertEqual(outcomes["stage-new-lead"], "none")


class SenderFilterTest(unittest.TestCase):
    """A bogus contact pollutes the client list and every count derived from it."""

    def test_machine_senders_are_refused(self):
        for address in (
            "noreply@x.com", "messages-noreply@linkedin.com", "position-tracking@semrush.com",
            "follow-suggestions@mail.instagram.com", "bouclair@inspiration.bouclair.com",
            "staples@easy.staples.ca", "mailer-daemon@x.com", "alerts+deals@x.com",
        ):
            self.assertFalse(is_client_sender(address, MAILBOX), address)

    def test_our_own_mailbox_and_colleagues_are_not_clients(self):
        self.assertFalse(is_client_sender(MAILBOX, MAILBOX))
        self.assertFalse(is_client_sender("arnaud@gestionvelora.com", MAILBOX))

    def test_real_people_pass(self):
        for address in ("sarah.morin@live.ca", "joy.wissa@cainlamarre.ca", "kyoka80@hotmail.com"):
            self.assertTrue(is_client_sender(address, MAILBOX), address)

    def test_malformed_input_is_refused_rather_than_raising(self):
        for address in ("", "not-an-email", "@nolocal.com", None):
            self.assertFalse(is_client_sender(address, MAILBOX))

    def test_display_name_prefers_the_sender_name(self):
        self.assertEqual(display_name_for("s.morin@live.ca", "Sarah Morin"), "Sarah Morin")
        self.assertEqual(display_name_for("jean-luc.tremblay@x.ca", ""), "Jean Luc Tremblay")
        # A name that is just the address again is no better than deriving one.
        self.assertEqual(display_name_for("bob@x.com", "bob@x.com"), "Bob")


class ClientBridgeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "s.db"))
        with self.state.connect() as c:
            for index, (mid, sender, folder, recipients) in enumerate([
                ("in-1", "sarah.morin@live.ca", "inbox", "[]"),
                ("in-2", "noreply@x.com", "inbox", "[]"),
                ("in-3", "stranger@nowhere.com", "inbox", "[]"),
                ("out-1", MAILBOX, "sentitems", '["sarah.morin@live.ca"]'),
            ]):
                c.execute(
                    """INSERT INTO messages(id,stable_identity,conversation_id,received_at,sender,
                       subject,body_hash,topic,workflow_json,categories_json,confidence,rule_id,
                       task_key,web_link,last_seen_at,source_folder,body_preview,language,
                       recipients_json,has_attachments)
                       VALUES(?,?,?,?,?,'s','h','Reports','{}','[]',0.9,'r','','',?,?,'','fr',?,0)""",
                    (mid, mid, "conv-{}".format(index), now_iso(), sender, now_iso(), folder, recipients),
                )
            c.execute(
                """INSERT INTO cases(case_key,conversation_id,title,topic,request_type,status,owner,
                   original_message_id,last_message_id,answered_summary,waiting_for,
                   resolution_evidence,confidence,created_at,updated_at)
                   VALUES('case-1','conv-0','t','Reports','general','open','o','in-1','in-1','','','',0.9,?,?)""",
                (now_iso(), now_iso()),
            )
            c.execute("INSERT INTO case_messages(case_key,message_id,direction,occurred_at) VALUES('case-1','in-1','inbound',?)", (now_iso(),))

    def tearDown(self):
        self.temp.cleanup()

    def _run(self, **kwargs):
        return sync_clients(self.state, "gestion-velora", MAILBOX, "tester", **kwargs)

    def test_dry_run_writes_nothing(self):
        report = self._run()
        self.assertEqual(report["mode"], "dry-run")
        self.assertEqual(report["people"], 1)
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS n FROM sales_people")[0]["n"], 0)

    def test_only_correspondents_become_clients(self):
        # sarah was replied to; the stranger never was, and noreply is machinery.
        report = self._run(apply=True)
        self.assertEqual(report["people"], 1)
        emails = [row["normalized_value"] for row in
                  self.state.rows("SELECT normalized_value FROM sales_person_channels")]
        self.assertEqual(emails, ["sarah.morin@live.ca"])

    def test_dry_run_counts_the_links_an_apply_would_make(self):
        # The preview must not understate the work: links were reported as zero
        # when the person did not exist yet.
        self.assertEqual(self._run()["case_links"], 1)

    def test_applying_twice_creates_one_person_and_one_link(self):
        self._run(apply=True)
        self._run(apply=True)
        self.assertEqual(self.state.rows("SELECT COUNT(*) AS n FROM sales_people")[0]["n"], 1)
        links = self.state.rows(
            "SELECT COUNT(*) AS n FROM sales_provenance WHERE source_type='case'")[0]["n"]
        self.assertEqual(links, 1)

    def test_resolution_is_case_insensitive(self):
        self._run(apply=True)
        self.assertTrue(find_person_by_email(self.state, "gestion-velora", "SARAH.MORIN@LIVE.CA"))

    def test_dropping_the_reply_requirement_widens_the_net(self):
        report = self._run(require_reply=False)
        self.assertEqual(report["people"], 2)


class DisplayNameResolutionTest(unittest.TestCase):
    """Clients get real names: stored sender_name first, Graph once, derivation last."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "s.db"))
        with self.state.connect() as c:
            for mid, sender, name, folder, recipients in [
                ("in-1", "bingjianzhang@yahoo.ca", "Bingjian Zhang", "inbox", "[]"),
                ("in-2", "fufuhan18@gmail.com", "", "inbox", "[]"),
                ("out-1", MAILBOX, "", "sentitems",
                 '["bingjianzhang@yahoo.ca","fufuhan18@gmail.com"]'),
            ]:
                c.execute(
                    """INSERT INTO messages(id,stable_identity,conversation_id,received_at,sender,
                       subject,body_hash,topic,workflow_json,categories_json,confidence,rule_id,
                       task_key,web_link,last_seen_at,source_folder,body_preview,language,
                       recipients_json,has_attachments,sender_name)
                       VALUES(?,?,?,?,?,'s','h','Reports','{}','[]',0.9,'r','','',?,?,'','fr',?,0,?)""",
                    (mid, mid, "c-" + mid, now_iso(), sender, now_iso(), folder, recipients, name),
                )

    def tearDown(self):
        self.temp.cleanup()

    def test_stored_sender_name_wins_without_any_lookup(self):
        calls = []
        report = sync_clients(
            self.state, "gestion-velora", MAILBOX, "tester", apply=True,
            name_resolver=lambda mid: calls.append(mid) or "Should Not Be Used",
        )
        by_email = {p["email"]: p["display_name"] for p in report["sample"]}
        self.assertEqual(by_email["bingjianzhang@yahoo.ca"], "Bingjian Zhang")
        self.assertNotIn("in-1", calls, "a stored name must not trigger a lookup")

    def test_resolver_fills_the_gap_and_is_written_back(self):
        report = sync_clients(
            self.state, "gestion-velora", MAILBOX, "tester", apply=True,
            name_resolver=lambda mid: "Fufu Han" if mid == "in-2" else "",
        )
        by_email = {p["email"]: p["display_name"] for p in report["sample"]}
        self.assertEqual(by_email["fufuhan18@gmail.com"], "Fufu Han")
        stored = self.state.rows("SELECT sender_name FROM messages WHERE id='in-2'")[0]
        self.assertEqual(stored["sender_name"], "Fufu Han")

    def test_a_failing_resolver_degrades_to_derivation(self):
        def broken(mid):
            raise RuntimeError("Graph is down")
        report = sync_clients(
            self.state, "gestion-velora", MAILBOX, "tester", apply=True, name_resolver=broken,
        )
        by_email = {p["email"]: p["display_name"] for p in report["sample"]}
        self.assertEqual(by_email["fufuhan18@gmail.com"], "Fufuhan18")

    def test_upsert_keeps_a_name_an_empty_refresh_would_erase(self):
        from velora_mailops.models import EmailAddress, EmailMessage
        from tests.test_third_pass_regressions import _classification
        message = EmailMessage(
            id="in-1", subject="s", sender=EmailAddress("bingjianzhang@yahoo.ca", ""),
            received_at=datetime(2026, 7, 1, tzinfo=timezone.utc),
        )
        self.state.upsert_message(message, _classification("fallback-review"))
        stored = self.state.rows("SELECT sender_name FROM messages WHERE id='in-1'")[0]
        self.assertEqual(stored["sender_name"], "Bingjian Zhang")


class NextActionLoopTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "s.db"))
        seed_pipeline(self.state, "gestion-velora", "tester")
        self.records = SalesRecordService(self.state, "gestion-velora")
        self.person = self.records.create_person(SalesPersonInput(display_name="Sarah Morin"))

    def tearDown(self):
        self.temp.cleanup()

    def _deal(self, stage, action="", due="", updated=None):
        deal = self.records.create_deal(SalesDealInput(
            title="Condo Mackay", pipeline_id="pipeline-real-estate",
            stage_id=stage, person_id=self.person["person_id"],
        ))
        with self.state.connect() as c:
            c.execute(
                "UPDATE sales_deals SET next_action=?,next_action_due_at=?,updated_at=? WHERE deal_id=?",
                (action, due, (updated or NOW).isoformat(), deal["deal_id"]),
            )
        return deal["deal_id"]

    def _state_of(self, deal_id):
        return {row["deal_id"]: row for row in deal_health(self.state, "gestion-velora", NOW)}[deal_id]["state"]

    def test_a_deal_with_no_next_action_is_rotting(self):
        deal = self._deal("stage-offer")
        self.assertEqual(self._state_of(deal), "rotting")

    def test_a_missed_next_action_is_overdue(self):
        deal = self._deal("stage-contacted", "Call back", (NOW - timedelta(days=3)).isoformat())
        self.assertEqual(self._state_of(deal), "overdue")

    def test_a_scheduled_future_action_is_on_track(self):
        deal = self._deal("stage-showing", "Book showing", (NOW + timedelta(days=2)).isoformat())
        self.assertEqual(self._state_of(deal), "on_track")

    def test_stage_cadence_decides_staleness(self):
        # Offer submitted allows 2 days of silence; under contract allows 14.
        idle = NOW - timedelta(days=6)
        hot = self._deal("stage-offer", "Chase response", (NOW + timedelta(days=5)).isoformat(), idle)
        slow = self._deal("stage-under-contract", "Await notary", (NOW + timedelta(days=5)).isoformat(), idle)
        self.assertEqual(self._state_of(hot), "stale")
        self.assertEqual(self._state_of(slow), "on_track")

    def test_closed_deals_are_not_chased(self):
        deal = self._deal("stage-offer")
        with self.state.connect() as c:
            c.execute("UPDATE sales_deals SET status='won' WHERE deal_id=?", (deal,))
        self.assertEqual(deal_health(self.state, "gestion-velora", NOW), [])

    def test_setting_a_next_action_clears_the_rot_and_is_audited(self):
        deal = self._deal("stage-offer")
        set_next_action(self.state, "gestion-velora", deal, "Call the buyer",
                        (NOW + timedelta(days=1)).isoformat(), "operator")
        self.assertEqual(self._state_of(deal), "on_track")
        audits = self.state.rows(
            "SELECT COUNT(*) AS n FROM audit_events WHERE action='sales.deal.next_action'")[0]["n"]
        self.assertEqual(audits, 1)

    def test_an_empty_next_action_is_refused(self):
        deal = self._deal("stage-offer")
        with self.assertRaises(ValueError):
            set_next_action(self.state, "gestion-velora", deal, "   ", "", "operator")

    def test_an_invalid_due_date_is_refused(self):
        deal = self._deal("stage-offer")
        with self.assertRaises(ValueError):
            set_next_action(self.state, "gestion-velora", deal, "Call", "next tuesday", "operator")


class RottingAutopilotTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "s.db"))
        seed_pipeline(self.state, "gestion-velora", "tester")

    def tearDown(self):
        self.temp.cleanup()

    def test_the_check_is_registered_and_review_only(self):
        definition = [d for d in AUTOPILOTS if d["id"] == "deal-rotting"]
        self.assertEqual(len(definition), 1)
        result = AutopilotService(self.state).run(now=NOW, force=True)
        check = [c for c in result["checks"] if c["id"] == "deal-rotting"][0]
        self.assertEqual(check["status"], "ok")
        self.assertFalse(result["outlook_writes"])

    def test_an_empty_pipeline_raises_no_alerts(self):
        result = AutopilotService(self.state).run(now=NOW, force=True)
        self.assertEqual([c for c in result["checks"] if c["id"] == "deal-rotting"][0]["matches"], 0)

    def test_a_rotting_deal_raises_one_alert_and_deduplicates(self):
        records = SalesRecordService(self.state, "gestion-velora")
        person = records.create_person(SalesPersonInput(display_name="Sarah Morin"))
        records.create_deal(SalesDealInput(
            title="Duplex Rosemont", pipeline_id="pipeline-real-estate",
            stage_id="stage-offer", person_id=person["person_id"],
        ))
        AutopilotService(self.state).run(now=NOW, force=True)
        AutopilotService(self.state).run(now=NOW, force=True)
        alerts = self.state.rows(
            "SELECT title,severity FROM autopilot_alerts WHERE autopilot_id='deal-rotting'")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["severity"], "high")
        self.assertIn("Duplex Rosemont", alerts[0]["title"])


class VisitLoopTest(unittest.TestCase):
    """The road mechanic: book, one-tap outcome, follow-up re-armed."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "s.db"))
        seed_pipeline(self.state, "gestion-velora", "agent")
        records = SalesRecordService(self.state, "gestion-velora")
        person = records.create_person(SalesPersonInput(display_name="Sarah Morin"))
        self.deal = records.create_deal(SalesDealInput(
            title="Condo Mackay", pipeline_id="pipeline-real-estate",
            stage_id="stage-showing", person_id=person["person_id"],
        ))["deal_id"]

    def tearDown(self):
        self.temp.cleanup()

    def _book(self):
        return schedule_visit(
            self.state, "gestion-velora", self.deal,
            (NOW + timedelta(days=1)).isoformat(), "agent", address="1160 Mackay #303",
        )

    def _health(self):
        return deal_health(self.state, "gestion-velora", NOW)[0]

    def test_booking_a_visit_arms_the_deal(self):
        self._book()
        health = self._health()
        self.assertEqual(health["state"], "on_track")
        self.assertIn("Hold the visit", health["next_action"])

    def test_liked_completes_and_moves_toward_an_offer(self):
        visit = self._book()
        result = record_visit_outcome(
            self.state, "gestion-velora", visit["activity_id"], "liked", "agent")
        self.assertEqual(result["status"], "done")
        self.assertIn("offer", self._health()["next_action"].lower())

    def test_reschedule_cancels_and_extracts_availability(self):
        visit = self._book()
        result = record_visit_outcome(
            self.state, "gestion-velora", visit["activity_id"], "reschedule", "agent",
            availability_text="Je peux jeudi 17h ou vendredi apres-midi, ou le 2026-07-25.")
        self.assertEqual(result["status"], "cancelled")
        self.assertIn("2026-07-25", result["availability_candidates"])
        self.assertIn("jeudi", result["availability_candidates"])
        self.assertIn("Propose new visit times", self._health()["next_action"])

    def test_a_closed_visit_cannot_be_closed_twice(self):
        visit = self._book()
        record_visit_outcome(self.state, "gestion-velora", visit["activity_id"], "liked", "agent")
        with self.assertRaises(ValueError):
            record_visit_outcome(self.state, "gestion-velora", visit["activity_id"], "disliked", "agent")

    def test_an_unknown_outcome_is_refused(self):
        visit = self._book()
        with self.assertRaises(ValueError):
            record_visit_outcome(self.state, "gestion-velora", visit["activity_id"], "maybe", "agent")

    def test_outcome_and_notes_survive_on_the_activity(self):
        visit = self._book()
        record_visit_outcome(
            self.state, "gestion-velora", visit["activity_id"], "disliked", "agent",
            notes="Too dark, wants a balcony")
        row = self.state.rows(
            "SELECT outcome,metadata_json FROM sales_activities WHERE activity_id=?",
            (visit["activity_id"],))[0]
        self.assertEqual(row["outcome"], "disliked")
        self.assertIn("balcony", row["metadata_json"])
        # The booking metadata must survive the outcome merge, not be replaced.
        self.assertIn("1160 Mackay", row["metadata_json"])


class AvailabilityExtractionTest(unittest.TestCase):
    """Candidates for the operator, never a booking."""

    def test_french_forms(self):
        text = "Je suis disponible mardi ou mercredi vers 14h30, sinon demain matin"
        found = extract_availability(text)
        for token in ("mardi", "mercredi", "14h30", "demain", "matin"):
            self.assertIn(token, found)

    def test_dates_and_clock_times(self):
        found = extract_availability("Le 2026-07-25 a 17:30, ou le 25/07")
        self.assertIn("2026-07-25", found)
        self.assertIn("17:30", found)
        self.assertIn("25/07", found)

    def test_empty_and_junk_yield_nothing(self):
        self.assertEqual(extract_availability(""), [])
        self.assertEqual(extract_availability("Merci pour votre message."), [])

    def test_duplicates_collapse_and_output_is_capped(self):
        found = extract_availability("lundi " * 40)
        self.assertEqual(found, ["lundi"])


class InquiryDetectionTest(unittest.TestCase):
    def test_centris_by_sender_and_by_link(self):
        self.assertEqual(classify_inquiry("info@centris.ca", "Documents partages"), "centris")
        self.assertEqual(
            classify_inquiry("x@y.com", "Suivi", "voir https://www.centris.ca/fr/12345"), "centris")

    def test_visit_requests_in_french(self):
        for subject in ("Demande de visite - Condo Mackay", "Demande de rendez-vous",
                        "RE: Demande d'information"):
            self.assertEqual(classify_inquiry("x@y.com", subject), "visit_request", subject)

    def test_ordinary_mail_is_not_an_inquiry(self):
        self.assertEqual(classify_inquiry("x@y.com", "Facture juillet 2026"), "")

    def test_listing_carries_resolution_state_and_availability(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        state = StateStore(str(Path(temp.name) / "s.db"))
        with state.connect() as c:
            c.execute(
                """INSERT INTO messages(id,stable_identity,conversation_id,received_at,sender,
                   subject,body_hash,topic,workflow_json,categories_json,confidence,rule_id,
                   task_key,web_link,last_seen_at,source_folder,body_preview,language,
                   recipients_json,has_attachments)
                   VALUES('m1','m1','c1',?,'sarah.morin@live.ca','Demande de visite','h','Reports',
                   '{}','[]',0.9,'r','','',?,'inbox','Disponible samedi matin','fr','[]',0)""",
                (now_iso(), now_iso()))
        report = list_inquiries(state, "gestion-velora", MAILBOX)
        self.assertEqual(len(report["inquiries"]), 1)
        item = report["inquiries"][0]
        self.assertFalse(item["known_client"])
        self.assertIn("samedi", item["availability_candidates"])


class StageSuggestionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "s.db"))
        seed_pipeline(self.state, "gestion-velora", "agent")
        records = SalesRecordService(self.state, "gestion-velora")
        person = records.create_person(SalesPersonInput(display_name="Sarah Morin"))
        self.records, self.person = records, person

    def tearDown(self):
        self.temp.cleanup()

    def test_a_rotting_deal_carries_the_stage_remedy(self):
        self.records.create_deal(SalesDealInput(
            title="Duplex", pipeline_id="pipeline-real-estate",
            stage_id="stage-offer", person_id=self.person["person_id"]))
        health = deal_health(self.state, "gestion-velora", NOW)[0]
        self.assertEqual(health["state"], "rotting")
        self.assertEqual(health["suggested_action"], "Follow up on the offer response")

    def test_an_on_track_deal_carries_no_suggestion(self):
        deal = self.records.create_deal(SalesDealInput(
            title="Duplex", pipeline_id="pipeline-real-estate",
            stage_id="stage-offer", person_id=self.person["person_id"]))["deal_id"]
        set_next_action(self.state, "gestion-velora", deal, "Chase",
                        (NOW + timedelta(days=1)).isoformat(), "agent")
        self.assertEqual(deal_health(self.state, "gestion-velora", NOW)[0]["suggested_action"], "")


class FieldSalesPayloadTest(unittest.TestCase):
    """The board's contract: stages, per-deal health, and the tally."""

    def test_field_sales_carries_stages_health_and_tally(self):
        from unittest import mock
        from velora_mailops import kanban as kanban_module

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        state_path = str(Path(temp.name) / "s.db")
        state = StateStore(state_path)
        seed_pipeline(state, "gestion-velora", "agent")
        records = SalesRecordService(state, "gestion-velora")
        person = records.create_person(SalesPersonInput(display_name="Sarah Morin"))
        records.create_deal(SalesDealInput(
            title="Duplex Rosemont", pipeline_id="pipeline-real-estate",
            stage_id="stage-offer", person_id=person["person_id"]))

        class _NoBeads:
            def __init__(self, workspace):
                pass

            def issues(self):
                return []

        with mock.patch.object(kanban_module, "BeadsClient", _NoBeads):
            service = kanban_module.KanbanService(state_path, temp.name)
            payload = service.field_sales()

        working = [s_ for s_ in payload["stages"] if s_["terminal_outcome"] == "none"]
        self.assertEqual(len(working), 6)
        self.assertEqual(payload["deal_states"]["rotting"], 1)
        deal = next(c for c in payload["clients"] if c["title"] == "Duplex Rosemont")
        self.assertEqual(deal["health"]["state"], "rotting")
        self.assertEqual(deal["health"]["suggested_action"], "Follow up on the offer response")
        self.assertEqual(deal["display_name"], "Sarah Morin")

    def test_next_action_endpoint_arms_the_deal(self):
        from unittest import mock
        from velora_mailops import kanban as kanban_module

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        state_path = str(Path(temp.name) / "s.db")
        state = StateStore(state_path)
        seed_pipeline(state, "gestion-velora", "agent")
        records = SalesRecordService(state, "gestion-velora")
        deal = records.create_deal(SalesDealInput(
            title="Duplex", pipeline_id="pipeline-real-estate", stage_id="stage-offer"))

        class _NoBeads:
            def __init__(self, workspace):
                pass

            def issues(self):
                return []

        with mock.patch.object(kanban_module, "BeadsClient", _NoBeads):
            service = kanban_module.KanbanService(state_path, temp.name)
            # field_sales() judges health against the real clock, so the due date
            # must be relative to it: a fixed July date rotted into "overdue" once
            # the calendar passed it.
            service.set_deal_next_action(deal["deal_id"], {
                "action": "Chase the response",
                "due_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                "by": "Operator",
            })
            payload = service.field_sales()
        item = next(c for c in payload["clients"] if c["deal_id"] == deal["deal_id"])
        self.assertEqual(item["health"]["state"], "on_track")
        self.assertEqual(item["next_action"], "Chase the response")


class ClientDocumentsTest(unittest.TestCase):
    """Attachments file onto the client who sent them, and only them."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "s.db"))
        records = SalesRecordService(self.state, "gestion-velora")
        self.person = records.create_person(SalesPersonInput(display_name="Sarah Morin"))
        records.add_person_channel(
            self.person["person_id"], "email", "sarah.morin@live.ca", primary=True)
        with self.state.connect() as c:
            for mid, sender, folder in [
                ("in-1", "sarah.morin@live.ca", "inbox"),
                ("in-2", "stranger@nowhere.com", "inbox"),
                ("out-1", MAILBOX, "sentitems"),
            ]:
                c.execute(
                    """INSERT INTO messages(id,stable_identity,conversation_id,received_at,sender,
                       subject,body_hash,topic,workflow_json,categories_json,confidence,rule_id,
                       task_key,web_link,last_seen_at,source_folder,body_preview,language,
                       recipients_json,has_attachments,sender_name)
                       VALUES(?,?,?,?,?,'s','h','Reports','{}','[]',0.9,'r','','',?,?,'','fr','[]',1,'')""",
                    (mid, mid, "c-" + mid, now_iso(), sender, now_iso(), folder),
                )
                c.execute(
                    """INSERT INTO outlook_attachments(
                       company_id,document_id,message_id,provider_attachment_id,file_name,
                       attachment_kind,reported_content_type,size_bytes,content_sha256,
                       document_revision,reconciliation_status,first_seen_at,last_seen_at)
                       VALUES('gestion-velora',?,?,'p-'||?,'promesse-achat.pdf','file',
                       'application/pdf',1000,'sha-'||?,'r1','verified',?,?)""",
                    ("att-" + mid, mid, mid, mid, now_iso(), now_iso()),
                )

    def tearDown(self):
        self.temp.cleanup()

    def _run(self, **kwargs):
        return sync_client_documents(self.state, "gestion-velora", "tester", **kwargs)

    def test_dry_run_files_nothing(self):
        report = self._run()
        self.assertEqual(report["mode"], "dry-run")
        self.assertEqual(report["filed"], 1)
        self.assertEqual(
            self.state.rows("SELECT COUNT(*) AS n FROM sales_documents")[0]["n"], 0)

    def test_only_the_known_senders_attachment_is_filed(self):
        report = self._run(apply=True)
        self.assertEqual(report["filed"], 1)
        rows = self.state.rows(
            "SELECT person_id,title,document_type,status,storage_ref FROM sales_documents")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["person_id"], self.person["person_id"])
        self.assertEqual(rows[0]["title"], "promesse-achat.pdf")
        self.assertEqual(rows[0]["document_type"], "pdf")
        self.assertEqual(rows[0]["status"], "review")
        self.assertEqual(rows[0]["storage_ref"], "att-in-1")

    def test_refiling_is_idempotent(self):
        self._run(apply=True)
        report = self._run(apply=True)
        self.assertEqual(report["filed"], 0)
        self.assertEqual(report["already_filed"], 1)
        self.assertEqual(
            self.state.rows("SELECT COUNT(*) AS n FROM sales_documents")[0]["n"], 1)

    def test_the_client_file_answers_in_one_call(self):
        self._run(apply=True)
        seed_pipeline(self.state, "gestion-velora", "tester")
        records = SalesRecordService(self.state, "gestion-velora")
        records.create_deal(SalesDealInput(
            title="Condo Mackay", pipeline_id="pipeline-real-estate",
            stage_id="stage-showing", person_id=self.person["person_id"]))
        result = client_file(self.state, "gestion-velora", "sarah.morin@live.ca")
        self.assertEqual(result["person"]["display_name"], "Sarah Morin")
        self.assertEqual(len(result["documents"]), 1)
        self.assertEqual(result["documents"][0]["title"], "promesse-achat.pdf")
        self.assertEqual(len(result["deals"]), 1)
        self.assertEqual(result["deals"][0]["state"], "rotting")

    def test_an_unknown_client_raises(self):
        with self.assertRaises(ValueError):
            client_file(self.state, "gestion-velora", "nobody@nowhere.com")


class DealComposerTest(unittest.TestCase):
    """Opening a deal from the operator's board, with or without a new client."""

    def setUp(self):
        from unittest import mock
        from velora_mailops import kanban as kanban_module
        self.temp = tempfile.TemporaryDirectory()
        state_path = str(Path(self.temp.name) / "s.db")
        self.state = StateStore(state_path)
        seed_pipeline(self.state, "gestion-velora", "tester")
        records = SalesRecordService(self.state, "gestion-velora")
        self.person = records.create_person(SalesPersonInput(display_name="Sarah Morin"))
        records.add_person_channel(
            self.person["person_id"], "email", "sarah.morin@live.ca", primary=True)

        class _NoBeads:
            def __init__(self, workspace):
                pass

            def issues(self):
                return []

        patcher = mock.patch.object(kanban_module, "BeadsClient", _NoBeads)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = kanban_module.KanbanService(state_path, self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_existing_client_by_email(self):
        result = self.service.create_deal_from_board({
            "title": "Condo Mackay #303 — buyer", "stage_id": "stage-new-lead",
            "client_email": "SARAH.MORIN@LIVE.CA",
        })
        self.assertFalse(result["created_client"])
        self.assertEqual(result["person_id"], self.person["person_id"])

    def test_new_client_is_created_with_channel_and_name(self):
        result = self.service.create_deal_from_board({
            "title": "Plateau 2BR — buyer", "stage_id": "stage-contacted",
            "client_email": "marc.tremblay@gmail.com", "client_name": "Marc Tremblay",
            "value": "450000", "next_action": "Call to qualify",
        })
        self.assertTrue(result["created_client"])
        person = self.state.rows(
            "SELECT display_name FROM sales_people WHERE person_id=?",
            (result["person_id"],))[0]
        self.assertEqual(person["display_name"], "Marc Tremblay")
        deal = self.state.rows(
            "SELECT value_minor,next_action FROM sales_deals WHERE deal_id=?",
            (result["deal_id"],))[0]
        self.assertEqual(deal["value_minor"], 45000000)
        self.assertEqual(deal["next_action"], "Call to qualify")
        self.assertTrue(find_person_by_email(self.state, "gestion-velora", "marc.tremblay@gmail.com"))

    def test_confirmed_voice_client_can_be_created_without_a_deal(self):
        result = self.service.create_client_from_voice({
            "display_name": "Arno Belmore",
            "email": "asapbelmar@hotmail.com",
            "phone": "5147771731",
        })
        self.assertTrue(result["created"])
        self.assertEqual(result["client"]["person"]["display_name"], "Arno Belmore")
        channels = {item["channel_type"]: item["value"] for item in result["client"]["channels"]}
        self.assertEqual(channels["email"], "asapbelmar@hotmail.com")
        self.assertEqual(channels["phone"], "5147771731")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.service.create_client_from_voice({
                "display_name": "Duplicate", "email": "asapbelmar@hotmail.com",
            })

    def test_refusals_are_specific(self):
        with self.assertRaises(ValueError):
            self.service.create_deal_from_board({"title": "", "stage_id": "stage-new-lead"})
        with self.assertRaises(ValueError):
            self.service.create_deal_from_board({
                "title": "x", "stage_id": "stage-closed-won",
                "client_email": "sarah.morin@live.ca"})
        with self.assertRaises(ValueError):
            self.service.create_deal_from_board({"title": "x", "stage_id": "stage-new-lead"})
        with self.assertRaises(ValueError):
            self.service.create_deal_from_board({
                "title": "x", "stage_id": "stage-new-lead",
                "client_email": "sarah.morin@live.ca", "value": "lots"})

    def test_the_new_deal_lands_on_the_board_with_health(self):
        self.service.create_deal_from_board({
            "title": "Condo Mackay", "stage_id": "stage-new-lead",
            "client_email": "sarah.morin@live.ca",
        })
        payload = self.service.field_sales()
        deal = payload["clients"][0]
        self.assertEqual(deal["health"]["state"], "rotting")
        self.assertEqual(payload["deal_states"]["rotting"], 1)

    def test_manual_uncheck_cannot_override_canonical_stage_facts(self):
        result = self.service.create_deal_from_board({
            "title": "Condo Mackay", "stage_id": "stage-new-lead",
            "client_email": "sarah.morin@live.ca", "next_action": "Call Sarah",
        })
        checklist = self.service.toggle_deal_checklist(result["deal_id"], {
            "item_id": "identity", "complete": False,
        })
        by_id = {item["id"]: item for item in checklist["items"]}
        self.assertTrue(by_id["identity"]["complete"])
        self.assertTrue(by_id["identity"]["automatic"])
        self.assertTrue(by_id["next_action"]["complete"])
        self.assertTrue(by_id["next_action"]["automatic"])

    def test_interested_property_creates_a_linked_showing(self):
        result = self.service.create_deal_from_board({
            "title": "1160 Mackay #303", "stage_id": "stage-showing",
            "client_email": "sarah.morin@live.ca",
            "showing_location": "1160 Mackay St, Montréal",
            "showing_at": "2026-07-25T14:00:00-04:00",
        })
        self.assertTrue(result["showing_id"])
        activity = self.state.rows(
            "SELECT * FROM sales_activities WHERE activity_id=?",
            (result["showing_id"],),
        )[0]
        self.assertEqual(activity["activity_type"], "showing")
        self.assertEqual(activity["deal_id"], result["deal_id"])
        self.assertEqual(activity["person_id"], self.person["person_id"])
        self.assertIn("1160 Mackay", activity["metadata_json"])

    def test_showing_address_and_time_must_be_supplied_together(self):
        with self.assertRaisesRegex(ValueError, "both the showing address"):
            self.service.create_deal_from_board({
                "title": "1160 Mackay #303", "stage_id": "stage-showing",
                "client_email": "sarah.morin@live.ca",
                "showing_location": "1160 Mackay St, Montréal",
            })

    def test_multiple_interested_properties_persist_and_create_showings(self):
        properties = [
            {
                "reference": "1160 Mackay St, Montréal",
                "showing_at": "2026-07-25T14:00:00-04:00",
            },
            {
                "reference": "https://example.test/listings/42",
                "showing_at": "2026-07-26T10:30:00-04:00",
            },
            {"reference": "Plateau 2BR shortlist", "showing_at": ""},
        ]
        result = self.service.create_deal_from_board({
            "title": "Buyer shortlist", "stage_id": "stage-showing",
            "client_email": "sarah.morin@live.ca",
            "interested_properties": properties,
        })
        self.assertEqual(len(result["showing_ids"]), 2)
        deal = self.state.rows(
            "SELECT custom_fields_json FROM sales_deals WHERE deal_id=?",
            (result["deal_id"],),
        )[0]
        self.assertEqual(json.loads(deal["custom_fields_json"])["interested_properties"], properties)
        activities = self.state.rows(
            "SELECT metadata_json FROM sales_activities WHERE deal_id=? ORDER BY starts_at",
            (result["deal_id"],),
        )
        self.assertEqual(len(activities), 2)
        self.assertEqual(
            json.loads(activities[1]["metadata_json"])["listing_url"],
            "https://example.test/listings/42",
        )

    def test_property_reference_is_required_when_showing_time_is_set(self):
        with self.assertRaisesRegex(ValueError, "address or listing link"):
            self.service.create_deal_from_board({
                "title": "Buyer shortlist", "stage_id": "stage-showing",
                "client_email": "sarah.morin@live.ca",
                "interested_properties": [{
                    "reference": "",
                    "showing_at": "2026-07-25T14:00:00-04:00",
                }],
            })

    def test_interested_properties_are_limited(self):
        with self.assertRaisesRegex(ValueError, "no more than 20"):
            self.service.create_deal_from_board({
                "title": "Buyer shortlist", "stage_id": "stage-showing",
                "client_email": "sarah.morin@live.ca",
                "interested_properties": [
                    {"reference": "Listing {}".format(index)} for index in range(21)
                ],
            })


class DealMoveTest(unittest.TestCase):
    """Stage moves, including closing and reopening."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "s.db"))
        seed_pipeline(self.state, "gestion-velora", "tester")
        records = SalesRecordService(self.state, "gestion-velora")
        person = records.create_person(SalesPersonInput(display_name="Sarah Morin"))
        self.deal = records.create_deal(SalesDealInput(
            title="Condo Mackay", pipeline_id="pipeline-real-estate",
            stage_id="stage-new-lead", person_id=person["person_id"]))["deal_id"]

    def tearDown(self):
        self.temp.cleanup()

    def _row(self):
        return self.state.rows(
            "SELECT stage_id,status,probability,closed_at,loss_reason FROM sales_deals WHERE deal_id=?",
            (self.deal,))[0]

    def test_moving_between_working_stages_updates_probability(self):
        result = move_deal_stage(self.state, "gestion-velora", self.deal, "stage-offer", "op")
        self.assertEqual(result["status"], "open")
        row = self._row()
        self.assertEqual(row["stage_id"], "stage-offer")
        self.assertEqual(row["probability"], 0.65)
        self.assertIsNone(row["closed_at"])

    def test_won_closes_the_deal(self):
        move_deal_stage(self.state, "gestion-velora", self.deal, "stage-closed-won", "op")
        row = self._row()
        self.assertEqual(row["status"], "won")
        self.assertTrue(row["closed_at"])
        self.assertEqual(deal_health(self.state, "gestion-velora"), [])

    def test_lost_records_the_reason_and_reopening_clears_it(self):
        move_deal_stage(self.state, "gestion-velora", self.deal, "stage-closed-lost", "op",
                        loss_reason="Chose another broker")
        row = self._row()
        self.assertEqual(row["status"], "lost")
        self.assertEqual(row["loss_reason"], "Chose another broker")
        move_deal_stage(self.state, "gestion-velora", self.deal, "stage-contacted", "op")
        row = self._row()
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["loss_reason"], "")
        self.assertIsNone(row["closed_at"])

    def test_a_foreign_stage_is_refused(self):
        with self.assertRaises(ValueError):
            move_deal_stage(self.state, "gestion-velora", self.deal, "stage-nowhere", "op")

    def test_the_move_is_audited(self):
        move_deal_stage(self.state, "gestion-velora", self.deal, "stage-offer", "op")
        count = self.state.rows(
            "SELECT COUNT(*) AS n FROM audit_events WHERE action='sales.deal.move'")[0]["n"]
        self.assertEqual(count, 1)


class DealDeleteTest(unittest.TestCase):
    """Deleting a deal hides it while retaining the client and audit history."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "s.db"))
        seed_pipeline(self.state, "gestion-velora", "tester")
        records = SalesRecordService(self.state, "gestion-velora")
        self.person = records.create_person(SalesPersonInput(display_name="Sarah Morin"))
        self.deal = records.create_deal(SalesDealInput(
            title="Condo Mackay", pipeline_id="pipeline-real-estate",
            stage_id="stage-new-lead", person_id=self.person["person_id"]))["deal_id"]

    def tearDown(self):
        self.temp.cleanup()

    def test_delete_soft_deletes_only_the_exact_deal(self):
        result = delete_deal(
            self.state, "gestion-velora", self.deal, "Condo Mackay", "operator")
        self.assertTrue(result["deleted"])
        deleted_at = self.state.rows(
            "SELECT deleted_at FROM sales_deals WHERE deal_id=?", (self.deal,))[0]["deleted_at"]
        self.assertTrue(deleted_at)
        self.assertEqual(deal_health(self.state, "gestion-velora"), [])
        people = self.state.rows(
            "SELECT display_name,deleted_at FROM sales_people WHERE person_id=?",
            (self.person["person_id"],))
        self.assertEqual(people[0]["display_name"], "Sarah Morin")
        self.assertIsNone(people[0]["deleted_at"])

    def test_title_guard_refuses_a_stale_or_wrong_confirmation(self):
        with self.assertRaisesRegex(ValueError, "deal changed"):
            delete_deal(
                self.state, "gestion-velora", self.deal, "Different deal", "operator")
        row = self.state.rows(
            "SELECT deleted_at FROM sales_deals WHERE deal_id=?", (self.deal,))[0]
        self.assertIsNone(row["deleted_at"])

    def test_delete_is_audited(self):
        delete_deal(self.state, "gestion-velora", self.deal, "Condo Mackay", "operator")
        audits = self.state.rows(
            "SELECT action,actor FROM audit_events WHERE entity_id=?", (self.deal,))
        self.assertTrue(any(
            row["action"] == "sales.deal.delete" and row["actor"] == "operator"
            for row in audits
        ))


class ClientUpdateTest(unittest.TestCase):
    """Editing a client: name, channels, and the areas they are hunting in."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "s.db"))
        records = SalesRecordService(self.state, "gestion-velora")
        self.person = records.create_person(SalesPersonInput(display_name="Gestion Velora"))
        records.add_person_channel(
            self.person["person_id"], "email", "old@x.com", primary=True)

    def tearDown(self):
        self.temp.cleanup()

    def _update(self, **kwargs):
        return update_client(
            self.state, "gestion-velora", self.person["person_id"], "operator", **kwargs)

    def test_rename_and_areas_land_in_the_client_file(self):
        self._update(display_name="Marc Tremblay", preferred_areas="Rosemont, Villeray")
        result = client_file(self.state, "gestion-velora", self.person["person_id"])
        self.assertEqual(result["person"]["display_name"], "Marc Tremblay")
        self.assertEqual(result["person"]["preferred_areas"], ["Rosemont", "Villeray"])

    def test_new_email_becomes_primary_and_the_old_address_still_resolves(self):
        # The bridge matches senders by known address; history must keep working.
        self._update(email="new@x.com")
        channels = self.state.rows(
            """SELECT normalized_value, is_primary FROM sales_person_channels
               WHERE channel_type='email' ORDER BY is_primary DESC""")
        self.assertEqual(channels[0]["normalized_value"], "new@x.com")
        self.assertEqual(len(channels), 2)
        self.assertEqual(
            find_person_by_email(self.state, "gestion-velora", "old@x.com"),
            self.person["person_id"])
        self.assertEqual(
            find_person_by_email(self.state, "gestion-velora", "new@x.com"),
            self.person["person_id"])

    def test_re_saving_the_same_email_adds_nothing(self):
        self._update(email="OLD@x.com")
        count = self.state.rows(
            "SELECT COUNT(*) AS n FROM sales_person_channels WHERE channel_type='email'")[0]["n"]
        self.assertEqual(count, 1)

    def test_phone_is_added_as_its_own_channel(self):
        self._update(phone="514 555 1234")
        row = self.state.rows(
            "SELECT value,normalized_value,is_primary FROM sales_person_channels WHERE channel_type='phone'")[0]
        self.assertEqual(row["value"], "514 555 1234")
        self.assertEqual(row["normalized_value"], "5145551234")
        self.assertTrue(row["is_primary"])

    def test_client_file_recovers_legacy_redacted_phone_for_display(self):
        self._update(phone="514 555 1234")
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE sales_person_channels SET value='[REDACTED_ACCOUNT]' WHERE channel_type='phone'"
            )
        result = client_file(self.state, "gestion-velora", self.person["person_id"])
        phone = next(channel for channel in result["channels"] if channel["channel_type"] == "phone")
        self.assertEqual(phone["value"], "5145551234")

    def test_a_demoted_email_can_be_promoted_back(self):
        self._update(email="new@x.com")
        self._update(email="old@x.com")
        primary = self.state.rows(
            """SELECT normalized_value FROM sales_person_channels
               WHERE channel_type='email' AND is_primary=1""")
        self.assertEqual([row["normalized_value"] for row in primary], ["old@x.com"])

    def test_changes_are_audited_and_no_ops_are_not(self):
        self._update(display_name="Marc Tremblay")
        self._update(display_name="Marc Tremblay")
        count = self.state.rows(
            "SELECT COUNT(*) AS n FROM audit_events WHERE action='sales.client.update'")[0]["n"]
        self.assertEqual(count, 1)

    def test_resolving_by_email_works_and_unknown_refs_fail(self):
        result = update_client(
            self.state, "gestion-velora", "old@x.com", "operator", phone="514 555 0000")
        self.assertEqual(result["person_id"], self.person["person_id"])
        with self.assertRaises(ValueError):
            update_client(self.state, "gestion-velora", "nobody@x.com", "operator",
                          display_name="X")


if __name__ == "__main__":
    unittest.main()
