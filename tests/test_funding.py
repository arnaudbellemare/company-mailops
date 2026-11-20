import csv
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from velora_mailops.autopilots import AUTOPILOTS, AutopilotService
from velora_mailops.cli import main as cli_main
from velora_mailops.database import StateStore
from velora_mailops.funding import (
    CATEGORIES,
    SOURCE_CATALOG,
    FundingRadar,
    format_answer_text,
    infer_question_categories,
    parse_french_dates,
    score_opportunity,
)
from velora_mailops.sales_mcp import SalesMCPServer


FIXTURES = Path(__file__).parent / "fixtures" / "funding"
NOW = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)

SEAO_PACKAGE = "https://www.donneesquebec.ca/recherche/api/3/action/package_show?id=systeme-electronique-dappel-doffres-seao"
CANADABUYS = "https://canadabuys.canada.ca/opendata/pub/newTenderNotice-nouvelAvisAppelOffres.csv"
QC_PRESSE = "https://www.quebec.ca/fil-de-presse.rss"
GC_ISED = "https://api.io.canada.ca/io-server/gc/news/fr/v2?dept=departmentofindustry&sort=publishedDate&orderBy=desc&pick=40&format=atom&atomtitle=ISDE"
QC_LIST = "https://www.quebec.ca/entreprises-et-travailleurs-autonomes/liste-partielle-aide-financiere"
IQ_PROGRAMMES = "https://www.investquebec.com/fr/financement/programmes-gouvernementaux"
PME_EVENTS = "https://pmemtl.com/evenements"
CSBFP = "https://ised-isde.canada.ca/site/programme-financement-petites-entreprises-canada/fr"

DEFAULTS = Path(__file__).parents[1] / "velora_mailops" / "defaults" / "funding-profile.json"
TEST_CATALOG = [item for item in SOURCE_CATALOG if item["id"] in (
    "seao-open-data", "canadabuys-new-tenders", "quebec-fil-de-presse", "gc-news-ised", "quebec-aide-financiere",
    "investissement-quebec-programmes", "pme-mtl-evenements", "ised-csbfp", "innovation-canada-benefits-finder",
)]


class FakeFetcher:
    """Serves fixture bytes for known URLs; anything else is a 404."""

    def __init__(self):
        self.pages = {
            SEAO_PACKAGE: FIXTURES / "seao_package.json",
            "https://example.test/hebdo_latest.json": FIXTURES / "seao_hebdo.json",
            CANADABUYS: FIXTURES / "canadabuys.csv",
            QC_PRESSE: FIXTURES / "quebec_presse.rss",
            GC_ISED: FIXTURES / "gc_news.atom",
            QC_LIST: FIXTURES / "quebec_list.html",
            IQ_PROGRAMMES: FIXTURES / "iq_programmes.html",
            PME_EVENTS: FIXTURES / "pmemtl_events.html",
            CSBFP: FIXTURES / "watch_v1.html",
        }
        self.calls = []

    def __call__(self, url, timeout):
        self.calls.append(url)
        path = self.pages.get(url)
        if path is None and url.startswith("https://canadabuys.canada.ca/fr/opportunites-dapprovisionnement/avis-dappel-doffres/"):
            return {"status": 200, "content_type": "text/html", "body": b"notice", "url": url, "error": ""}
        if path is None:
            return {"status": 404, "content_type": "text/html", "body": b"", "url": url, "error": "HTTP 404"}
        return {"status": 200, "content_type": "text/plain", "body": path.read_bytes(), "url": url, "error": ""}


class RadarBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.temp.name) / "radar.db")
        self.state = StateStore(self.db)
        self.fetcher = FakeFetcher()
        self.radar = FundingRadar(self.state, fetcher=self.fetcher, catalog=TEST_CATALOG)

    def tearDown(self):
        self.temp.cleanup()

    def titles(self, **kwargs):
        return [item["title"] for item in self.radar.opportunities(**kwargs)]


