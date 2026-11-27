"""Contract tests for the local business lead finder (written before the build, 2026-11-16).

Modules under test: places_source (Places API (New) Text Search with a hard free-tier request cap),
gosom_import (CSV from a self-run gosom/google-maps-scraper), site_email (emails only where printed on
the business's own website), local_scoring (per-niche pain scoring) and local_finder (daily top 10 per
niche). Rating fields are added to lead_schema.make_lead. No test touches the network: the Places
transport and the page fetch are injected, and fixtures live in fixtures/local/ (synthetic responses in
the documented Places API (New) shape; see make_local_fixtures.py).
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import gosom_import  # noqa: E402
import lead_schema as ls  # noqa: E402
import local_finder  # noqa: E402
import local_scoring  # noqa: E402
import pipeline  # noqa: E402
import places_source as ps  # noqa: E402
import site_email  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures" / "local"
NOW = datetime(2026, 11, 16, 1, 0, tzinfo=UTC)
CHERAS = ps.Area("Cheras", 3.0790, 101.7330, 6000)
TEST_KEY = "placeholder-not-a-real-key"


def fixture_pages():
    return local_finder.offline_page_fetch(FIX / "pages.json")


def raw_place(**over):
    raw = {
        "company": "Klinik Gigi Ujian",
        "source": "google-places",
        "source_url": "https://maps.google.com/?cid=1",
        "rating": 3.9,
        "review_count": 12,
        "place_id": "ChIJtest",
    }
    raw.update(over)
    return raw


class SchemaRatingTests(unittest.TestCase):
    def test_rating_fields_kept(self):
        lead = ls.make_lead(raw_place(), now=NOW)
        self.assertEqual((lead["rating"], lead["review_count"], lead["place_id"]), (3.9, 12, "ChIJtest"))
        self.assertEqual(set(lead), set(ls.FIELDS))
        for field in ("rating", "review_count", "place_id"):
            self.assertIn(field, ls.FIELDS)

    def test_bad_rating_values_become_none(self):
        for bad in (True, -1, 5.1, "4.2", float("nan")):
            self.assertIsNone(ls.make_lead(raw_place(rating=bad), now=NOW)["rating"], bad)
        for bad in (True, -3, 2.5, "12"):
            self.assertIsNone(ls.make_lead(raw_place(review_count=bad), now=NOW)["review_count"], bad)
        self.assertIsNone(ls.make_lead(raw_place(place_id="  "), now=NOW)["place_id"])
        self.assertIsNone(ls.make_lead(raw_place(rating=None, review_count=None, place_id=None), now=NOW)["rating"])

    def test_integer_rating_is_float(self):
        self.assertEqual(ls.make_lead(raw_place(rating=4), now=NOW)["rating"], 4.0)

    def test_old_records_without_rating_still_valid_and_bad_types_rejected(self):
        lead = ls.make_lead(raw_place(), now=NOW)
        old = {k: v for k, v in lead.items() if k not in ("rating", "review_count", "place_id")}
        self.assertTrue(pipeline._is_valid_lead_record(old))
        self.assertTrue(pipeline._is_valid_lead_record(lead))
        self.assertFalse(pipeline._is_valid_lead_record({**lead, "rating": "4.0"}))
        self.assertFalse(pipeline._is_valid_lead_record({**lead, "review_count": 1.5}))
        self.assertFalse(pipeline._is_valid_lead_record({**lead, "place_id": 7}))


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "places-usage.json"

    def test_reserve_counts_and_persists(self):
        budget = ps.RequestBudget(self.path, monthly_cap=5, daily_cap=3)
        budget.reserve(NOW)
        budget.reserve(NOW)
        again = ps.RequestBudget(self.path, monthly_cap=5, daily_cap=3)
        self.assertEqual(again.used(NOW), {"day": 2, "month": 2})

    def test_daily_cap_then_next_day(self):
        budget = ps.RequestBudget(self.path, monthly_cap=10, daily_cap=2)
        budget.reserve(NOW)
        budget.reserve(NOW)
        with self.assertRaises(ps.BudgetExceeded):
            budget.reserve(NOW)
        budget.reserve(NOW.replace(day=17))
        self.assertEqual(budget.used(NOW.replace(day=17)), {"day": 1, "month": 3})

    def test_monthly_cap_and_new_month(self):
        budget = ps.RequestBudget(self.path, monthly_cap=3, daily_cap=3)
        for day in (14, 15, 16):
            budget.reserve(NOW.replace(day=day))
        with self.assertRaises(ps.BudgetExceeded):
            budget.reserve(NOW.replace(day=20))
        budget.reserve(datetime(2026, 12, 1, tzinfo=UTC))

    def test_caps_cannot_exceed_free_tier(self):
        with self.assertRaises(ValueError):
            ps.RequestBudget(self.path, monthly_cap=ps.FREE_ENTERPRISE_MONTHLY + 1)
        with self.assertRaises(ValueError):
            ps.RequestBudget(self.path, monthly_cap=100, daily_cap=101)
        self.assertLess(ps.DEFAULT_MONTHLY_CAP, ps.FREE_ENTERPRISE_MONTHLY)

    def test_corrupt_ledger_fails_closed(self):
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ps.BudgetExceeded):
            ps.RequestBudget(self.path).reserve(NOW)
        self.path.write_text(json.dumps({"month": "2026-11", "month_count": -4}), encoding="utf-8")
        with self.assertRaises(ps.BudgetExceeded):
            ps.RequestBudget(self.path).reserve(NOW)

    def test_transport_not_called_once_cap_hit(self):
        budget = ps.RequestBudget(self.path, monthly_cap=1, daily_cap=1)
        transport = mock.Mock(return_value={"places": []})
        ps.text_search("gym in Cheras", CHERAS, api_key=TEST_KEY, transport=transport, budget=budget, now=NOW)
        with self.assertRaises(ps.BudgetExceeded):
            ps.text_search("gym in Cheras", CHERAS, api_key=TEST_KEY, transport=transport, budget=budget, now=NOW)
        self.assertEqual(transport.call_count, 1)


class ApiKeyTests(unittest.TestCase):
    def test_env_first_then_credential_manager(self):
        reader = mock.Mock(return_value="from-cred-placeholder-0001")
        self.assertEqual(ps.load_api_key(env={ps.KEY_ENV: " from-env-placeholder-0001 "}, cred_reader=reader),
                         "from-env-placeholder-0001")
        reader.assert_not_called()
        self.assertEqual(ps.load_api_key(env={}, cred_reader=reader), "from-cred-placeholder-0001")
        reader.assert_called_once_with(ps.CRED_TARGET)

    def test_missing_key_is_none_and_reader_errors_swallowed(self):
        self.assertIsNone(ps.load_api_key(env={}, cred_reader=lambda target: None))
        self.assertIsNone(ps.load_api_key(env={}, cred_reader=mock.Mock(side_effect=OSError("no cred"))))

    def test_live_mode_without_key_exits_without_echo(self):
        out = io.StringIO()
        with mock.patch.object(ps, "load_api_key", return_value=None), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = local_finder.main(["--live", "--date", "2026-11-16", "--out", str(Path(tempfile.mkdtemp()))])
        self.assertNotEqual(code, 0)
        self.assertIn(ps.KEY_ENV, out.getvalue())


class TextSearchTests(unittest.TestCase):
    def setUp(self):
        self.budget = ps.RequestBudget(Path(tempfile.mkdtemp()) / "u.json")

    def test_request_shape(self):
        transport = mock.Mock(return_value={"places": []})
        ps.text_search("dental clinic in Cheras", CHERAS, api_key=TEST_KEY, transport=transport,
                       budget=self.budget, now=NOW)
        url, headers, body = transport.call_args.args
        self.assertEqual(url, ps.ENDPOINT)
        self.assertEqual(headers["X-Goog-Api-Key"], TEST_KEY)
        mask = headers["X-Goog-FieldMask"].split(",")
        for field in ("places.id", "places.displayName", "places.rating", "places.userRatingCount",
                      "places.websiteUri", "places.nationalPhoneNumber", "places.googleMapsUri",
                      "places.businessStatus", "nextPageToken"):
            self.assertIn(field, mask)
        self.assertFalse(any("reviews" in f or "photos" in f for f in mask), "no Atmosphere fields")
        self.assertEqual(body["textQuery"], "dental clinic in Cheras")
        self.assertEqual(body["regionCode"], "MY")
        self.assertEqual(body["pageSize"], 20)
        circle = body["locationBias"]["circle"]
        self.assertEqual((circle["center"]["latitude"], circle["radius"]), (3.0790, 6000.0))
        self.assertNotIn("pageToken", body)

    def test_search_follows_pages_up_to_max_and_charges_each(self):
        transport = local_finder.fixture_transport(FIX / "places.json")
        places = ps.search_places("dental clinic in Cheras", CHERAS, api_key=TEST_KEY, transport=transport,
                                  budget=self.budget, now=NOW, max_pages=3)
        self.assertEqual(len(places), 19)
        self.assertEqual(self.budget.used(NOW)["day"], 2)
        one = ps.search_places("dental clinic in Cheras", CHERAS, api_key=TEST_KEY, transport=transport,
                               budget=self.budget, now=NOW, max_pages=1)
        self.assertEqual(len(one), 12)

    def test_place_to_raw(self):
        place = {"id": "ChIJx", "displayName": {"text": " Gigi  Sihat "}, "rating": 3.2, "userRatingCount": 17,
                 "websiteUri": "http://gigisihat.example/", "nationalPhoneNumber": "03-9131 2345",
                 "businessStatus": "OPERATIONAL", "googleMapsUri": "https://maps.google.com/?cid=42"}
        lead = ls.make_lead(ps.place_to_raw(place, "dental", "Cheras"), now=NOW)
        self.assertEqual(lead["company"], "Gigi Sihat")
        self.assertEqual((lead["rating"], lead["review_count"], lead["place_id"]), (3.2, 17, "ChIJx"))
        self.assertEqual((lead["domain"], lead["phone"], lead["industry"]), ("gigisihat.example", "+60391312345", "dental"))
        self.assertEqual(lead["source"], "google-places")
        self.assertEqual(lead["source_url"], "https://maps.google.com/?cid=42")
        self.assertIn("area: Cheras", lead["signals"])

    def test_place_to_raw_skips_closed_and_builds_fallback_url(self):
        self.assertIsNone(ps.place_to_raw({"id": "a", "displayName": {"text": "X"},
                                           "businessStatus": "CLOSED_PERMANENTLY"}, "gym", "Cheras"))
        self.assertIsNone(ps.place_to_raw({"id": "a"}, "gym", "Cheras"))
        raw = ps.place_to_raw({"id": "ChIJy", "displayName": {"text": "Y"},
                               "googleMapsUri": "javascript:alert(1)"}, "gym", "Cheras")
        self.assertEqual(raw["source_url"], "https://www.google.com/maps/place/?q=place_id:ChIJy")


class GosomImportTests(unittest.TestCase):
    def test_rows_convert_and_guessed_emails_dropped(self):
        rows = gosom_import.read_gosom_csv(FIX / "gosom-sample.csv", "gym")
        self.assertEqual(len(rows), 1)
        lead = ls.make_lead(rows[0], now=NOW)
        self.assertEqual((lead["company"], lead["rating"], lead["review_count"]), ("Gosom Gym Cheras", 3.9, 18))
        self.assertEqual((lead["source"], lead["place_id"], lead["industry"]), ("gosom-maps-csv", "ChIJgosom0001", "gym"))
        self.assertIsNone(lead["email"], "gosom emails carry no source page, so the finder re-checks the site")


class SiteEmailTests(unittest.TestCase):
    def fetch_from(self, pages):
        calls = []

        def fetch(url):
            calls.append(url)
            if url not in pages:
                raise OSError("not found")
            value = pages[url]
            return value if isinstance(value, dict) else {"status": 200, "final_url": url, "body": value,
                                                          "headers": {}, "seconds": 0.2}
        return fetch, calls

    def test_email_on_contact_page_cites_that_page(self):
        fetch, _ = self.fetch_from({
            "https://klinik.example/": "<a href='/contact-us'>Contact</a>",
            "https://klinik.example/contact-us": "<p>Email: Admin@Klinik.example</p>",
        })
        found = site_email.find_published_email("https://klinik.example/", fetch)
        self.assertEqual(found["email"], "admin@klinik.example")
        self.assertEqual(found["email_source_url"], "https://klinik.example/contact-us")

    def test_third_party_and_guessed_addresses_never_used(self):
        fetch, _ = self.fetch_from({
            "https://klinik.example/": "<p>Site by hello@webagency.example</p><a href='/hubungi'>Hubungi</a>",
            "https://klinik.example/hubungi": "<p>Call 03-1234 5678</p>",
        })
        found = site_email.find_published_email("https://klinik.example/", fetch)
        self.assertIsNone(found["email"])
        self.assertIsNone(found["email_source_url"])

    def test_own_domain_beats_free_mail_and_free_mail_flagged(self):
        fetch, _ = self.fetch_from({
            "https://klinik.example/": "<p>klinikgigi@gmail.com</p><a href='/contact'>c</a>",
            "https://klinik.example/contact": "<p>reception@klinik.example</p>",
        })
        self.assertEqual(site_email.find_published_email("https://klinik.example/", fetch)["email"],
                         "reception@klinik.example")
        fetch2, _ = self.fetch_from({"https://klinik.example/": "<p>klinikgigi@gmail.com</p>"})
        found = site_email.find_published_email("https://klinik.example/", fetch2)
        self.assertEqual(found["email"], "klinikgigi@gmail.com")
        self.assertIn("email: free-mail address printed on own site", found["signals"])
        none = site_email.find_published_email("https://klinik.example/", fetch2, allow_free_mail=False)
        self.assertIsNone(none["email"])

    def test_only_same_site_links_followed_and_page_limit(self):
        links = "".join(f"<a href='/contact{i}'>contact</a>" for i in range(6))
        fetch, calls = self.fetch_from({
            "https://klinik.example/": links + "<a href='https://evil.example/contact'>contact</a>"
                                       "<a href='mailto:x@y.example'>m</a><a href='javascript:contact()'>c</a>",
        })
        site_email.find_published_email("https://klinik.example/", fetch)
        self.assertFalse(any("evil.example" in url or url.startswith(("mailto", "javascript")) for url in calls))
        self.assertLessEqual(len(calls), 1 + site_email.MAX_EXTRA_PAGES)

    def test_shared_host_and_missing_site_not_fetched(self):
        fetch, calls = self.fetch_from({})
        self.assertIsNone(site_email.find_published_email("https://www.facebook.com/klinik", fetch)["email"])
        self.assertIsNone(site_email.find_published_email(None, fetch)["email"])
        self.assertEqual(calls, [])


def scored(niche, **raw):
    lead = ls.make_lead(raw_place(**raw), now=NOW)
    return local_scoring.score_local_lead(lead, niche)


class NicheScoringTests(unittest.TestCase):
    def test_all_niches_defined(self):
        self.assertLessEqual({"dental", "aesthetic", "aircon", "gym"}, set(local_scoring.NICHES))
        for niche in local_scoring.NICHES.values():
            self.assertTrue(niche.queries)

    def test_low_rating_dental_qualifies_with_reasons(self):
        result = scored("dental", rating=3.6, review_count=41, website="https://senyum.example/",
                        signals=["site: no mobile viewport"])
        self.assertTrue(result.qualifies)
        self.assertIn("low rating", result.pains)
        self.assertTrue(any("3.6" in r and "dental" in r for r in result.reasons))
        self.assertTrue(0 < result.score <= 100)

    def test_strong_business_does_not_qualify(self):
        result = scored("dental", rating=4.9, review_count=512, website="https://anggerik.example/", signals=[])
        self.assertFalse(result.qualifies)
        self.assertEqual(result.pains, [])

    def test_thresholds_are_per_niche(self):
        dental = scored("dental", rating=4.25, review_count=500, website="https://x.example/")
        aircon = scored("aircon", rating=4.25, review_count=500, website="https://x.example/")
        self.assertTrue(dental.qualifies)
        self.assertFalse(aircon.qualifies)
        few_gym = scored("gym", rating=4.8, review_count=50, website="https://x.example/")
        few_aircon = scored("aircon", rating=4.8, review_count=50, website="https://x.example/")
        self.assertIn("few reviews", few_gym.pains)
        self.assertNotIn("few reviews", few_aircon.pains)

    def test_missing_or_social_only_or_broken_site_is_a_pain(self):
        self.assertIn("no website", scored("gym", rating=4.8, review_count=900).pains)
        self.assertIn("social page only", scored("gym", rating=4.8, review_count=900,
                                                 website="https://www.facebook.com/kuatgym").pains)
        self.assertIn("bad website", scored("gym", rating=4.8, review_count=900, website="https://x.example/",
                                            signals=["health: parked or expired page"]).pains)

    def test_lower_rating_scores_higher(self):
        low = scored("dental", rating=3.0, review_count=40, website="https://x.example/")
        mid = scored("dental", rating=4.1, review_count=40, website="https://x.example/")
        self.assertGreater(low.score, mid.score)


class FinderRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ledger = self.tmp / "offered.json"
        self.budget = ps.RequestBudget(self.tmp / "usage.json")

    def run_fixtures(self, **kwargs):
        args = dict(niches=["dental", "aesthetic", "aircon", "gym"], areas=[CHERAS],
                    search=local_finder.make_places_search(local_finder.fixture_transport(FIX / "places.json"),
                                                           api_key=TEST_KEY, budget=self.budget, max_pages=3),
                    fetch_page=fixture_pages(), ledger_path=self.ledger, now=NOW, suppressed=set())
        args.update(kwargs)
        return local_finder.find_daily(**args)

    def test_no_network_and_top_ten_rules(self):
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network used")), \
                mock.patch("socket.create_connection", side_effect=AssertionError("network used")), \
                mock.patch("socket.getaddrinfo", side_effect=AssertionError("network used")):
            report = self.run_fixtures()
        dental = report["niches"]["dental"]
        self.assertEqual(len(dental["top"]), local_finder.DAILY_PER_NICHE)
        scores = [lead["score"] for lead in dental["top"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        pages = json.loads((FIX / "pages.json").read_text(encoding="utf-8"))
        for niche in report["niches"].values():
            for lead in niche["top"]:
                self.assertTrue(lead["email"])
                self.assertTrue(lead["reasons"])
                page = pages[lead["email_source_url"]]
                body = page["body"] if isinstance(page, dict) else page
                self.assertIn(lead["email"], body.lower(), "email must be printed on the cited page")
                self.assertNotIn("webstudio.example", lead["email"])
                if not lead["email"].endswith("@gmail.com"):
                    self.assertEqual(lead["email"].split("@")[1], lead["domain"])
        names = {lead["company"] for niche in report["niches"].values() for lead in niche["top"]}
        for strong in ("Anggerik Dental", "Dahlia Dental Care", "Lumi Skin Clinic", "Lama Dental (closed)"):
            self.assertNotIn(strong, names)
        self.assertGreaterEqual(dental["no_email"], 1)

    def test_duplicate_places_across_queries_counted_once(self):
        report = self.run_fixtures()
        aircon = report["niches"]["aircon"]
        ids = [lead["place_id"] for lead in aircon["top"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("Salju Aircon Works", {lead["company"] for lead in aircon["top"]})

    def test_same_day_rerun_offers_nothing_new(self):
        first = self.run_fixtures()
        self.assertTrue(first["niches"]["dental"]["top"])
        second = self.run_fixtures()
        self.assertEqual(sum(len(n["top"]) for n in second["niches"].values()), 0)

    def test_overflow_not_burned(self):
        first = self.run_fixtures()
        emailable = first["niches"]["dental"]["emailable"]
        self.assertGreater(emailable, local_finder.DAILY_PER_NICHE)
        self.run_fixtures()  # same day again: nothing new
        tomorrow = self.run_fixtures(now=NOW.replace(day=17))
        self.assertEqual(len(tomorrow["niches"]["dental"]["top"]), emailable - local_finder.DAILY_PER_NICHE)

    def test_suppressed_leads_excluded(self):
        report = self.run_fixtures(suppressed={"dom:senyum.example"})
        names = {lead["company"] for lead in report["niches"]["dental"]["top"]}
        self.assertNotIn("Klinik Pergigian Senyum", names)

    def test_budget_exhausted_reports_problem_not_crash(self):
        tight = ps.RequestBudget(self.tmp / "tight.json", monthly_cap=2, daily_cap=2)
        report = self.run_fixtures(search=local_finder.make_places_search(
            local_finder.fixture_transport(FIX / "places.json"), api_key=TEST_KEY, budget=tight, max_pages=3))
        self.assertTrue(any("budget" in p.lower() for p in report["problems"]))
        self.assertEqual(tight.used(NOW)["day"], 2)


class CliTests(unittest.TestCase):
    def test_fixture_dry_run_writes_outputs_and_refuses_overwrite(self):
        out = Path(tempfile.mkdtemp())
        argv = ["--fixtures", str(FIX), "--date", "2026-11-16", "--out", str(out),
                "--ledger", str(out / "offered.json"), "--usage", str(out / "usage.json")]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(local_finder.main(argv), 0)
        day = out / "2026-11-16"
        data = json.loads((day / "daily-top.json").read_text(encoding="utf-8"))
        self.assertLessEqual({"dental", "aesthetic", "aircon", "gym"}, set(data["niches"]))
        self.assertIn("Klinik Pergigian Senyum", (day / "daily-top.md").read_text(encoding="utf-8"))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertNotEqual(local_finder.main(argv), 0)

    def test_fixture_paths_cannot_use_live_workbook_or_suppression(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "project"
            data = root / "data"
            state = data / "local-finder"
            state.mkdir(parents=True)
            workbook = data / "leads.xlsx"
            suppression = state / "suppression.txt"
            workbook.write_bytes(b"preserve production workbook")
            suppression.write_text("dom:senyum.example\n", encoding="utf-8")
            cases = (
                ("--workbook", workbook),
                ("--workbook", data / "other.xlsx"),
                ("--suppression", suppression),
            )
            with mock.patch.object(local_finder, "ROOT", root), mock.patch.object(local_finder, "STATE_DIR", state):
                for index, (flag, path) in enumerate(cases):
                    out = root / f"fixture-{index}"
                    with self.subTest(flag=flag, path=path.name), contextlib.redirect_stdout(io.StringIO()):
                        result = local_finder.main(["--fixtures", str(FIX), "--date", "2026-11-16",
                                                    "--out", str(out), flag, str(path)])
                        self.assertEqual(result, 2)
                        self.assertFalse(out.exists())
            self.assertEqual(workbook.read_bytes(), b"preserve production workbook")
            self.assertEqual(list(data.glob("leads-*.csv")), [])

    def test_fixture_checks_effective_companion_and_report_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "project"
            data = root / "data"
            state = data / "local-finder"
            state.mkdir(parents=True)
            resolve = Path.resolve
            aliases = ("leads-qualified.csv", "leads-unqualified.csv", "2026-11-16/daily-top.md")
            with mock.patch.object(local_finder, "ROOT", root), mock.patch.object(local_finder, "STATE_DIR", state):
                for index, name in enumerate(aliases):
                    out = root / f"scratch-{index}"
                    alias = out / name
                    original = data / f"original-{index}"
                    original.write_bytes(b"preserve fixture stand-in")
                    def resolve_alias(path, *args, **kwargs):
                        return resolve(original if path == alias else path, *args, **kwargs)
                    with self.subTest(path=name), mock.patch.object(Path, "resolve", resolve_alias), \
                            contextlib.redirect_stdout(io.StringIO()):
                        result = local_finder.main(["--fixtures", str(FIX), "--date", "2026-11-16",
                                                    "--out", str(out)])
                        self.assertEqual(result, 2)
                        self.assertFalse(out.exists())
                        self.assertEqual(original.read_bytes(), b"preserve fixture stand-in")

    def test_gosom_csv_source(self):
        out = Path(tempfile.mkdtemp())
        argv = ["--gosom-csv", f"gym={FIX / 'gosom-sample.csv'}", "--pages", str(FIX / "pages.json"),
                "--date", "2026-11-16", "--out", str(out), "--ledger", str(out / "offered.json"),
                "--suppression", str(self._empty(out))]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(local_finder.main(argv), 0)
        data = json.loads((out / "2026-11-16" / "daily-top.json").read_text(encoding="utf-8"))
        gym = data["niches"]["gym"]["top"]
        self.assertEqual([lead["company"] for lead in gym], ["Gosom Gym Cheras"])
        self.assertEqual(gym[0]["email_source_url"], "https://cergas.example/contact")

    @staticmethod
    def _empty(folder):
        path = folder / "suppression.txt"
        path.write_text("", encoding="utf-8")
        return path

    def test_finder_never_calls_send_path(self):
        source = (BUILD / "local_finder.py").read_text(encoding="utf-8")
        self.assertNotIn("check_send", source)
        self.assertNotIn("approve(", source)



class ReviewFixTests(unittest.TestCase):
    """Regression tests for the 2026-11-16 review findings."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ledger = self.tmp / "offered.json"

    @staticmethod
    def page(body, final_url):
        return {"status": 200, "final_url": final_url, "body": body, "headers": {}, "seconds": 0.2}

    def _write_pages(self, pages):
        path = self.tmp / "pages.json"
        path.write_text(json.dumps(pages), encoding="utf-8")
        return path

    def test_homepage_redirected_off_site_is_not_cited(self):
        pages = {"https://klinik.example/": self.page("<p>sales@gmail.com</p>", "https://parked.example/"),
                 "http://klinik.example/": self.page("<p>sales@gmail.com</p>", "https://parked.example/")}
        found = site_email.find_published_email("https://klinik.example/", pages.__getitem__)
        self.assertIsNone(found["email"])

    def test_contact_page_redirected_off_site_is_ignored(self):
        pages = {"https://klinik.example/": self.page("<a href='/contact'>Contact</a>", "https://klinik.example/"),
                 "https://klinik.example/contact": self.page("<p>info@klinik.example</p>",
                                                             "https://other.example/contact")}
        found = site_email.find_published_email("https://klinik.example/", pages.__getitem__)
        self.assertIsNone(found["email"])

    def test_contact_link_ranked_before_about_and_research_ignored(self):
        html = ("<a href='/research'>Research</a><a href='/about'>About</a>"
                "<a href='/appointment'>Book</a><a href='/contact'>Contact</a>")
        links = site_email._contact_links(html, "https://klinik.example/", "klinik.example")
        self.assertEqual(links[0], "https://klinik.example/contact")
        self.assertNotIn("https://klinik.example/research", links)

    def test_http_exception_from_fetch_does_not_crash(self):
        import http.client

        def fetch(url):
            raise http.client.BadStatusLine("x")
        found = site_email.find_published_email("https://klinik.example/", local_finder._memo(fetch))
        self.assertIsNone(found["email"])

    def test_malformed_key_rejected(self):
        self.assertIsNone(ps.load_api_key(env={ps.KEY_ENV: "AIzaPart\nInjected-Header-Tail-1234"},
                                          cred_reader=lambda target: None))
        self.assertIsNone(ps.load_api_key(env={}, cred_reader=lambda target: "short"))

    def test_transport_error_message_never_carries_the_key(self):
        def transport(url, headers, body):
            raise ValueError(f"Invalid header value {headers['X-Goog-Api-Key']!r}")
        budget = ps.RequestBudget(self.tmp / "u.json")
        with self.assertRaises(OSError) as caught:
            ps.text_search("gym in Cheras", CHERAS, api_key=TEST_KEY, transport=transport, budget=budget, now=NOW)
        self.assertNotIn(TEST_KEY, str(caught.exception))

    def test_corrupt_offered_ledger_stops_before_any_search_and_is_kept(self):
        self.ledger.write_text("{not json", encoding="utf-8")
        search = mock.Mock(return_value=[])
        with self.assertRaises(local_finder.LedgerError):
            local_finder.find_daily(niches=["gym"], areas=[CHERAS], search=search, fetch_page=fixture_pages(),
                                    ledger_path=self.ledger, now=NOW, suppressed=set())
        search.assert_not_called()
        self.assertEqual(self.ledger.read_text(encoding="utf-8"), "{not json")

    def test_same_email_not_offered_again_under_another_place_id(self):
        pages = {"https://chain.example/": "<p>info@chain.example</p>"}
        fetch = local_finder.offline_page_fetch(self._write_pages(pages))

        def run(place_id, now):
            raw = raw_place(company=f"Chain Dental {place_id}", place_id=place_id, rating=3.5, review_count=10,
                            website="https://chain.example/", industry="dental")
            return local_finder.find_daily(niches=["dental"], areas=[CHERAS], search=None, fetch_page=fetch,
                                           ledger_path=self.ledger, now=now, suppressed=set(),
                                           raw_sources={"dental": [raw]})
        self.assertEqual(len(run("branch-a", NOW)["niches"]["dental"]["top"]), 1)
        self.assertEqual(run("branch-b", NOW.replace(day=17))["niches"]["dental"]["top"], [])

    def test_failed_search_does_not_mark_niche_done(self):
        search = mock.Mock(side_effect=OSError("network down"))
        report = local_finder.find_daily(niches=["gym"], areas=[CHERAS], search=search, fetch_page=fixture_pages(),
                                         ledger_path=self.ledger, now=NOW, suppressed=set())
        self.assertTrue(report["problems"])
        state = json.loads(self.ledger.read_text(encoding="utf-8")) if self.ledger.exists() else {}
        self.assertNotIn("gym", (state.get("days") or {}).get("2026-11-16", []))

    def test_budget_and_offered_ledger_share_the_malaysian_day(self):
        late = datetime(2026, 11, 16, 17, 30, tzinfo=UTC)  # 01:30 on the 17th in Malaysia
        budget = ps.RequestBudget(self.tmp / "u.json")
        search = local_finder.make_places_search(local_finder.fixture_transport(FIX / "places.json"),
                                                 api_key=TEST_KEY, budget=budget, max_pages=1)
        local_finder.find_daily(niches=["gym"], areas=[CHERAS], search=search, fetch_page=fixture_pages(),
                                ledger_path=self.ledger, now=late, suppressed=set())
        usage = json.loads((self.tmp / "u.json").read_text(encoding="utf-8"))
        offered = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(usage["day"], "2026-11-17")
        self.assertIn("2026-11-17", offered["days"])

    def test_gosom_without_suppression_list_refused(self):
        argv = ["--gosom-csv", f"gym={FIX / 'gosom-sample.csv'}", "--pages", str(FIX / "pages.json"),
                "--date", "2026-11-16", "--out", str(self.tmp), "--ledger", str(self.ledger)]
        with mock.patch.object(local_finder, "STATE_DIR", self.tmp / "state"), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(local_finder.main(argv), 2)
        self.assertFalse((self.tmp / "2026-11-16").exists())

    def test_state_files_do_not_follow_out_outside_fixture_mode(self):
        live = local_finder.state_paths(self.tmp / "elsewhere", fixtures=False)
        dry = local_finder.state_paths(self.tmp / "dry", fixtures=True)
        self.assertEqual(live["usage"], local_finder.STATE_DIR / "places-usage.json")
        self.assertEqual(live["ledger"], local_finder.STATE_DIR / "offered.json")
        self.assertEqual(live["suppression"], local_finder.STATE_DIR / "suppression.txt")
        self.assertEqual(dry["ledger"], self.tmp / "dry" / "offered.json")
        self.assertEqual(dry["usage"], self.tmp / "dry" / "fixture-usage.json")

    def test_gosom_unparsable_rating_row_skipped(self):
        path = self.tmp / "g.csv"
        path.write_text("link,title,website,phone,review_rating,review_count,place_id,status\n"
                        "https://maps.google.com/?cid=9,Odd Gym,https://odd.example/,1,four,12,P9,\n",
                        encoding="utf-8")
        self.assertEqual(gosom_import.read_gosom_csv(path, "gym"), [])

    def test_validator_rejects_impossible_ratings(self):
        lead = ls.make_lead(raw_place(), now=NOW)
        for field, value in (("rating", float("nan")), ("rating", 7.0), ("rating", float("inf")),
                             ("review_count", -1)):
            with self.subTest(field=field, value=value):
                self.assertFalse(pipeline._is_valid_lead_record({**lead, field: value}))



