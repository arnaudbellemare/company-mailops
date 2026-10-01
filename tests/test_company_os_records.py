"""Company OS as the system of record: the durable write-through outbox.

Every test drives the real client over a loopback socket against
``tests.company_os_fake.FakeCompanyOS`` (the external-records route), and the real
mutation code paths against a real SQLite file.
"""

import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from tests.company_os_fake import FakeCompanyOS
from velora_mailops import company_os_records as records
from velora_mailops.cli import main as cli_main
from velora_mailops.company_os_approvals import CompanyOSConfig, CompanyOSNotConfigured
from velora_mailops.database import StateStore
from velora_mailops.models import InvoiceEvent, InvoiceState
from velora_mailops.obligations import ObligationsLedger
from velora_mailops.realestate import delete_deal, move_deal_stage, set_next_action
from velora_mailops.sales import SalesDealInput, SalesRecordService, SalesStageInput


COMPANY = "gestion-velora"
T0 = 1_800_000_000


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = str(Path(self.temp.name) / "mailops.db")
        self.state = StateStore(self.db)
        self.ledger = ObligationsLedger(self.state)
        self.sales = SalesRecordService(self.state)

    # -- helpers --------------------------------------------------------------

    def fake(self, **kwargs) -> FakeCompanyOS:
        fake = FakeCompanyOS(**kwargs).install(self)
        return fake

    def obligation(self, title="BFL instalment", **fields):
        fields.setdefault("kind", "payment")
        fields.setdefault("due_at", "2026-09-28")
        return self.ledger.add(dict(title=title, **fields), "Arnaud")

    def invoice(self, key="INV-1", amount="100.00", state=InvoiceState.UNPAID, day=1):
        return self.state.upsert_invoice(InvoiceEvent(
            key=key, invoice_number=key, customer="Acme", amount=Decimal(amount), state=state,
            message_id="m-" + key, occurred_at=datetime(2026, 9, day, tzinfo=timezone.utc),
        ))

    def case(self, key="case-1", status="action_needed", participant="sam@example.com", message="m1"):
        self.state.upsert_case(
            key, "conv-" + key, "Roof leak", "maintenance", "request", status, None, message, 0.9,
            "inbound", participant,
        )

    def deal(self, deal_id="deal-1"):
        if not self.state.rows("SELECT 1 FROM sales_pipelines WHERE pipeline_id='pipeline-road'"):
            self.sales.create_pipeline(
                "Road sales",
                [SalesStageInput("New", "new", 0, 0.1), SalesStageInput("Won", "won", 1, 1.0, "won")],
                pipeline_id="pipeline-road", default=True,
            )
        return self.sales.create_deal(SalesDealInput("Acme renovation", "pipeline-road", "new", deal_id=deal_id))

    def outbox(self, kind=None, ref=None):
        rows = self.state.rows("SELECT * FROM company_os_records ORDER BY kind,external_ref")
        return [
            row for row in rows
            if (kind is None or row["kind"] == kind) and (ref is None or row["external_ref"] == ref)
        ]

    def one(self, kind, ref):
        rows = self.outbox(kind, ref)
        self.assertEqual(len(rows), 1, "expected one outbox row for {} {}".format(kind, ref))
        return rows[0]

    def drain(self, fake, at=T0, limit=50, **kwargs):
        return records.drain_company_os_outbox(
            self.state, limit, config=fake.config, clock=lambda: at, timeout=5, **kwargs,
        )