class SchemaAndSeedTest(RadarBase):
    def test_migration_nine_is_applied_and_sources_seeded(self):
        versions = [row["version"] for row in self.state.schema_versions()]
        self.assertIn(9, versions)
        ids = {row["source_id"] for row in self.radar.sources()}
        self.assertEqual(ids, {item["id"] for item in TEST_CATALOG})
        reference = [row for row in self.radar.sources() if row["source_id"] == "innovation-canada-benefits-finder"][0]
        self.assertFalse(reference["automatic"])

    def test_default_profile_describes_property_management_and_reports_gaps(self):
        profile = self.radar.profile()
        self.assertIn("copropriete", " ".join(profile["sector_keywords"]))
        self.assertEqual(profile["region"]["province"], "QC")
        self.assertIn("ownership.women_owned", self.radar.profile_gaps(profile))

    def test_profile_update_merges_nested_facts_and_is_audited(self):
        updated = self.radar.update_profile({"ownership": {"women_owned": False}, "founded_year": 2024}, "Arnaud")
        self.assertEqual(updated["ownership"]["women_owned"], False)
        self.assertTrue(updated["ownership"]["founder_led"])
        self.assertEqual(updated["founded_year"], 2024)
        self.assertNotIn("founded_year", self.radar.profile_gaps(updated))
        audit = self.state.rows("SELECT action FROM audit_events WHERE action='funding.profile.update'")
        self.assertEqual(len(audit), 1)
        with self.assertRaises(ValueError):
            self.radar.update_profile({"stage": "growth"}, "")

    def test_shipped_profile_tuning_reaches_untouched_tenants_only(self):
        with self.state.connect(immediate=True) as connection:
            connection.execute("UPDATE funding_profiles SET profile_json='{\"legal_name\": \"old\"}' WHERE company_id=?", ("gestion-velora",))
        FundingRadar(self.state, fetcher=self.fetcher, catalog=TEST_CATALOG)
        self.assertNotEqual(self.radar.profile()["legal_name"], "old")
        self.radar.update_profile({"legal_name": "Edited by hand"}, "Arnaud")
        FundingRadar(self.state, fetcher=self.fetcher, catalog=TEST_CATALOG)
        self.assertEqual(self.radar.profile()["legal_name"], "Edited by hand")

    def test_every_catalog_source_is_well_formed(self):
        seen = set()
        for source in SOURCE_CATALOG:
            self.assertNotIn(source["id"], seen)
            seen.add(source["id"])
            self.assertTrue(source["url"].startswith("https://"))
            self.assertIn(source["category"], CATEGORIES)