class CodexFixTests(unittest.TestCase):
    """Regression tests for the 2026-11-16 Codex review findings."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_usage_ledger_missing_or_bad_fields_fails_closed(self):
        for bad in ({"month_count": 900, "day_count": 30},
                    {"month": "soon", "day": "later", "month_count": 900, "day_count": 30},
                    {"month": "2026-11", "day": "2026-11-16", "month_count": 900},
                    {"month": "2026-12", "day": "2026-12-01", "month_count": 1, "day_count": 1},
                    {},
                    {"month": "2026-00", "day": "2026-00-99", "month_count": 900, "day_count": 0}):
            with self.subTest(bad=bad):
                path = self.tmp / "u.json"
                path.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(ps.BudgetExceeded):
                    ps.RequestBudget(path).reserve(NOW)

    def test_reserve_refuses_while_another_run_holds_the_lock(self):
        path = self.tmp / "u.json"
        holder = ps.RequestBudget(path)
        other = ps.RequestBudget(path, lock_timeout=0.2)
        with holder._lock(), self.assertRaises(ps.BudgetExceeded):
            other.reserve(NOW)
        other.reserve(NOW)  # free again once released
        self.assertEqual(other.used(NOW)["day"], 1)

    def test_failed_list_write_does_not_burn_leads(self):
        out = self.tmp / "out"
        argv = ["--fixtures", str(FIX), "--date", "2026-11-16", "--out", str(out)]
        with mock.patch.object(local_finder, "render_markdown", side_effect=OSError("disk full")), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(OSError):
            local_finder.main(argv)
        self.assertFalse((out / "offered.json").exists())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(local_finder.main(argv), 0)
        data = json.loads((out / "2026-11-16" / "daily-top.json").read_text(encoding="utf-8"))
        self.assertEqual(len(data["niches"]["dental"]["top"]), local_finder.DAILY_PER_NICHE)
        self.assertTrue((out / "offered.json").exists())

    def test_business_not_offered_again_when_source_changes(self):
        ledger = self.tmp / "offered.json"
        pages = self.tmp / "pages.json"
        pages.write_text(json.dumps({"https://same.example/": "<p>hello@same.example</p>"}), encoding="utf-8")
        fetch = local_finder.offline_page_fetch(pages)
        places_row = raw_place(company="Same Gym", place_id="P77", rating=3.5, review_count=10,
                               website="https://same.example/")
        csv_row = {**places_row, "source": "gosom-maps-csv", "place_id": None}

        def run(raw, now):
            return local_finder.find_daily(niches=["gym"], areas=[CHERAS], search=None, fetch_page=fetch,
                                           ledger_path=ledger, now=now, suppressed=set(),
                                           raw_sources={"gym": [raw]})["niches"]["gym"]["top"]
        self.assertEqual(len(run(places_row, NOW)), 1)
        self.assertEqual(run(csv_row, NOW.replace(day=17)), [])



class CodexCycle2Tests(unittest.TestCase):
    """Regression tests for the 2026-11-16 Codex cycle 2 findings."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ledger = self.tmp / "offered.json"

    def test_incomplete_offered_ledger_refused(self):
        for bad in ({}, {"offered": {}}, {"days": {}}, {"offered": {"place:x": "yesterday"}, "days": {}},
                    {"offered": {}, "days": {"2026-11-16": "gym"}}):
            with self.subTest(bad=bad):
                self.ledger.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(local_finder.LedgerError):
                    local_finder.find_daily(niches=["gym"], areas=[CHERAS], search=None,
                                            fetch_page=fixture_pages(), ledger_path=self.ledger, now=NOW,
                                            suppressed=set())

    def test_partial_failure_that_still_offered_leads_closes_the_day(self):
        pages = self.tmp / "pages.json"
        pages.write_text(json.dumps({"https://one.example/": "<p>hi@one.example</p>"}), encoding="utf-8")
        raw = raw_place(company="One Gym", place_id="P1", rating=3.5, review_count=10, website="https://one.example/")

        def run():
            return local_finder.find_daily(niches=["gym"], areas=[CHERAS], search=mock.Mock(side_effect=OSError("x")),
                                           fetch_page=local_finder.offline_page_fetch(pages), ledger_path=self.ledger,
                                           now=NOW, suppressed=set(), raw_sources={"gym": [raw]})
        self.assertEqual(len(run()["niches"]["gym"]["top"]), 1)
        self.assertTrue(run()["niches"]["gym"].get("already_listed_today"))

    def test_designer_gmail_credit_not_taken_as_business_email(self):
        pages = {"https://klinik.example/": "<footer>Website designed by webdesigner@gmail.com</footer>"}
        found = site_email.find_published_email("https://klinik.example/", lambda url: {
            "status": 200, "final_url": url, "body": pages[url], "headers": {}, "seconds": 0.1}
            if url in pages else (_ for _ in ()).throw(OSError("missing")))
        self.assertIsNone(found["email"])
        pages["https://klinik.example/"] = "<p>Book: klinik.senyum@gmail.com</p><footer>Site by webstudio</footer>"
        found = site_email.find_published_email("https://klinik.example/", lambda url: {
            "status": 200, "final_url": url, "body": pages[url], "headers": {}, "seconds": 0.1}
            if url in pages else (_ for _ in ()).throw(OSError("missing")))
        self.assertEqual(found["email"], "klinik.senyum@gmail.com")
        pages["https://klinik.example/"] = ("<a href='https://studio.example/'>Web by Studio</a>"
                                            "<p>Email us: klinik.senyum@gmail.com</p>")
        found = site_email.find_published_email("https://klinik.example/", lambda url: {
            "status": 200, "final_url": url, "body": pages[url], "headers": {}, "seconds": 0.1}
            if url in pages else (_ for _ in ()).throw(OSError("missing")))
        self.assertEqual(found["email"], "klinik.senyum@gmail.com", "a nearby credit link is not the address's own")

    def test_second_run_waits_for_the_ledger_lock_and_refuses(self):
        out = self.tmp / "out"
        argv = ["--fixtures", str(FIX), "--date", "2026-11-16", "--out", str(out)]
        with ps.file_lock(out / "offered.json", 1.0), \
                mock.patch.object(local_finder, "LEDGER_LOCK_TIMEOUT", 0.2), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(local_finder.main(argv), 4)
        self.assertFalse((out / "2026-11-16" / "daily-top.json").exists())


if __name__ == "__main__":
    unittest.main()