class MutationEnqueueTests(Base):
    def test_every_record_kind_is_enqueued_by_its_real_mutation_path(self):
        row = self.obligation()
        self.assertEqual(self.one("obligation", row["obligation_id"])["source_version"], 1)
        self.ledger.update(row["obligation_id"], {"notes": "called the broker"}, "Arnaud")
        self.assertEqual(self.one("obligation", row["obligation_id"])["source_version"], 2)

        self.invoice("INV-9")
        self.assertEqual(self.one("invoice", "INV-9")["source_version"], 1)
        self.invoice("INV-9", state=InvoiceState.PAID, day=2)
        self.assertEqual(self.one("invoice", "INV-9")["source_version"], 2)

        self.case("case-1")
        self.assertGreaterEqual(self.one("case", "case-1")["source_version"], 1)
        before = self.one("case", "case-1")["source_version"]
        self.state.update_case_assignment("case-1", "Arnaud Bellemare", "squad-ops", True, ["Pat"])
        self.assertGreater(self.one("case", "case-1")["source_version"], before, "assignment is part of the case record")

        deal = self.deal("deal-1")
        self.assertEqual(self.one("deal", deal["deal_id"])["source_version"], 1)
        set_next_action(self.state, COMPANY, "deal-1", "Call back", "2026-09-30T12:00:00+00:00", "Arnaud")
        self.assertEqual(self.one("deal", "deal-1")["source_version"], 2)
        move_deal_stage(self.state, COMPANY, "deal-1", "won", "Arnaud")
        self.assertEqual(self.one("deal", "deal-1")["source_version"], 3)
        delete_deal(self.state, COMPANY, "deal-1", "Acme renovation", "Arnaud")
        self.assertEqual(self.one("deal", "deal-1")["source_version"], 4)
        self.assertEqual(self.drain_payload("deal", "deal-1")[1], True, "a soft-deleted deal is sent as deleted")

    def drain_payload(self, kind, ref):
        with self.state.connect() as connection:
            return records.load_payload(connection, kind, ref)

    def test_dynamic_crm_sync_style_update_is_covered_too(self):
        # sales_sync builds its UPDATE from column names at runtime; a trigger covers it
        # without that code knowing the outbox exists.
        self.deal("deal-2")
        before = self.one("deal", "deal-2")["source_version"]
        with self.state.connect() as connection:
            connection.execute("UPDATE sales_deals SET title=?,updated_at=? WHERE deal_id=?", ("Renamed", "2026-10-01", "deal-2"))
        self.assertEqual(self.one("deal", "deal-2")["source_version"], before + 1)

    def test_hard_delete_enqueues_a_tombstone(self):
        self.invoice("INV-DEL")
        with self.state.connect() as connection:
            connection.execute("DELETE FROM invoices WHERE invoice_key='INV-DEL'")
        row = self.one("invoice", "INV-DEL")
        self.assertEqual((row["deleted"], row["source_version"]), (1, 2))
        self.assertEqual(json.loads(row["tombstone_json"])["invoice_key"], "INV-DEL")
        fake = self.fake()
        self.drain(fake)
        body = fake.puts[-1]["body"]
        self.assertTrue(body["deleted"])
        self.assertEqual(body["payload"]["invoice_key"], "INV-DEL")

    def test_rollback_leaves_no_outbox_row(self):
        with self.assertRaises(RuntimeError):
            with self.state.connect() as connection:
                connection.execute(
                    """INSERT INTO invoices(invoice_key,invoice_number,customer,amount,state,source_message_id,occurred_at,updated_at)
                    VALUES('INV-RB','INV-RB','Acme','1','unpaid','m','2026-09-01','2026-09-01')"""
                )
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM company_os_records WHERE external_ref='INV-RB'").fetchone()[0], 1,
                    "the outbox row exists inside the mutation's own transaction",
                )
                raise RuntimeError("the mutation fails after the write")
        self.assertEqual(self.state.rows("SELECT * FROM invoices WHERE invoice_key='INV-RB'"), [])
        self.assertEqual(self.outbox("invoice", "INV-RB"), [], "a rolled-back mutation must not leave an outbox row")

    def test_rollback_of_an_update_does_not_bump_the_version(self):
        self.invoice("INV-RB2")
        before = self.one("invoice", "INV-RB2")["source_version"]
        with self.assertRaises(RuntimeError):
            with self.state.connect() as connection:
                connection.execute("UPDATE invoices SET customer='Other' WHERE invoice_key='INV-RB2'")
                raise RuntimeError("boom")
        self.assertEqual(self.one("invoice", "INV-RB2")["source_version"], before)

    def test_outbox_is_written_in_the_same_transaction_as_the_mutation(self):
        # A second connection must not see the outbox row before the mutation commits.
        with self.state.connect(immediate=True) as writer:
            writer.execute(
                """INSERT INTO invoices(invoice_key,invoice_number,customer,amount,state,source_message_id,occurred_at,updated_at)
                VALUES('INV-TX','INV-TX','Acme','1','unpaid','m','2026-09-01','2026-09-01')"""
            )
            other = sqlite3.connect(self.db)
            try:
                self.assertEqual(other.execute("SELECT COUNT(*) FROM company_os_records WHERE external_ref='INV-TX'").fetchone()[0], 0)
            finally:
                other.close()
            self.assertEqual(writer.execute("SELECT COUNT(*) FROM company_os_records WHERE external_ref='INV-TX'").fetchone()[0], 1)
        self.assertEqual(len(self.outbox("invoice", "INV-TX")), 1)

    def test_migration_17_upgrades_an_existing_database(self):
        self.invoice("INV-OLD")
        connection = sqlite3.connect(self.db)
        try:
            for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'company_os_outbox_%'").fetchall():
                connection.execute("DROP TRIGGER {}".format(name))
            connection.execute("DROP TABLE company_os_records")
            connection.execute("DELETE FROM schema_migrations WHERE version=17")
            connection.execute("PRAGMA user_version=16")
            connection.commit()
        finally:
            connection.close()
        upgraded = StateStore(self.db)
        self.assertIn(17, [row["version"] for row in upgraded.schema_versions()])
        self.assertEqual(upgraded.rows("SELECT * FROM company_os_records"), [], "old rows are queued by backfill, not by migration")
        upgraded.upsert_invoice(InvoiceEvent("INV-NEW", "INV-NEW", "Acme", Decimal("5"), InvoiceState.UNPAID, "m", datetime(2026, 9, 3, tzinfo=timezone.utc)))
        self.assertEqual(len(upgraded.rows("SELECT * FROM company_os_records WHERE external_ref='INV-NEW'")), 1)