class ScanTest(RadarBase):
    def test_scan_reads_every_kind_and_keeps_only_relevant_tenders(self):
        report = self.radar.scan(now=NOW)
        by_id = {item["id"]: item for item in report["sources"]}
        self.assertEqual(by_id["seao-open-data"]["status"], "ok")
        self.assertEqual(by_id["seao-open-data"]["items"], 2)  # active open tenders only; the completed contract is skipped
        self.assertEqual(by_id["canadabuys-new-tenders"]["items"], 2)  # the closed notice is skipped
        self.assertFalse(report["network_writes"])
        self.assertIn("https://example.test/hebdo_latest.json", self.fetcher.calls)  # newest weekly file chosen
        self.assertNotIn("https://example.test/mensuel.json", self.fetcher.calls)
        tenders = self.titles(categories=["tender"])
        self.assertTrue(any("gestion immobili" in title.lower() for title in tenders))
        self.assertTrue(any("copropriété" in title.lower() or "immeubles fédéraux" in title for title in tenders))
        self.assertFalse(any("Calgary" in title for title in tenders))
        self.assertFalse(any("Déneigement" in title for title in tenders))

    def test_feeds_keep_only_funding_announcements(self):
        self.radar.scan(["quebec-fil-de-presse", "gc-news-ised"], now=NOW)
        news = self.titles(categories=["news"])
        self.assertEqual(len(news), 2)
        self.assertTrue(any("transformation numérique" in title for title in news))
        self.assertFalse(any("Pont de Québec" in title for title in news))
        self.assertFalse(any("Tribunal" in title for title in news))

    def test_html_lists_extract_titles_dates_and_skip_scripts(self):
        self.radar.scan(["quebec-aide-financiere", "investissement-quebec-programmes", "pme-mtl-evenements"], now=NOW)
        programs = self.radar.opportunities(categories=["program"], include_reviewed=True)
        titles = [item["title"] for item in programs]
        self.assertIn("Appui aux projets de développement économique", titles)
        self.assertIn("Programme d’immobilisation en entrepreneuriat collectif", titles)
        self.assertNotIn("ignored", titles)
        self.assertNotIn("Programmes gouvernementaux", titles)  # the listing page itself is not an item
        self.assertEqual(sum(1 for title in titles if title == "Appui aux projets de développement économique"), 1)
        essor = [item for item in programs if "résilience" in item["title"]][0]
        self.assertEqual(essor["published_at"][:10], "2026-07-07")
        self.assertEqual(essor["provider"], "Investissement Québec")
        events = self.radar.opportunities(categories=["event"])
        self.assertEqual([item["title"][:10] for item in events], ["Rentrée IA"])
        self.assertEqual(events[0]["starts_at"][:10], "2026-09-16")

    def test_rescan_updates_in_place_and_keeps_review_state(self):
        self.radar.scan(now=NOW)
        first = self.radar.opportunities(categories=["tender"])
        target = first[0]
        self.radar.review(target["opportunity_id"], "interested", "prepare bid", "Arnaud")
        report = self.radar.scan(now=NOW)
        self.assertEqual(report["new_opportunities"], 0)
        again = self.radar.opportunity(target["opportunity_id"])
        self.assertEqual(again["review_status"], "interested")
        self.assertEqual(again["reviewed_by"], "Arnaud")
        self.assertEqual(len(self.radar.opportunities(categories=["tender"])), len(first))

    def test_confirmed_canadabuys_dead_link_is_quarantined_without_changing_review(self):
        live_notice = "https://canadabuys.canada.ca/fr/opportunites-dapprovisionnement/avis-dappel-doffres/cb-live-1"

        class LinkChangingFetcher(FakeFetcher):
            def __init__(self):
                super().__init__()
                self.dead = False

            def __call__(self, url, timeout):
                if url == CANADABUYS:
                    response = super().__call__(url, timeout)
                    reader = csv.DictReader(StringIO(response["body"].decode("utf-8")))
                    rows = list(reader)
                    rows[0]["noticeURL-URLavis-fra"] = live_notice
                    output = StringIO()
                    writer = csv.DictWriter(output, fieldnames=reader.fieldnames)
                    writer.writeheader()
                    writer.writerows(rows)
                    response["body"] = output.getvalue().encode("utf-8")
                    return response
                if url == live_notice and self.dead:
                    return {"status": 404, "content_type": "text/html", "body": b"", "url": url, "error": "HTTP 404"}
                if url == live_notice:
                    return {"status": 200, "content_type": "text/html", "body": b"notice", "url": url, "error": ""}
                return super().__call__(url, timeout)

        fetcher = LinkChangingFetcher()
        radar = FundingRadar(self.state, fetcher=fetcher, catalog=TEST_CATALOG)
        radar.scan(now=NOW)
        target = radar.ask(category="tender", now=NOW)["results"][0]
        radar.review(target["opportunity_id"], "interested", "check documents", "Arnaud")
        fetcher.dead = True
        report = radar.scan(now=NOW)
        canada_report = next(item for item in report["sources"] if item["id"] == "canadabuys-new-tenders")
        self.assertEqual(canada_report["dead_links"][0]["url"], live_notice)
        item = radar.opportunity(target["opportunity_id"])
        self.assertEqual(item["status"], "unavailable")
        self.assertEqual(item["review_status"], "interested")

    def test_watch_pages_detect_changes_and_failures_are_isolated(self):
        self.radar.scan(["ised-csbfp"], now=NOW)
        source = [row for row in self.radar.sources() if row["source_id"] == "ised-csbfp"][0]
        self.assertTrue(source["last_content_hash"])
        self.assertFalse(source["last_changed_at"])
        self.fetcher.pages[CSBFP] = FIXTURES / "watch_v2.html"
        report = self.radar.scan(["ised-csbfp"], now=NOW)
        self.assertTrue(report["sources"][0]["changed"])
        source = [row for row in self.radar.sources() if row["source_id"] == "ised-csbfp"][0]
        self.assertTrue(source["last_changed_at"])
        del self.fetcher.pages[CSBFP]
        for _ in range(3):
            report = self.radar.scan(["ised-csbfp"], now=NOW)
        self.assertEqual(report["sources"][0]["status"], "error")
        source = [row for row in self.radar.sources() if row["source_id"] == "ised-csbfp"][0]
        self.assertEqual(source["failure_count"], 3)
        self.assertEqual(source["last_error"], "HTTP 404")

    def test_disabled_sources_are_skipped_unless_named(self):
        self.radar.set_source_enabled("quebec-fil-de-presse", False, "Arnaud")
        report = self.radar.scan(now=NOW)
        self.assertNotIn("quebec-fil-de-presse", [item["id"] for item in report["sources"]])
        report = self.radar.scan(["quebec-fil-de-presse"], now=NOW)
        self.assertEqual(report["sources"][0]["id"], "quebec-fil-de-presse")


