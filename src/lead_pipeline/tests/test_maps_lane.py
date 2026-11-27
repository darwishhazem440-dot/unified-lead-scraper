"""Contracts for the Google Maps browser lane (maps_cdp) and the "build needed" output (build_needed).

maps_cdp drives a Maps search page in the owner's dedicated scrape browser over the DevTools port and
writes a gosom-compatible CSV, so the existing --gosom-csv import, site reading, scoring and drafts run
unchanged. No test here opens a socket or a browser: the browser is a fake object.
"""

import csv
import io
import json
import contextlib
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import build_needed  # noqa: E402
import gosom_import  # noqa: E402
import local_finder  # noqa: E402
import maps_cdp  # noqa: E402

NOW = datetime(2026, 11, 18, 2, 0, tzinfo=UTC)
PLACE = ("https://www.google.com/maps/place/Klinik+Gigi+Ceria/data=!4m7!3m6!1s0x31cc35f1b2c3d4e5:0x1a2b3c4d5e6f7a8b"
         "!8m2!3d3.07!4d101.73!16s%2Fg%2F11abc!19sChIJabcDEF123")
PLACE_NO_ID = ("https://www.google.com/maps/place/Senang+Aircon/data=!4m7!3m6!1s0x31cc4a:0x9f2e"
               "!8m2!3d3.08!4d101.74")


def row(**over):
    base = {"name": "Klinik Gigi Ceria", "maps_url": PLACE, "rating": 3.9, "reviews": 41, "category": "Dental clinic",
            "address": "12 Jalan Cheras, Kuala Lumpur", "website": "https://ceria.example/", "phone": "+60 3-1234 5678",
            "sponsored": False}
    base.update(over)
    return base


class FakeBrowser:
    def __init__(self, pages):
        self.pages = list(pages)
        self.urls = []
        self.closed = False

    def search(self, url):
        self.urls.append(url)
        return self.pages.pop(0)

    def close(self):
        self.closed = True


def ok_page(rows):
    return {"url": "https://www.google.com/maps/search/x", "text": "Results", "rows": rows}


class SearchUrlTests(unittest.TestCase):
    def test_query_becomes_an_english_maps_search_url(self):
        self.assertEqual(maps_cdp.search_url("dental clinic in Cheras"),
                         "https://www.google.com/maps/search/dental+clinic+in+Cheras?hl=en")

    def test_query_is_escaped(self):
        self.assertEqual(maps_cdp.search_url("klinik & gigi/kl"),
                         "https://www.google.com/maps/search/klinik+%26+gigi%2Fkl?hl=en")


class PlaceKeyTests(unittest.TestCase):
    def test_place_id_preferred(self):
        self.assertEqual(maps_cdp.place_key(PLACE), "ChIJabcDEF123")

    def test_feature_id_when_no_place_id(self):
        self.assertEqual(maps_cdp.place_key(PLACE_NO_ID), "0x31cc4a:0x9f2e")

    def test_none_for_other_urls(self):
        self.assertIsNone(maps_cdp.place_key("https://www.google.com/maps/search/x"))


class BlockTests(unittest.TestCase):
    def test_consent_page(self):
        self.assertEqual(maps_cdp.page_block("https://consent.google.com/ml?continue=x", "Before you continue"),
                         "consent")

    def test_sorry_page_is_captcha(self):
        self.assertEqual(maps_cdp.page_block("https://www.google.com/sorry/index?continue=x", ""), "captcha")

    def test_unusual_traffic_text_is_captcha(self):
        self.assertEqual(maps_cdp.page_block("https://www.google.com/maps/search/x",
                                             "Our systems have detected unusual traffic from your computer network"),
                         "captcha")

    def test_normal_results_page(self):
        self.assertIsNone(maps_cdp.page_block("https://www.google.com/maps/search/x", "Results Klinik Gigi"))


