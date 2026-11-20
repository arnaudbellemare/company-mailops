import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from velora_mailops.database import StateStore
from velora_mailops.sales import (
    SalesActivityInput,
    SalesDealInput,
    SalesOrganizationInput,
    SalesPersonInput,
    SalesRecordService,
    SalesStageInput,
)


class CanonicalSalesModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.db"
        self.state = StateStore(str(self.path))
        self.sales = SalesRecordService(self.state)

    def tearDown(self):
        self.temp.cleanup()

    def seed_relationship(self):
        person = self.sales.create_person(SalesPersonInput(
            "Sam Client", person_id="person-sam", preferred_language="fr",
            custom_fields={"territory": "montreal"},
            provenance={"source": "operator"},
        ))
        channel = self.sales.add_person_channel(
            person["person_id"], "email", "Sam@Example.com", primary=True,
            consent_status="granted", provenance={"message_id": "mail-1"},
        )
        organization = self.sales.create_organization(SalesOrganizationInput(
            "Acme Construction", organization_id="organization-acme",
            primary_domain="ACME.EXAMPLE", address={"city": "Montreal"},
        ))
        self.sales.link_person_organization(
            person["person_id"], organization["organization_id"], "buyer", True,
        )
        return person, channel, organization

    def seed_pipeline(self):
        return self.sales.create_pipeline(
            "Road sales",
            [
                SalesStageInput("New", "new", 0, 0.1, required_fields=("person_id",)),
                SalesStageInput("Qualified", "qualified", 1, 0.5),
                SalesStageInput("Won", "won", 2, 1.0, "won"),
            ],
            pipeline_id="pipeline-road-sales", default=True,
        )

    def test_schema_migration_is_versioned_and_all_sales_tables_exist(self):
        versions = self.state.schema_versions()
        self.assertEqual([(item["version"], item["name"]) for item in versions], [
            (1, "canonical-sales-model"),
            (2, "conversational-mcp-executions"),
            (3, "sales-sync-reconciliation"),
            (4, "document-workspace-attachments"),
            (5, "secure-document-evidence-review"),
            (6, "approval-first-call-operations"),
            (7, "operator-semantic-tag-overrides"),
            (8, "sender-display-names"),
            (9, "funding-opportunity-radar"),
            (10, "obligations-ledger"),
            (11, "monthly-verification-packs"),
            (12, "cursor-based-mail-sync"),
            (13, "reply-responsibility-state"),
            (14, "legacy-waiting-needs-review"),
            (15, "approval-expiry-and-crm-settlement"),
            (18, "invoice-evidence-and-handoffs"),
            (19, "dispatch-receipts"),
            (20, "maintenance-dispatch-episodes"),
        ])
        names = {
            item["name"] for item in self.state.rows(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'sales_%'"
            )
        }
        self.assertTrue({
            "sales_people", "sales_person_channels", "sales_organizations",
            "sales_organization_people", "sales_pipelines", "sales_stages",
            "sales_leads", "sales_deals", "sales_products", "sales_deal_products",
            "sales_activities", "sales_communications", "sales_documents",
            "sales_projects", "sales_external_refs", "sales_provenance",
            "sales_sync_cursors", "sales_sync_operations", "sales_sync_conflicts",
            "sales_sync_tombstones",
        }.issubset(names))

    def test_phone_channel_keeps_its_crm_display_value(self):
        person = self.sales.create_person(SalesPersonInput("Phone Client"))
        channel = self.sales.add_person_channel(
            person["person_id"], "phone", "514 555 1234", primary=True,
        )
        self.assertEqual(channel["value"], "514 555 1234")
        self.assertEqual(channel["normalized_value"], "5145551234")

    def test_round_trip_relationship_pipeline_deal_activity_and_provider_ref(self):
        person, channel, organization = self.seed_relationship()
        pipeline = self.seed_pipeline()
        lead = self.sales.create_lead(
            "Acme renovation inquiry", lead_id="lead-acme", person_id=person["person_id"],
            organization_id=organization["organization_id"], owner_id="sales-a",
            source_name="outlook", score=82, expected_value_minor=2500000,
            custom_fields={"site_visit_required": True},
        )
        deal = self.sales.create_deal(SalesDealInput(
            "Acme renovation", "pipeline-road-sales", "qualified",
            deal_id="deal-acme", person_id=person["person_id"],
            organization_id=organization["organization_id"], owner_id="sales-a",
            value_minor=2500000, expected_close_at="2026-08-30T17:00:00+00:00",
            source_case_key="case-acme", provenance={"lead_id": lead["lead_id"]},
        ))
        activity = self.sales.create_activity(SalesActivityInput(
            "visit", "Visit Acme site", activity_id="activity-site-visit",
            person_id=person["person_id"], organization_id=organization["organization_id"],
            lead_id=lead["lead_id"], deal_id=deal["deal_id"],
            due_at="2026-07-20T14:00:00+00:00", bead_id="gvmail-followup-1",
            metadata={"captured_from": "mobile"},
        ))
        communication = self.sales.record_communication(
            "email", "inbound", "2026-07-18T12:00:00+00:00",
            communication_id="communication-mail-1", subject="Site visit",
            body_summary="Please come Tuesday", person_id=person["person_id"],
            organization_id=organization["organization_id"], lead_id=lead["lead_id"],
            deal_id=deal["deal_id"], external_message_id="graph-message-1",
            thread_id="graph-thread-1", consent_state="not_required",
        )
        reference = self.sales.set_external_ref(
            "pipedrive", "deal", deal["deal_id"], "pd-deal-42",
            remote_version="7", payload_hash="abc123",
        )
        provenance = self.sales.record_provenance(
            "deal", deal["deal_id"], "observed", "outlook", "graph-message-1",
            {"field": "expected_close_at"}, "2026-07-18T12:00:00+00:00",
        )

        self.assertEqual(channel["normalized_value"], "sam@example.com")
        self.assertEqual(organization["primary_domain"], "acme.example")
        self.assertEqual([item["stage_id"] for item in pipeline["stages"]], [
            "new", "qualified", "won",
        ])
        self.assertEqual(deal["probability"], 0.5)
        self.assertEqual(json.loads(lead["custom_fields_json"])["site_visit_required"], True)
        self.assertEqual(activity["bead_id"], "gvmail-followup-1")
        self.assertEqual(communication["external_message_id"], "graph-message-1")
        self.assertEqual(reference["external_id"], "pd-deal-42")
        self.assertEqual(provenance["source_id"], "graph-message-1")
        self.assertEqual(self.sales.list_deals(owner_id="sales-a")[0]["deal_id"], "deal-acme")

    def test_normal_connections_enforce_cross_tenant_foreign_keys(self):
        timestamp = "2026-07-18T00:00:00+00:00"
        with self.state.connect() as connection:
            connection.execute(
                """INSERT INTO companies(
                company_id,display_name,primary_mailbox,default_language,timezone,
                memory_provider,data_region,status,settings_json,created_at,updated_at)
                VALUES('other-company','Other','other@example.com','en','UTC','local','local',
                'active','{}',?,?)""",
                (timestamp, timestamp),
            )
        other = SalesRecordService(self.state, "other-company")
        other.create_pipeline(
            "Other pipeline", [SalesStageInput("New", "new", 0, 0.1)],
            pipeline_id="other-pipeline",
        )
        self.sales.create_person(SalesPersonInput("Tenant A", person_id="person-tenant-a"))

        with self.assertRaises(sqlite3.IntegrityError):
            with self.state.connect() as connection:
                connection.execute(
                    """INSERT INTO sales_deals(
                    company_id,deal_id,title,person_id,pipeline_id,stage_id,status,currency,
                    custom_fields_json,provenance_json,created_at,updated_at)
                    VALUES('other-company','cross-tenant','Forbidden','person-tenant-a',
                    'other-pipeline','new','open','CAD','{}','{}',?,?)""",
                    (timestamp, timestamp),
                )

    def test_constraints_reject_invalid_probability_and_duplicate_external_mapping(self):
        person, _, organization = self.seed_relationship()
        self.seed_pipeline()
        with self.assertRaises(sqlite3.IntegrityError):
            self.sales.create_deal(SalesDealInput(
                "Impossible", "pipeline-road-sales", "new",
                person_id=person["person_id"], organization_id=organization["organization_id"],
                probability=1.2,
            ))
        deal = self.sales.create_deal(SalesDealInput(
            "Valid", "pipeline-road-sales", "new", deal_id="deal-valid",
        ))
        other = self.sales.create_deal(SalesDealInput(
            "Other", "pipeline-road-sales", "new", deal_id="deal-other",
        ))
        self.sales.set_external_ref("pipedrive", "deal", deal["deal_id"], "external-1")
        with self.assertRaises(ValueError):
            self.sales.set_external_ref("pipedrive", "deal", other["deal_id"], "external-1")

    def test_applied_migration_checksum_is_verified(self):
        with self.state.connect() as connection:
            connection.execute(
                "UPDATE schema_migrations SET checksum='tampered' WHERE version=1"
            )
        with self.assertRaises(RuntimeError):
            StateStore(str(self.path))