class ScoringTest(unittest.TestCase):
    def setUp(self):
        self.profile = json.loads((Path(__file__).parents[1] / "velora_mailops" / "defaults" / "funding-profile.json").read_text())

    def test_property_management_in_quebec_outranks_roads_in_alberta(self):
        good = {"category": "tender", "title": "Services de gestion immobilière pour copropriétés", "summary": "", "region": "Montréal",
                "tags": ["unspsc:80161601"], "deadline_at": "2026-09-30T14:00:00", "published_at": "2026-09-01"}
        bad = {"category": "tender", "title": "Resurfaçage d’asphalte", "summary": "Pavage", "region": "Alberta", "tags": ["unspsc:72141100"],
               "deadline_at": "2026-10-15T14:00:00", "published_at": "2026-09-01"}
        good_score, good_reasons, _ = score_opportunity(good, self.profile, NOW)
        bad_score, bad_reasons, _ = score_opportunity(bad, self.profile, NOW)
        self.assertGreater(good_score, 80)
        self.assertLess(bad_score, 20)
        self.assertTrue(any("core sector" in reason for reason in good_reasons))
        self.assertTrue(any("another province" in reason for reason in bad_reasons))

    def test_out_of_region_place_in_title_is_penalised_unless_quebec_is_explicit(self):
        ontario = {"category": "tender", "title": "Gestion des propriétés et des locataires – Ontario", "summary": "", "region": "Canada", "tags": []}
        quebec = {"category": "tender", "title": "Gestion des propriétés et des locataires Québec", "summary": "", "region": "Canada", "tags": []}
        self.assertLess(score_opportunity(ontario, self.profile, NOW)[0], score_opportunity(quebec, self.profile, NOW)[0])

    def test_passed_deadline_expires_and_zeroes(self):
        item = {"category": "grant", "title": "Subvention PME numérique", "summary": "", "region": "", "tags": [], "deadline_at": "2026-08-01"}
        score, _, status = score_opportunity(item, self.profile, NOW)
        self.assertEqual((score, status), (0.0, "expired"))

    def test_question_terms_boost_and_categories_are_inferred(self):
        item = {"category": "program", "title": "Fonds innovation, productivité et développement durable", "summary": "", "region": "", "tags": []}
        base = score_opportunity(item, self.profile, NOW)[0]
        boosted = score_opportunity(item, self.profile, NOW, ["productivite"])[0]
        self.assertGreater(boosted, base)
        self.assertEqual(infer_question_categories("Any appel d'offres for gestion immobilière?"), ["tender"])
        self.assertEqual(infer_question_categories("événements PME MTL"), ["event"])
        self.assertEqual(infer_question_categories("latest funding for our company"), [])

    def test_french_date_ranges(self):
        start, end = parse_french_dates("Exportation 22 au 26 septembre 2026 Mission commerciale")
        self.assertEqual((start.date().isoformat(), end.date().isoformat()), ("2026-09-22", "2026-09-26"))
        start, end = parse_french_dates("Mis à jour le 1er septembre 2026")
        self.assertEqual(start.date().isoformat(), "2026-09-01")
        start, _ = parse_french_dates("Atelier 16 sept.", 2026)
        self.assertEqual(start.date().isoformat(), "2026-09-16")
        self.assertEqual(parse_french_dates("no date here"), (None, None))