class RowTests(unittest.TestCase):
    def test_rows_map_to_gosom_columns(self):
        out = maps_cdp.to_csv_rows("dental clinic in Cheras", [row()])
        self.assertEqual(len(out), 1)
        got = out[0]
        self.assertEqual(set(got), set(maps_cdp.CSV_HEADER))
        self.assertEqual(got["input_id"], "dental clinic in Cheras")
        self.assertEqual(got["link"], PLACE)
        self.assertEqual(got["title"], "Klinik Gigi Ceria")
        self.assertEqual(got["category"], "Dental clinic")
        self.assertEqual(got["address"], "12 Jalan Cheras, Kuala Lumpur")
        self.assertEqual(got["website"], "https://ceria.example/")
        self.assertEqual(got["phone"], "+60 3-1234 5678")
        self.assertEqual(got["review_count"], "41")
        self.assertEqual(got["review_rating"], "3.9")
        self.assertEqual(got["place_id"], "ChIJabcDEF123")
        self.assertEqual(got["status"], "")
        self.assertEqual(got["emails"], "")  # emails only ever come from the business's own site
        self.assertEqual(got["source"], maps_cdp.SOURCE)

    def test_sponsored_nameless_and_linkless_rows_dropped(self):
        rows = [row(sponsored=True), row(name=""), row(maps_url=""), row(maps_url="javascript:alert(1)")]
        self.assertEqual(maps_cdp.to_csv_rows("q", rows), [])

    def test_missing_numbers_and_website_become_blank(self):
        got = maps_cdp.to_csv_rows("q", [row(rating=None, reviews=None, website=None, phone=None)])[0]
        self.assertEqual((got["review_rating"], got["review_count"], got["website"], got["phone"]), ("", "", "", ""))

    def test_non_http_website_dropped(self):
        got = maps_cdp.to_csv_rows("q", [row(website="javascript:void(0)")])[0]
        self.assertEqual(got["website"], "")

    def test_header_is_gosom_plus_source(self):
        self.assertEqual(maps_cdp.CSV_HEADER, ["input_id", "link", "title", "category", "address", "website", "phone",
                                               "review_count", "review_rating", "place_id", "status", "emails",
                                               "source"])


class RunQueriesTests(unittest.TestCase):
    def test_runs_each_query_with_pauses_between(self):
        sleeps = []
        browser = FakeBrowser([ok_page([row()]), ok_page([row(name="Senang Aircon", maps_url=PLACE_NO_ID)])])
        result = maps_cdp.run_queries(["dental clinic in Cheras", "aircon service in Cheras"], browser,
                                      sleep=sleeps.append, pause=(20, 40), rand=lambda a, b: a)
        self.assertEqual(browser.urls, [maps_cdp.search_url("dental clinic in Cheras"),
                                        maps_cdp.search_url("aircon service in Cheras")])
        self.assertEqual(sleeps, [20])  # between queries, not after the last
        self.assertEqual([r["title"] for r in result["rows"]], ["Klinik Gigi Ceria", "Senang Aircon"])
        self.assertIsNone(result["blocked"])
        self.assertEqual(result["searched"], 2)

    def test_same_place_from_two_queries_kept_once(self):
        browser = FakeBrowser([ok_page([row()]), ok_page([row()])])
        result = maps_cdp.run_queries(["a", "b"], browser, sleep=lambda s: None, rand=lambda a, b: a)
        self.assertEqual(len(result["rows"]), 1)

    def test_block_stops_the_run_and_drops_that_page(self):
        browser = FakeBrowser([ok_page([row()]),
                               {"url": "https://www.google.com/sorry/index", "text": "", "rows": [row(name="X")]},
                               ok_page([row(name="never")])])
        result = maps_cdp.run_queries(["a", "b", "c"], browser, sleep=lambda s: None, rand=lambda a, b: a)
        self.assertEqual(result["blocked"], "captcha")
        self.assertEqual([r["title"] for r in result["rows"]], ["Klinik Gigi Ceria"])
        self.assertEqual(len(browser.urls), 2)  # no query after the block
        self.assertTrue(any("captcha" in p for p in result["problems"]))

    def test_query_cap(self):
        browser = FakeBrowser([ok_page([]) for _ in range(5)])
        result = maps_cdp.run_queries(["a", "b", "c", "d", "e"], browser, sleep=lambda s: None,
                                      rand=lambda a, b: a, max_queries=3)
        self.assertEqual(result["searched"], 3)
        self.assertEqual(len(browser.urls), 3)
        self.assertTrue(any("cap" in p for p in result["problems"]))

    def test_a_failed_search_is_a_problem_not_a_crash(self):
        class Failing(FakeBrowser):
            def search(self, url):
                self.urls.append(url)
                if len(self.urls) == 1:
                    raise OSError("tab crashed")
                return ok_page([row()])
        browser = Failing([])
        result = maps_cdp.run_queries(["a", "b"], browser, sleep=lambda s: None, rand=lambda a, b: a)
        self.assertEqual(len(result["rows"]), 1)
        self.assertTrue(any("tab crashed" in p for p in result["problems"]))