class DrainTests(Base):
    def test_drain_delivers_with_the_contract_request_and_marks_the_row(self):
        fake = self.fake()
        self.invoice("INV/2026 #7", amount="250.00")
        result = self.drain(fake)
        self.assertEqual((result["delivered"], result["attempted"], result["pending"]), (1, 1, 0))
        put = fake.puts[-1]
        self.assertEqual(
            put["path"], "/api/company/companies/{}/external-records/invoice/INV%2F2026%20%237".format(fake.company_id),
        )
        self.assertEqual(put["external_ref"], "INV/2026 #7")
        self.assertEqual(put["headers"]["x-hsm-principal-token"], fake.token)
        self.assertEqual(put["headers"]["x-hsm-principal-company-id"], fake.company_id)
        self.assertEqual(put["headers"]["content-type"], "application/json")
        body = put["body"]
        self.assertEqual((body["source_system"], body["source_version"], body["deleted"]), ("mailops", 1, False))
        self.assertEqual((body["payload"]["invoice_key"], body["payload"]["amount"], body["payload"]["state"]), ("INV/2026 #7", "250.00", "unpaid"))
        row = self.one("invoice", "INV/2026 #7")
        self.assertEqual((row["status"], row["settled_version"], row["settled_outcome"], row["attempts"]), ("delivered", 1, "delivered", 0))
        self.assertTrue(row["company_os_record_id"])
        self.assertEqual(self.drain(fake)["attempted"], 0, "a delivered record is not sent again")
        self.assertEqual(len(fake.puts), 1)

    def test_every_kind_carries_its_full_record(self):
        fake = self.fake()
        row = self.obligation(evidence=[{"type": "note", "ref": "n1"}], recurrence={"months": 1})
        self.case("case-full")
        self.state.update_case_assignment("case-full", "Arnaud Bellemare", "squad-ops", True, ["Pat"])
        self.invoice("INV-FULL")
        self.deal("deal-full")
        self.drain(fake)
        obligation = fake.records[("obligation", row["obligation_id"])]["payload"]
        self.assertEqual((obligation["title"], obligation["evidence"][0]["ref"], obligation["recurrence"]), ("BFL instalment", "n1", {"months": 1}))
        case = fake.records[("case", "case-full")]["payload"]
        self.assertEqual(case["assignment"]["squad_id"], "squad-ops")
        self.assertEqual((case["watchers"], case["participants"]), (["Pat"], [{"email": "sam@example.com", "role": "external"}]))
        deal = fake.records[("deal", "deal-full")]["payload"]
        self.assertEqual((deal["stage_name"], deal["custom_fields"], deal["company_id"]), ("New", {}, COMPANY))
        self.assertIn(("invoice", "INV-FULL"), fake.records)

    def test_coalescing_sends_only_the_latest_state_with_a_strictly_higher_version(self):
        fake = self.fake()
        row = self.obligation()
        ref = row["obligation_id"]
        self.drain(fake)
        for note in ("one", "two", "three"):
            self.ledger.update(ref, {"notes": note}, "Arnaud")
        self.assertEqual(self.one("obligation", ref)["source_version"], 4)
        self.assertEqual(len(self.outbox("obligation", ref)), 1, "undelivered changes share one pending row")
        self.drain(fake)
        self.assertEqual(fake.put_versions("obligation", ref), [1, 4], "three queued edits became one PUT, versions still increasing")
        self.assertEqual(fake.records[("obligation", ref)]["payload"]["notes"], "three")
        self.ledger.update(ref, {"notes": "four"}, "Arnaud")
        self.drain(fake)
        versions = fake.put_versions("obligation", ref)
        self.assertEqual(versions, sorted(set(versions)), "source_version is strictly increasing")
        self.assertEqual(versions[-1], 5)

    def test_a_change_made_while_a_send_is_in_flight_is_not_lost(self):
        fake = self.fake()
        row = self.obligation()
        ref = row["obligation_id"]

        def edit_during_send(kind, external_ref, body):
            if body["source_version"] == 1:
                self.ledger.update(ref, {"notes": "edited mid-flight"}, "Arnaud")
            return None

        fake.put_override = edit_during_send
        self.drain(fake)
        row = self.one("obligation", ref)
        self.assertEqual((row["status"], row["settled_version"], row["source_version"]), ("pending", 1, 2))
        fake.put_override = None
        self.drain(fake)
        self.assertEqual(fake.records[("obligation", ref)]["payload"]["notes"], "edited mid-flight")
        self.assertEqual(self.one("obligation", ref)["status"], "delivered")

    def test_unchanged_payload_does_not_spend_a_version(self):
        fake = self.fake()
        self.invoice("INV-SAME")
        self.drain(fake)
        with self.state.connect() as connection:  # a rewrite that changes nothing Company OS holds
            connection.execute("UPDATE invoices SET customer=customer WHERE invoice_key='INV-SAME'")
        self.assertEqual(self.one("invoice", "INV-SAME")["status"], "pending")
        result = self.drain(fake)
        self.assertEqual((result["unchanged_skipped"], result["attempted"]), (1, 0))
        self.assertEqual(len(fake.puts), 1)
        self.assertEqual(self.one("invoice", "INV-SAME")["status"], "delivered")

    def test_409_marks_superseded_logs_it_and_is_never_retried(self):
        fake = self.fake()
        fake.put_override = (409, {"error": "newer version held", "source_version": 99})
        self.invoice("INV-409")
        with self.assertLogs("velora_mailops.company_os_records", level="WARNING") as logs:
            result = self.drain(fake)
        self.assertEqual((result["superseded"], result["retrying"], result["dead_lettered"]), (1, 0, 0))
        self.assertIn("INV-409", "\n".join(logs.output))
        row = self.one("invoice", "INV-409")
        self.assertEqual((row["status"], row["settled_outcome"], row["last_http_status"]), ("superseded", "superseded", 409))
        self.assertTrue(self.state.rows("SELECT 1 FROM audit_events WHERE action='company_os.record.superseded' AND entity_id='invoice:INV-409'"))
        self.drain(fake, at=T0 + 10_000)
        self.assertEqual(len(fake.puts), 1, "409 is final for that version")
        # a later local change is a new version and gets its own attempt
        fake.put_override = None
        self.invoice("INV-409", state=InvoiceState.PAID, day=2)
        self.drain(fake, at=T0 + 10_001)
        self.assertEqual(fake.put_versions("invoice", "INV-409"), [1, 2])

    def test_422_dead_letters_with_the_error_and_stops_sending(self):
        fake = self.fake()
        fake.put_override = (422, {"error": "payload.amount must be a number"})
        self.invoice("INV-422")
        with self.assertLogs("velora_mailops.company_os_records", level="ERROR"):
            result = self.drain(fake)
        self.assertEqual((result["dead_lettered"], result["retrying"]), (1, 0))
        row = self.one("invoice", "INV-422")
        self.assertEqual((row["status"], row["last_http_status"]), ("dead", 422))
        self.assertIn("payload.amount must be a number", row["last_error"])
        self.drain(fake, at=T0 + 100_000)
        self.assertEqual(len(fake.puts), 1, "a dead letter is parked, not retried")
        dead = records.outbox_status(self.state)["dead_letters"]
        self.assertEqual([(item["kind"], item["external_ref"]) for item in dead], [("invoice", "INV-422")])
        self.assertIn("payload.amount", dead[0]["last_error"])

    def test_400_is_also_a_dead_letter_and_requeue_sends_it_again(self):
        fake = self.fake()
        fake.put_override = (400, {"error": "bad kind"})
        self.invoice("INV-400")
        self.drain(fake)
        self.assertEqual(self.one("invoice", "INV-400")["status"], "dead")
        fake.put_override = None
        self.assertEqual(records.requeue_dead_letters(self.state), 1)
        result = self.drain(fake, at=T0 + 1)
        self.assertEqual(result["delivered"], 1)
        self.assertEqual(self.one("invoice", "INV-400")["status"], "delivered")

    def test_a_new_local_change_revives_a_dead_letter(self):
        fake = self.fake()
        fake.put_override = (422, {"error": "nope"})
        self.invoice("INV-REV")
        self.drain(fake)
        fake.put_override = None
        self.invoice("INV-REV", state=InvoiceState.PAID, day=2)
        self.assertEqual(self.one("invoice", "INV-REV")["status"], "pending")
        self.assertEqual(self.drain(fake)["delivered"], 1)

    def test_503_retries_with_exponential_backoff_then_delivers(self):
        fake = self.fake()
        fake.put_override = (503, {"error": "down"})
        self.invoice("INV-503")
        self.drain(fake, at=T0)
        row = self.one("invoice", "INV-503")
        self.assertEqual((row["status"], row["attempts"], row["next_attempt_at"], row["last_http_status"]), ("pending", 1, T0 + 60, 503))
        self.assertEqual(self.drain(fake, at=T0 + 30)["attempted"], 0, "not due yet")
        self.drain(fake, at=T0 + 61)
        self.assertEqual(self.one("invoice", "INV-503")["next_attempt_at"], T0 + 61 + 120)
        self.drain(fake, at=T0 + 61 + 121)
        self.assertEqual(self.one("invoice", "INV-503")["next_attempt_at"], T0 + 61 + 121 + 240)
        self.assertEqual(len(fake.puts), 3)
        fake.put_override = None
        result = self.drain(fake, at=T0 + 10_000)
        self.assertEqual(result["delivered"], 1)
        row = self.one("invoice", "INV-503")
        self.assertEqual((row["status"], row["attempts"], row["last_error"]), ("delivered", 0, ""))
        self.assertEqual(fake.put_versions("invoice", "INV-503"), [1, 1, 1, 1], "a retry resends the same version")

    def test_backoff_doubles_and_caps_at_one_hour(self):
        self.assertEqual([records.backoff_seconds(n) for n in range(1, 6)], [60, 120, 240, 480, 960])
        self.assertEqual(records.backoff_seconds(7), 3600)
        self.assertEqual(records.backoff_seconds(40), 3600)

    def test_auth_failures_and_unknown_statuses_retry(self):
        fake = self.fake()
        self.invoice("INV-AUTH")
        for index, status in enumerate((401, 403, 404, 429)):
            fake.put_override = (status, {"error": "x"})
            self.drain(fake, at=T0 + index * 100_000)
            row = self.one("invoice", "INV-AUTH")
            self.assertEqual((row["status"], row["last_http_status"]), ("pending", status), "HTTP {} must retry".format(status))

    def test_a_2xx_that_is_not_the_contract_answer_is_not_a_delivery(self):
        fake = self.fake()
        fake.put_override = (200, {"html": "captive portal"})
        self.invoice("INV-2XX")
        result = self.drain(fake)
        self.assertEqual((result["delivered"], result["retrying"]), (0, 1))
        self.assertEqual(self.one("invoice", "INV-2XX")["status"], "pending")

    def test_unreachable_company_os_keeps_the_queue_and_stops_early(self):
        dead_config = CompanyOSConfig(url="http://127.0.0.1:9", company_id="co", token="t")
        for number in range(6):
            self.invoice("INV-NET{}".format(number))
        result = records.drain_company_os_outbox(self.state, 50, config=dead_config, clock=lambda: T0, timeout=2)
        self.assertEqual((result["delivered"], result["retrying"], result["stopped_early"]), (0, 3, True))
        self.assertEqual(result["pending"], 6, "nothing was lost")
        self.assertEqual(sum(1 for row in self.outbox() if row["attempts"] == 1), 3, "the rest were left untouched, not penalised")
        fake = self.fake()
        self.assertEqual(self.drain(fake, at=T0 + 100_000)["delivered"], 6)

    def test_unconfigured_company_os_keeps_every_change_queued(self):
        row = self.obligation()
        self.invoice("INV-CFG")
        self.case("case-cfg")
        self.deal("deal-cfg")
        with patch("velora_mailops.company_os_approvals.load_config", side_effect=CompanyOSNotConfigured("missing url")):
            result = records.drain_company_os_outbox(self.state, 50)
            self.assertFalse(result["configured"])
            self.assertIn("missing url", result["reason"])
            self.assertEqual(result["attempted"], 0)
            self.assertEqual(records.outbox_status(self.state)["configured"], False)
        self.assertEqual({item["status"] for item in self.outbox()}, {"pending"})
        self.assertEqual({item["attempts"] for item in self.outbox()}, {0})
        pending = result["pending"]
        self.assertEqual(pending, len(self.outbox()))
        fake = self.fake()  # now it is configured: the same queue drains
        self.assertEqual(self.drain(fake)["delivered"], pending)
        self.assertIn(("obligation", row["obligation_id"]), fake.records)

    def test_local_writes_never_touch_the_network(self):
        with patch("velora_mailops.company_os_records.put_record", side_effect=AssertionError("network used")):
            self.obligation()
            self.invoice("INV-LOCAL")
            self.case("case-local")
            self.deal("deal-local")
        self.assertEqual(len(self.outbox()), 4)

    def test_drain_quietly_never_raises(self):
        with patch("velora_mailops.company_os_records.drain_company_os_outbox", side_effect=RuntimeError("disk full")):
            result = records.drain_quietly(self.state)
        self.assertIn("disk full", result["error"])

    def test_two_drainers_do_not_send_the_same_record_twice(self):
        fake = self.fake()
        self.invoice("INV-LEASE")
        self.assertTrue(records._claim(self.state, "invoice", "INV-LEASE", T0))
        self.assertEqual(self.drain(fake, at=T0 + 1)["attempted"], 0, "the other drainer holds the lease")
        self.assertEqual(self.drain(fake, at=T0 + records.LEASE_SECONDS + 1)["delivered"], 1, "an abandoned lease expires")