class AskAndAlertTest(RadarBase):
    def setUp(self):
        super().setUp()
        self.radar.scan(now=NOW)

    def test_ask_answers_with_evidence_freshness_and_manual_sources(self):
        answer = self.radar.ask("appels d'offres gestion immobilière Montréal", now=NOW)
        self.assertEqual(answer["categories"], ["tender"])
        self.assertTrue(answer["results"])
        top = answer["results"][0]
        self.assertIn("gestion immobili", top["title"].lower())
        self.assertTrue(top["url"].startswith("https://"))
        self.assertTrue(top["question_reasons"])
        self.assertTrue(top["next_steps"])
        self.assertEqual(answer["stale_sources"], [])
        self.assertIn("innovation-canada-benefits-finder", [item["id"] for item in answer["manual_sources"]])
        self.assertIn("ownership.women_owned", answer["profile_gaps"])
        text = format_answer_text(answer)
        self.assertIn("TENDER", text)
        self.assertIn("No application", text)

    def test_ask_without_category_returns_highlights_per_category(self):
        answer = self.radar.ask("latest funding available", now=NOW)
        self.assertTrue(set(answer["highlights_by_category"]) >= {"tender", "program"})
        self.assertIn("Best per category", format_answer_text(answer))

    def test_dismissed_items_disappear_unless_requested(self):
        target = self.radar.ask(category="tender", now=NOW)["results"][0]
        self.radar.review(target["opportunity_id"], "dismissed", "not our size", "Arnaud")
        ids = [item["opportunity_id"] for item in self.radar.ask(category="tender", now=NOW)["results"]]
        self.assertNotIn(target["opportunity_id"], ids)
        ids = [item["opportunity_id"] for item in self.radar.ask(category="tender", include_reviewed=True, now=NOW)["results"]]
        self.assertIn(target["opportunity_id"], ids)
        with self.assertRaises(ValueError):
            self.radar.review(target["opportunity_id"], "applied", "", "")
        with self.assertRaises(ValueError):
            self.radar.review(target["opportunity_id"], "won", "", "Arnaud")

    def test_stale_sources_are_reported(self):
        answer = self.radar.ask(now=NOW.replace(day=6))
        self.assertIn("seao-open-data", answer["stale_sources"])

    def test_funding_radar_autopilot_raises_review_only_alerts_once(self):
        definition = [item for item in AUTOPILOTS if item["id"] == "funding-radar"]
        self.assertEqual(len(definition), 1)
        service = AutopilotService(self.state)
        first = service.run(now=NOW, force=True)
        check = [item for item in first["checks"] if item["id"] == "funding-radar"][0]
        self.assertEqual(check["status"], "ok")
        self.assertGreater(check["created_alerts"], 0)
        second = service.run(now=NOW, force=True)
        self.assertEqual([item for item in second["checks"] if item["id"] == "funding-radar"][0]["created_alerts"], 0)
        alerts = self.state.rows("SELECT title,detail,severity FROM autopilot_alerts WHERE autopilot_id='funding-radar'")
        self.assertTrue(all(alert["title"].startswith("Funding radar:") for alert in alerts))
        self.assertTrue(all("nothing has been submitted" in alert["detail"] for alert in alerts))
        self.assertFalse(first["outlook_writes"])

    def test_workspace_payload_for_the_dashboard(self):
        payload = self.radar.workspace(now=NOW)
        self.assertGreater(payload["counts"]["all"], 0)
        self.assertEqual(payload["counts"]["new"], payload["counts"]["all"])
        self.assertTrue(payload["last_scan_at"])
        self.assertIn("review_statuses", payload)