class LegacyUpgradeTests(unittest.TestCase):
    def test_existing_client_journey_survives_sales_schema_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.db"
            connection = sqlite3.connect(str(path))
            connection.executescript(
                """
                CREATE TABLE companies (
                    company_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,
                    primary_mailbox TEXT NOT NULL, default_language TEXT NOT NULL DEFAULT 'en',
                    timezone TEXT NOT NULL DEFAULT 'UTC', memory_provider TEXT NOT NULL DEFAULT 'loci',
                    data_region TEXT NOT NULL DEFAULT 'local', status TEXT NOT NULL DEFAULT 'active',
                    settings_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE client_journeys (
                    journey_id TEXT PRIMARY KEY, company_id TEXT NOT NULL, integration_id TEXT NOT NULL,
                    external_client_ref TEXT NOT NULL, display_name TEXT NOT NULL, pipeline_id TEXT NOT NULL,
                    stage_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active', owner TEXT NOT NULL,
                    source_case_key TEXT NOT NULL, next_action TEXT NOT NULL, next_action_due_at TEXT,
                    last_contact_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE(company_id,integration_id,external_client_ref,pipeline_id)
                );
                INSERT INTO companies VALUES(
                    'gestion-velora','Gestion Velora','info@gestionvelora.com','fr',
                    'America/Toronto','loci','local','active','{}','before','before'
                );
                INSERT INTO client_journeys VALUES(
                    'journey-existing','gestion-velora','crm','contact-1','Existing client',
                    'sales','qualified','active','','','','',NULL,'before','before'
                );
                """
            )
            connection.commit()
            connection.close()

            state = StateStore(str(path))
            journey = state.rows(
                "SELECT * FROM client_journeys WHERE journey_id='journey-existing'"
            )[0]
            self.assertEqual(journey["stage_id"], "qualified")
            self.assertEqual(state.schema_versions()[0]["name"], "canonical-sales-model")
            self.assertTrue(state.rows(
                "SELECT name FROM sqlite_master WHERE name='sales_deals'"
            ))


if __name__ == "__main__":
    unittest.main()