class BackfillTests(Base):
    def seed_existing(self):
        row = self.obligation()
        self.invoice("INV-B")
        self.case("case-b")
        self.deal("deal-b")
        # Rows that predate the outbox: forget what the triggers queued.
        with self.state.connect() as connection:
            connection.execute("DELETE FROM company_os_records")
        return row

    def test_backfill_enqueues_every_existing_record_once_and_is_idempotent(self):
        row = self.seed_existing()
        first = records.backfill_company_os_records(self.state)
        self.assertEqual(first["enqueued"], 4)
        self.assertEqual(first["enqueued_by_kind"], {"obligation": 1, "invoice": 1, "case": 1, "deal": 1})
        versions = {(item["kind"], item["external_ref"]): item["source_version"] for item in self.outbox()}
        self.assertEqual(set(versions.values()), {1})
        again = records.backfill_company_os_records(self.state)
        self.assertEqual((again["enqueued"], again["skipped"]), (0, 4), "re-running while queued must not churn versions")
        fake = self.fake()
        self.assertEqual(self.drain(fake)["delivered"], 4)
        after = records.backfill_company_os_records(self.state)
        self.assertEqual((after["enqueued"], after["skipped"]), (0, 4), "re-running after delivery must not churn versions")
        self.assertEqual({(item["kind"], item["external_ref"]): item["source_version"] for item in self.outbox()}, versions)
        self.assertEqual(len(fake.puts), 4)
        self.assertIn(("obligation", row["obligation_id"]), fake.records)

    def test_backfill_queues_only_records_whose_payload_differs_from_the_delivered_one(self):
        self.seed_existing()
        records.backfill_company_os_records(self.state)
        fake = self.fake()
        self.drain(fake)
        with self.state.connect() as connection:
            # Change a record behind the triggers' back (as a restore or a script would).
            connection.execute("DROP TRIGGER company_os_outbox_invoices_update")
            connection.execute("UPDATE invoices SET customer='Changed' WHERE invoice_key='INV-B'")
        result = records.backfill_company_os_records(self.state)
        self.assertEqual((result["enqueued"], result["enqueued_by_kind"]["invoice"]), (1, 1))
        self.assertEqual(self.one("invoice", "INV-B")["source_version"], 2)
        self.assertEqual(self.drain(fake, at=T0 + 1)["delivered"], 1)
        self.assertEqual(fake.records[("invoice", "INV-B")]["payload"]["customer"], "Changed")

    def test_backfill_does_not_requeue_a_dead_letter_for_the_same_payload(self):
        self.seed_existing()
        fake = self.fake()
        fake.put_override = (422, {"error": "bad"})
        records.backfill_company_os_records(self.state)
        self.drain(fake)
        self.assertEqual(records.outbox_status(self.state)["counts"]["dead"], 4)
        self.assertEqual(records.backfill_company_os_records(self.state)["enqueued"], 0)

    def test_backfill_works_before_company_os_is_configured(self):
        self.seed_existing()
        with patch("velora_mailops.company_os_approvals.load_config", side_effect=CompanyOSNotConfigured("nope")):
            self.assertEqual(records.backfill_company_os_records(self.state)["enqueued"], 4)
            self.assertEqual(records.drain_company_os_outbox(self.state)["pending"], 4)