class SurfacesTest(RadarBase):
    def setUp(self):
        super().setUp()
        # Surface calls use the system clock, while these provider fixtures have
        # fixed 2026-09 deadlines. Freeze only these surface tests to fixture time.
        class FixtureDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return NOW if tz is not None else NOW.replace(tzinfo=None)
        clock = patch('velora_mailops.funding.datetime', FixtureDateTime)
        clock.start()
        self.addCleanup(clock.stop)

    def test_cli_ask_prints_text_and_review_records_decision(self):
        self.radar.scan(now=NOW)
        buffer = StringIO()
        with redirect_stdout(buffer):
            code = cli_main(["--db", self.db, "funding-ask", "--question", "appel d'offres gestion immobilière", "--format", "text"])
        self.assertEqual(code, 0)
        self.assertIn("TENDER", buffer.getvalue())
        target = self.radar.ask(category="tender", now=NOW)["results"][0]
        buffer = StringIO()
        with redirect_stdout(buffer):
            code = cli_main(["--db", self.db, "funding-review", "--id", target["opportunity_id"], "--status", "applied", "--by", "Arnaud"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buffer.getvalue())["review_status"], "applied")
        buffer = StringIO()
        with redirect_stdout(buffer):
            code = cli_main(["--db", self.db, "funding-sources", "--format", "text"])
        self.assertEqual(code, 0)
        self.assertIn("seao-open-data", buffer.getvalue())

    def test_mcp_exposes_read_only_ask_and_writes_need_an_operator(self):
        self.radar.scan(now=NOW)
        server = SalesMCPServer(self.state, crm_manifest=str(Path(self.temp.name) / "crm.json"))
        tools = {tool["name"]: tool for tool in server.tools()}
        self.assertTrue(tools["funding_ask"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["funding_review_set"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["funding_scan_run"]["annotations"]["openWorldHint"])
        result = server.call_tool("funding_ask", {"question": "appels d'offres gestion immobilière", "limit": 3})
        self.assertFalse(result["isError"])
        self.assertEqual(len(result["structuredContent"]["results"]), 2)  # both relevant fixture tenders, nothing else
        sources = server.call_tool("funding_sources_get", {})["structuredContent"]
        self.assertIn("profile_gaps", sources)
        target = result["structuredContent"]["results"][0]["opportunity_id"]
        reviewed = server.call_tool("funding_review_set", {"opportunity_id": target, "status": "interested", "by": "Arnaud"})
        self.assertEqual(reviewed["structuredContent"]["review_status"], "interested")
        resource = server.read_resource("mailops://funding/latest")
        self.assertIn("results", json.loads(resource["contents"][0]["text"]))


if __name__ == "__main__":
    unittest.main()


class ExpandedSourcesTest(unittest.TestCase):
    """Sources added after the coverage review: MERX sample, RGCQ, DEC by author."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = StateStore(str(Path(self.temp.name) / "s.db"))

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def source(source_id):
        return dict(next(item for item in SOURCE_CATALOG if item["id"] == source_id))

    def test_merx_sample_rows_carry_closing_date_and_province(self):
        from velora_mailops.funding import parse_html_links
        items = parse_html_links((FIXTURES / "merx.html").read_text(), self.source("merx-open-bids"),
                                 "https://www.merx.com/public/solicitations/open", NOW)
        titles = {item["title"][:30]: item for item in items}
        self.assertEqual(len(items), 2)  # the January bid is closed and dropped
        montreal = next(item for item in items if "Entretien" in item["title"])
        self.assertEqual(montreal["region"], "Québec")
        self.assertTrue(montreal["deadline_at"].startswith("2026-09-22"))
        manitoba = next(item for item in items if "IT Services" in item["title"])
        self.assertEqual(manitoba["region"], "Manitoba")
        score, reasons, _ = score_opportunity(montreal, json.loads(DEFAULTS.read_text()), NOW)
        other, _, _ = score_opportunity(manitoba, json.loads(DEFAULTS.read_text()), NOW)
        self.assertGreater(score, other)
        self.assertTrue(any("another province" in reason for reason in score_opportunity(manitoba, json.loads(DEFAULTS.read_text()), NOW)[1]))

    def test_rgcq_slug_dates_become_event_dates_and_past_events_drop(self):
        from velora_mailops.funding import parse_html_links
        items = parse_html_links((FIXTURES / "rgcq.html").read_text(), self.source("rgcq-activites"), "https://rgcq.org/activites-et-formations", NOW)
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["starts_at"].startswith("2026-10-20"))
        self.assertTrue(items[0]["deadline_at"].startswith("2026-10-20"))

    def test_dec_feed_is_filtered_by_author(self):
        from velora_mailops.funding import parse_feed
        items = parse_feed((FIXTURES / "gc_all.atom").read_text(), self.source("gc-news-dec"), NOW)
        self.assertEqual([item["provider"] for item in items], ["Développement économique Canada pour les régions du Québec"])

    def test_answers_report_coverage_and_blind_spots(self):
        from velora_mailops.funding import BLIND_SPOTS
        radar = FundingRadar(self.state, fetcher=FakeFetcher(), catalog=TEST_CATALOG)
        radar.scan(now=NOW)
        answer = radar.ask(now=NOW)
        self.assertEqual(answer["blind_spots"], BLIND_SPOTS)
        self.assertEqual(answer["coverage"]["tender"]["level"], "moderate")
        self.assertIn("Blind spot", format_answer_text(answer))
        self.assertIn("coverage", radar.workspace(now=NOW))

    def test_catalog_kinds_match_what_the_sites_serve(self):
        kinds = {item["id"]: item["kind"] for item in SOURCE_CATALOG}
        for source_id in ("revenu-quebec-credits", "bdc", "evol", "fonds-ftq", "hydro-quebec-efficacite", "energir-efficacite",
                          "rgcq-activites", "corpiq-evenements", "ccmm-evenements", "merx-open-bids", "quebec-embauche-aide"):
            self.assertEqual(kinds[source_id], "html_links", source_id)
        for source_id in ("boma-quebec", "biddingo", "bonfire", "ariba-discovery", "innovation-canada-benefits-finder", "canada-grants-hub", "dec-quebec"):
            self.assertEqual(kinds[source_id], "reference", source_id)


class FetchFallbackTest(unittest.TestCase):
    def test_a_403_is_retried_once_through_curl(self):
        from unittest import mock
        from velora_mailops import funding
        denied = {"status": 403, "content_type": "", "body": b"", "url": "https://x.test/", "error": "HTTP 403"}
        served = {"status": 200, "content_type": "text/html", "body": b"<html>ok</html>", "url": "https://x.test/", "error": ""}
        with mock.patch.object(funding, "_urllib_fetch", return_value=denied) as urllib_fetch, \
                mock.patch.object(funding, "curl_fetch", return_value=served) as curl:
            result = funding.http_fetch("https://x.test/")
        self.assertEqual((result["status"], result["via"]), (200, "curl"))
        self.assertEqual((urllib_fetch.call_count, curl.call_count), (1, 1))
        with mock.patch.object(funding, "_urllib_fetch", return_value=dict(denied, status=404)), \
                mock.patch.object(funding, "curl_fetch") as curl:
            self.assertEqual(funding.http_fetch("https://x.test/")["status"], 404)
        curl.assert_not_called()