class CsvRoundTripTests(unittest.TestCase):
    def test_csv_reads_back_through_the_gosom_importer_with_its_own_source(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "maps.csv"
        maps_cdp.write_csv(path, maps_cdp.to_csv_rows("dental clinic in Cheras", [row()]))
        with open(path, newline="", encoding="utf-8") as handle:
            self.assertEqual(next(csv.reader(handle)), maps_cdp.CSV_HEADER)
        raws = gosom_import.read_gosom_csv(path, "dental")
        self.assertEqual(len(raws), 1)
        self.assertEqual(raws[0]["source"], maps_cdp.SOURCE)
        self.assertEqual(raws[0]["source_url"], PLACE)
        self.assertEqual(raws[0]["rating"], 3.9)
        self.assertEqual(raws[0]["review_count"], 41)
        self.assertEqual(raws[0]["place_id"], "ChIJabcDEF123")

    def test_plain_gosom_csv_keeps_gosom_source(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "g.csv"
        path.write_text("input_id,link,title,category,address,website,phone,review_count,review_rating,place_id,"
                        "status,emails\nq,https://www.google.com/maps/place/x,Biz,,,,,,,ChIJx,,\n", encoding="utf-8")
        self.assertEqual(gosom_import.read_gosom_csv(path, "dental")[0]["source"], gosom_import.SOURCE)

    def test_unknown_source_value_is_not_trusted(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "g.csv"
        path.write_text("input_id,link,title,category,address,website,phone,review_count,review_rating,place_id,"
                        "status,emails,source\nq,https://www.google.com/maps/place/x,Biz,,,,,,,ChIJx,,,owner-verified\n",
                        encoding="utf-8")
        self.assertEqual(gosom_import.read_gosom_csv(path, "dental")[0]["source"], gosom_import.SOURCE)


class MainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.queries = self.tmp / "queries.txt"
        self.out = self.tmp / "out.csv"

    def run_main(self, argv, browser):
        made = []

        def factory(port, max_results):
            made.append((port, max_results))
            if isinstance(browser, Exception):
                raise browser
            return browser
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = maps_cdp.main(argv, browser_factory=factory, sleep=lambda s: None)
        return code, buf.getvalue(), made

    def test_writes_csv_and_closes_the_tab(self):
        self.queries.write_text("# clinics\ndental clinic in Cheras\n\n", encoding="utf-8")
        browser = FakeBrowser([ok_page([row()])])
        code, text, made = self.run_main(["--queries", str(self.queries), "--csv", str(self.out)], browser)
        self.assertEqual(code, 0)
        self.assertEqual(made, [(9222, 20)])
        self.assertTrue(browser.closed)
        self.assertEqual(len(list(csv.DictReader(open(self.out, encoding="utf-8")))), 1)
        self.assertIn("1", text)

    def test_empty_queries_file_is_usage_error(self):
        self.queries.write_text("# nothing\n\n", encoding="utf-8")
        code, _, made = self.run_main(["--queries", str(self.queries), "--csv", str(self.out)], FakeBrowser([]))
        self.assertEqual(code, 2)
        self.assertEqual(made, [])
        self.assertFalse(self.out.exists())

    def test_port_out_of_range_is_usage_error(self):
        self.queries.write_text("q\n", encoding="utf-8")
        code, _, made = self.run_main(["--queries", str(self.queries), "--csv", str(self.out), "--port", "80"],
                                      FakeBrowser([]))
        self.assertEqual(code, 2)
        self.assertEqual(made, [])

    def test_browser_not_reachable(self):
        self.queries.write_text("q\n", encoding="utf-8")
        code, text, _ = self.run_main(["--queries", str(self.queries), "--csv", str(self.out)],
                                      ConnectionError("refused"))
        self.assertEqual(code, 8)
        self.assertFalse(self.out.exists())
        self.assertIn("9222", text)

    def test_block_writes_partial_csv_and_exits_7(self):
        self.queries.write_text("a\nb\n", encoding="utf-8")
        browser = FakeBrowser([ok_page([row()]), {"url": "https://consent.google.com/ml", "text": "", "rows": []}])
        code, text, _ = self.run_main(["--queries", str(self.queries), "--csv", str(self.out)], browser)
        self.assertEqual(code, 7)
        self.assertTrue(browser.closed)
        self.assertEqual(len(list(csv.DictReader(open(self.out, encoding="utf-8")))), 1)
        self.assertIn("consent", text)


class ExtractorScriptTests(unittest.TestCase):
    def test_extractor_reads_the_results_feed_and_never_calls_the_network(self):
        js = maps_cdp.EXTRACT_JS
        self.assertIn('role="feed"', js)
        self.assertIn("/maps/place/", js)
        for banned in ("fetch(", "XMLHttpRequest", "sendBeacon", "WebSocket", ".click("):
            self.assertNotIn(banned, js)


def lead(**over):
    base = {"company": "Klinik Gigi Ceria", "lane": "clinic", "niche": "dental", "rating": 4.6, "review_count": 300,
            "website": "https://ceria.example/", "domain": "ceria.example", "signals": [], "pains": [],
            "reasons": []}
    base.update(over)
    return base


def builds(item):
    return {b["build"]: b["evidence"] for b in build_needed.recommend(item)}


class BuildNeededTests(unittest.TestCase):
    def test_no_website(self):
        got = builds(lead(website=None, domain=None, pains=["no website"]))
        self.assertEqual(list(got), ["website"])
        self.assertTrue(any("no website" in e for e in got["website"]))

    def test_social_page_only_names_the_page(self):
        got = builds(lead(website="https://www.facebook.com/ceria", domain="facebook.com", pains=["social page only"]))
        self.assertTrue(any("facebook.com/ceria" in e for e in got["website"]))

    def test_bad_website_lists_the_site_problems(self):
        got = builds(lead(pains=["bad website"], signals=["health: parked or expired page", "site: old copyright"]))
        evidence = " ".join(got["website rebuild"])
        self.assertIn("parked or expired", evidence)
        self.assertIn("out of date", evidence)

    def test_booking_and_whatsapp_name_the_site_checked(self):
        got = builds(lead(pains=["no online booking", "no whatsapp chat"]))
        self.assertTrue(any("ceria.example" in e and "booking" in e for e in got["online booking"]))
        self.assertTrue(any("ceria.example" in e and "WhatsApp" in e for e in got["WhatsApp chat and auto-reply"]))

    def test_low_rating_and_few_reviews_merge_into_one_review_build(self):
        got = builds(lead(rating=3.9, review_count=41, pains=["low rating", "few reviews"]))
        self.assertEqual(list(got), ["review request flow"])
        evidence = " ".join(got["review request flow"])
        self.assertIn("3.9", evidence)
        self.assertIn("41", evidence)

    def test_no_reviews_yet(self):
        got = builds(lead(rating=None, review_count=None, pains=["few reviews"]))
        self.assertTrue(any("no Google reviews" in e for e in got["review request flow"]))

    def test_law_fit_words_become_chronologies(self):
        got = builds(lead(lane="law", niche="law", signals=["fit: personal injury", "fit: medical negligence"]))
        evidence = " ".join(got["medical chronologies"])
        self.assertIn("personal injury", evidence)
        self.assertIn("medical negligence", evidence)

    def test_fixed_order_and_no_duplicates(self):
        got = build_needed.recommend(lead(website=None, domain=None, rating=3.0, review_count=5,
                                          pains=["few reviews", "no website", "low rating"]))
        self.assertEqual([b["build"] for b in got], ["website", "review request flow"])

    def test_no_pains_no_builds(self):
        self.assertEqual(build_needed.recommend(lead()), [])


class FinderBuildTests(unittest.TestCase):
    def test_top_leads_carry_builds_and_markdown_shows_them(self):
        tmp = Path(tempfile.mkdtemp())
        csv_path = tmp / "maps.csv"
        maps_cdp.write_csv(csv_path, maps_cdp.to_csv_rows("dental clinic in Cheras", [row()]))
        pages = tmp / "pages.json"
        pages.write_text(json.dumps({
            "https://ceria.example/robots.txt": {"status": 404, "body": ""},
            "https://ceria.example/": "<html><head><meta name='viewport' content='width=device-width'></head>"
                                      "<body><p>Email us: hello@ceria.example</p></body></html>",
        }), encoding="utf-8")
        report = local_finder.find_daily(niches=["dental"], areas=[], search=None,
                                         fetch_page=local_finder.offline_page_fetch(pages),
                                         ledger_path=tmp / "offered.json", now=NOW, suppressed=set(),
                                         raw_sources={"dental": gosom_import.read_gosom_csv(csv_path, "dental")})
        top = report["niches"]["dental"]["top"]
        self.assertEqual(len(top), 1, report["problems"])
        names = [b["build"] for b in top[0]["builds"]]
        self.assertIn("review request flow", names)
        self.assertIn("online booking", names)
        self.assertTrue(all(b["evidence"] for b in top[0]["builds"]))
        md = local_finder.render_markdown({**report, "date": "2026-11-18"})
        self.assertIn("Build needed", md)
        self.assertIn("review request flow", md)


if __name__ == "__main__":
    unittest.main()