class CommandTests(Base):
    def run_cli(self, *args):
        output = StringIO()
        with redirect_stdout(output):
            code = cli_main(["--db", self.db, "company-os-sync", *args])
        self.assertEqual(code, 0)
        return json.loads(output.getvalue())

    def test_company_os_sync_drains_and_status_lists_dead_letters(self):
        fake = self.fake()
        self.invoice("INV-OK")
        self.invoice("INV-BAD")
        fake.put_override = lambda kind, ref, body: (422, {"error": "rejected"}) if ref == "INV-BAD" else None
        result = self.run_cli("--limit", "10")
        self.assertEqual((result["drain"]["delivered"], result["drain"]["dead_lettered"]), (1, 1))
        status = self.run_cli("--status")
        self.assertEqual(status["counts"], {"pending": 0, "delivered": 1, "superseded": 0, "dead": 1})
        self.assertEqual([(item["external_ref"], item["last_http_status"]) for item in status["dead_letters"]], [("INV-BAD", 422)])
        self.assertTrue(status["configured"])

    def test_company_os_sync_respects_limit_and_backfill_flag(self):
        fake = self.fake()
        for number in range(3):
            self.invoice("INV-L{}".format(number))
        self.assertEqual(self.run_cli("--limit", "2")["drain"]["delivered"], 2)
        self.assertEqual(self.run_cli("--limit", "2")["drain"]["delivered"], 1)
        with self.state.connect() as connection:
            connection.execute("DELETE FROM company_os_records")
        result = self.run_cli("--backfill")
        self.assertEqual(result["backfill"]["enqueued"], 3)
        self.assertEqual(result["drain"]["delivered"], 3)
        self.assertEqual(self.run_cli("--backfill")["backfill"]["enqueued"], 0)
        self.assertEqual(len(fake.puts), 3 + 3)

    def test_status_reports_unconfigured_and_retrying_records(self):
        self.invoice("INV-ST")
        with patch("velora_mailops.company_os_approvals.load_config", side_effect=CompanyOSNotConfigured("run company-os-connect")):
            status = self.run_cli("--status")
            self.assertFalse(status["configured"])
            self.assertIn("company-os-connect", status["configuration_problem"])
            self.assertEqual(status["counts"]["pending"], 1)


class PeriodicPathTests(Base):
    def test_portable_sync_drains_even_when_the_mail_sync_fails(self):
        from velora_mailops import portable_sync

        paths = type("Paths", (), {"database": self.db})()
        with patch.object(portable_sync.AppPaths, "discover", return_value=paths), \
                patch.object(portable_sync, "_sync_once", side_effect=RuntimeError("provider down")), \
                patch.object(portable_sync, "drain_quietly") as drain:
            with self.assertRaises(RuntimeError):
                portable_sync.sync_once(Path(self.temp.name) / "config.json")
        drain.assert_called_once()

    def test_scheduled_sync_job_drains_the_outbox_without_depending_on_the_mail_sync(self):
        script = (Path(__file__).parents[1] / "scripts" / "run_mailops.sh").read_text()
        sync_branch = script.split("  sync)")[1].split(";;")[0]
        self.assertIn("company-os-sync", sync_branch)
        self.assertLess(sync_branch.index("graph-sync"), sync_branch.index("company-os-sync"))
        self.assertIn("|| sync_status=$?", sync_branch, "a failed mail sync must not skip the drain")


if __name__ == "__main__":
    unittest.main()
