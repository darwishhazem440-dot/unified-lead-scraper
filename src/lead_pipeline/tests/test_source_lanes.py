"""Frozen contract: extra lead-source lanes (owner decisions 2026-11-18).

All lanes use official APIs only: no logins, proxies, stealth or CAPTCHA solving, and no page of
linkedin.com is ever fetched (only what a search result shows). A rate limit or bot check (HTTP 403/429)
stops the lane for the day: exit 7, like maps_cdp. Every row keeps its source URL and collected_at.
Transports are injected: transport(url, headers) -> {"status": int, "json": obj, "headers": dict}.

lane_import (new): HEADER = ("company", "website", "phone", "source", "source_url", "collected_at", "query");
  TRUSTED_SOURCES = {"brave-search", "google-cse", "linkedin-search", "github-api"};
  write_lane_csv(path, rows); read_lane_csv(path, niche) -> raw leads (rating/review_count None), keeping
  only rows with a trusted source, an http(s) source_url, an ISO collected_at and a website.
local_finder: --lane-csv NICHE=PATH (repeatable), same rules as --gosom-csv (suppression list required).
local_scoring.MAPS_SOURCES = {"google-places", "gosom-maps-csv", "maps-cdp"}: only these carry Google
  rating evidence. Leads from any other source get no rating points, pains or reasons, and fail_reasons
  says "rating not checked (source <source>)".
search_lane (new): providers "brave" (Brave Search API, key env BRAVE_SEARCH_API_KEY or credential
  leads/brave-search-api-key) and "google" (Programmable Search JSON API, env GOOGLE_CSE_API_KEY and
  GOOGLE_CSE_CX or credentials leads/google-cse-api-key and leads/google-cse-cx).
  search(provider, query, *, transport, key, cx=None) -> [{"title", "url", "snippet"}]; raises
  search_lane.Blocked on 403/429 and OSError on other failures, never with the key in the message.
  web_rows(results, *, source, query, now): one row per own business site (directories, social and
  shared hosts skipped), website "https://host/", company = title before " | ", " - " or " – ".
  linkedin_rows(results, *, query, now, find_website): only linkedin.com /company/ results; company from
  the title; website from find_website(company) (None drops the row); source "linkedin-search".
  main(argv, *, transport, sleep, env, cred_reader): --provider, --mode web|linkedin, --queries FILE,
  --csv OUT, --max-queries (default 20). linkedin mode searches "site:linkedin.com/company <line>" and
  finds each website with one more search (not containing "site:linkedin.com"); every search counts
  toward --max-queries.
  Exit 0 written, 2 usage, 7 blocked (rows found so far are still written), 8 every search failed,
  10 no API key.
github_lane (new): GitHub REST API. Searches type:org in each --location, reads each org, keeps orgs whose
  blog is an own website. main(argv, *, transport, env): --location (repeatable), --csv OUT, --max-orgs
  (default 30); optional token env GITHUB_TOKEN sent as "Bearer"; exit 0, 2, 7 (rate limit), 8.
"""

import contextlib
import csv
import io
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote_plus, urlsplit

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import build_needed  # noqa: E402
import github_lane  # noqa: E402
import lane_import  # noqa: E402
import local_finder  # noqa: E402
import local_scoring  # noqa: E402
import search_lane  # noqa: E402

NOW = datetime(2026, 11, 18, 2, 0, tzinfo=UTC)
BRAVE_KEY = "brave-test-key-0123456789"
GOOGLE_KEY = "google-test-key-0123456789"


def brave_json(*results):
    return {"web": {"results": [{"title": t, "url": u, "description": d} for t, u, d in results]}}


class Transport:
    """Records every call; answers by the first rule whose text is in the decoded URL."""

    def __init__(self, rules):
        self.rules, self.calls = rules, []

    def __call__(self, url, headers):
        self.calls.append((url, dict(headers)))
        decoded = unquote_plus(url)
        for needle, answer in self.rules:
            if needle in decoded:
                if isinstance(answer, Exception):
                    raise answer
                return {"headers": {}, **answer}
        return {"status": 200, "json": {}, "headers": {}}


def read(path):
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


class LaneImportTests(unittest.TestCase):
    def test_round_trip_and_untrusted_rows_dropped(self):
        path = Path(tempfile.mkdtemp()) / "lane.csv"
        good = {"company": "Klinik Senyum", "website": "https://senyum.example/", "phone": "",
                "source": "brave-search", "source_url": "https://senyum.example/", "collected_at": NOW.isoformat(),
                "query": "dental clinic cheras"}
        rows = [good, {**good, "company": "Bad Source", "source": "made-up"},
                {**good, "company": "No Url", "source_url": "ftp://x.example/"},
                {**good, "company": "No Time", "collected_at": "yesterday"},
                {**good, "company": "No Site", "website": ""}]
        lane_import.write_lane_csv(path, rows)
        self.assertEqual(tuple(read(path)[0]), lane_import.HEADER)
        raws = lane_import.read_lane_csv(path, "dental")
        self.assertEqual([r["company"] for r in raws], ["Klinik Senyum"])
        self.assertIsNone(raws[0]["rating"])
        self.assertIsNone(raws[0]["review_count"])
        self.assertEqual(raws[0]["source_url"], "https://senyum.example/")
        self.assertEqual(lane_import.TRUSTED_SOURCES, {"brave-search", "google-cse", "linkedin-search", "github-api"})


class MapsOnlyRatingTests(unittest.TestCase):
    def lead(self, source, signals):
        return {"company": "Klinik Web", "source": source, "rating": None, "review_count": None,
                "website": "https://web.example/", "domain": "web.example", "signals": signals}

    def test_search_lead_gets_no_review_claims(self):
        self.assertEqual(local_scoring.MAPS_SOURCES, frozenset({"google-places", "gosom-maps-csv", "maps-cdp"}))
        lead = self.lead("brave-search", ["site: no booking link"])
        result = local_scoring.score_local_lead(lead, "dental")
        self.assertTrue(result.qualifies)
        self.assertEqual(result.pains, ["no online booking"])
        self.assertFalse(any("Google" in r for r in result.reasons))
        builds = build_needed.recommend({**lead, "lane": "clinic", "pains": result.pains})
        self.assertNotIn("review request flow", [b["build"] for b in builds])

    def test_maps_lead_still_scored_on_rating(self):
        self.assertIn("few reviews", local_scoring.score_local_lead(self.lead("maps-cdp", []), "dental").pains)

    def test_fail_reason_names_unchecked_rating(self):
        lead = self.lead("linkedin-search", [])
        self.assertFalse(local_scoring.score_local_lead(lead, "dental").qualifies)
        self.assertIn("rating not checked (source linkedin-search)", local_scoring.fail_reasons(lead, "dental"))


class SearchTests(unittest.TestCase):
    def test_brave_request_and_parse(self):
        t = Transport([("api.search.brave.com", {"status": 200, "json": brave_json(
            ("Klinik Senyum | Dentist Cheras", "https://senyum.example/about", "Family dentist"))})])
        results = search_lane.search("brave", "dental clinic cheras", transport=t, key=BRAVE_KEY)
        self.assertEqual(results, [{"title": "Klinik Senyum | Dentist Cheras", "url": "https://senyum.example/about",
                                    "snippet": "Family dentist"}])
        url, headers = t.calls[0]
        self.assertTrue(url.startswith("https://api.search.brave.com/res/v1/web/search?"))
        self.assertEqual(parse_qs(urlsplit(url).query)["q"], ["dental clinic cheras"])
        self.assertEqual(headers.get("X-Subscription-Token"), BRAVE_KEY)
        self.assertNotIn(BRAVE_KEY, url)

    def test_google_request_and_parse(self):
        t = Transport([("googleapis.com", {"status": 200, "json": {"items": [
            {"title": "Aircon Pro - KL", "link": "https://aircon.example/", "snippet": "Repairs"}]}})])
        results = search_lane.search("google", "aircon repair kl", transport=t, key=GOOGLE_KEY, cx="cx123")
        self.assertEqual(results[0]["url"], "https://aircon.example/")
        url, _ = t.calls[0]
        self.assertTrue(url.startswith("https://www.googleapis.com/customsearch/v1?"))
        query = parse_qs(urlsplit(url).query)
        self.assertEqual((query["cx"], query["q"]), (["cx123"], ["aircon repair kl"]))

    def test_blocked_and_errors_never_carry_the_key(self):
        for status, error in ((429, search_lane.Blocked), (403, search_lane.Blocked), (500, OSError)):
            with self.subTest(status=status):
                t = Transport([("googleapis.com", {"status": status, "json": {"error": {"message": "x"}}})])
                with self.assertRaises(error) as caught:
                    search_lane.search("google", "q", transport=t, key=GOOGLE_KEY, cx="cx123")
                self.assertNotIn(GOOGLE_KEY, str(caught.exception))
        self.assertTrue(issubclass(search_lane.Blocked, Exception))

    def test_web_rows_skip_directories_and_dedupe_hosts(self):
        results = [{"title": "Klinik Senyum | Dentist", "url": "https://www.senyum.example/team", "snippet": ""},
                   {"title": "Klinik Senyum - Contact", "url": "https://www.senyum.example/contact", "snippet": ""},
                   {"title": "Senyum | Facebook", "url": "https://www.facebook.com/senyum", "snippet": ""},
                   {"title": "Senyum - LinkedIn", "url": "https://my.linkedin.com/company/senyum", "snippet": ""},
                   {"title": "Top 10 dentists", "url": "https://www.yelp.com/search?x", "snippet": ""},
                   {"title": "Gigi Ceria – Klinik", "url": "http://gigiceria.example/", "snippet": ""}]
        rows = search_lane.web_rows(results, source="brave-search", query="dental cheras", now=NOW)
        self.assertEqual([(r["company"], r["website"]) for r in rows],
                         [("Klinik Senyum", "https://www.senyum.example/"), ("Gigi Ceria", "http://gigiceria.example/")])
        self.assertEqual(rows[0]["source_url"], "https://www.senyum.example/team")
        self.assertEqual(rows[0]["collected_at"], NOW.isoformat())
        self.assertEqual(rows[0]["query"], "dental cheras")

    def test_linkedin_rows_use_search_result_only(self):
        results = [{"title": "Klinik Senyum | LinkedIn", "url": "https://my.linkedin.com/company/klinik-senyum",
                    "snippet": "Dental clinic"},
                   {"title": "Jane Tan - Dentist - LinkedIn", "url": "https://my.linkedin.com/in/jane", "snippet": ""},
                   {"title": "No Site Co | LinkedIn", "url": "https://www.linkedin.com/company/nosite", "snippet": ""},
                   {"title": "Fake | LinkedIn", "url": "https://linkedin.com.evil.example/company/x", "snippet": ""}]
        sites = {"Klinik Senyum": "https://senyum.example/"}
        rows = search_lane.linkedin_rows(results, query="dental kl", now=NOW, find_website=sites.get)
        self.assertEqual([(r["company"], r["website"], r["source"]) for r in rows],
                         [("Klinik Senyum", "https://senyum.example/", "linkedin-search")])
        self.assertEqual(rows[0]["source_url"], "https://my.linkedin.com/company/klinik-senyum")


class SearchCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.queries = self.tmp / "q.txt"
        self.queries.write_text("dental clinic cheras\n\ndental clinic pj\n", encoding="utf-8")
        self.out = self.tmp / "out.csv"
        self.sleeps = []

    def run_cli(self, transport, *extra, env=None):
        argv = ["--provider", "brave", "--mode", "web", "--queries", str(self.queries), "--csv", str(self.out), *extra]
        with contextlib.redirect_stdout(io.StringIO()) as printed, contextlib.redirect_stderr(io.StringIO()) as err:
            code = search_lane.main(argv, transport=transport, sleep=self.sleeps.append,
                                    env={"BRAVE_SEARCH_API_KEY": BRAVE_KEY} if env is None else env,
                                    cred_reader=lambda target: None)
        text = printed.getvalue() + err.getvalue()
        self.assertNotIn(BRAVE_KEY, text)
        return code, text

    def test_web_run_writes_csv_and_pauses_between_searches(self):
        t = Transport([("cheras", {"status": 200, "json": brave_json(("Klinik A | Dentist", "https://a.example/", ""))}),
                       ("pj", {"status": 200, "json": brave_json(("Klinik B - PJ", "https://b.example/", ""))})])
        code, _ = self.run_cli(t)
        self.assertEqual(code, 0)
        self.assertEqual([r["company"] for r in read(self.out)], ["Klinik A", "Klinik B"])
        self.assertEqual(len(t.calls), 2)
        self.assertEqual(len(self.sleeps), 1)
        raws = lane_import.read_lane_csv(self.out, "dental")
        self.assertEqual({r["source"] for r in raws}, {"brave-search"})

    def test_block_stops_for_the_day_and_keeps_rows(self):
        t = Transport([("cheras", {"status": 200, "json": brave_json(("Klinik A | Dentist", "https://a.example/", ""))}),
                       ("pj", {"status": 429, "json": {}})])
        code, _ = self.run_cli(t)
        self.assertEqual(code, 7)
        self.assertEqual([r["company"] for r in read(self.out)], ["Klinik A"])

    def test_no_key_network_down_usage_and_cap(self):
        self.assertEqual(self.run_cli(Transport([]), env={})[0], 10)
        self.assertEqual(self.run_cli(Transport([("brave", OSError("down"))]))[0], 8)
        self.assertEqual(self.run_cli(Transport([]), "--max-queries", "0")[0], 2)
        t = Transport([("brave", {"status": 200, "json": brave_json()})])
        self.assertEqual(self.run_cli(t, "--max-queries", "1")[0], 0)
        self.assertEqual(len(t.calls), 1)

    def test_linkedin_mode_never_fetches_linkedin(self):
        t = Transport([("site:linkedin.com/company", {"status": 200, "json": brave_json(
                           ("Klinik Senyum | LinkedIn", "https://my.linkedin.com/company/klinik-senyum", ""))}),
                       ("Klinik Senyum", {"status": 200, "json": brave_json(
                           ("Klinik Senyum | Dentist KL", "https://senyum.example/", ""))})])
        argv = ["--provider", "brave", "--mode", "linkedin", "--queries", str(self.queries), "--csv", str(self.out),
                "--max-queries", "2"]
        with contextlib.redirect_stdout(io.StringIO()):
            code = search_lane.main(argv, transport=t, sleep=self.sleeps.append,
                                    env={"BRAVE_SEARCH_API_KEY": BRAVE_KEY}, cred_reader=lambda target: None)
        self.assertEqual(code, 0)
        self.assertEqual(len(t.calls), 2)  # one search for companies, one for the website: the cap holds
        for url, _ in t.calls:
            self.assertEqual(urlsplit(url).hostname, "api.search.brave.com")
        rows = read(self.out)
        self.assertEqual([(r["company"], r["website"], r["source"]) for r in rows],
                         [("Klinik Senyum", "https://senyum.example/", "linkedin-search")])


class GithubLaneTests(unittest.TestCase):
    def transport(self, *, search_status=200):
        rules = [("/search/users", {"status": search_status, "json": {"items": [
                    {"login": "acme-my", "type": "Organization"}, {"login": "nosite", "type": "Organization"},
                    {"login": "fbonly", "type": "Organization"}]}}),
                 ("/users/acme-my", {"status": 200, "json": {"login": "acme-my", "name": "Acme Digital Sdn Bhd",
                                                             "blog": "acme.example", "html_url": "https://github.com/acme-my"}}),
                 ("/users/nosite", {"status": 200, "json": {"login": "nosite", "name": None, "blog": "",
                                                            "html_url": "https://github.com/nosite"}}),
                 ("/users/fbonly", {"status": 200, "json": {"login": "fbonly", "name": "FB Only",
                                                            "blog": "https://facebook.com/fbonly",
                                                            "html_url": "https://github.com/fbonly"}})]
        return Transport(rules)

    def run_cli(self, transport, *extra, env=None):
        out = Path(tempfile.mkdtemp()) / "gh.csv"
        argv = ["--location", "Kuala Lumpur", "--csv", str(out), *extra]
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            code = github_lane.main(argv, transport=transport, env=env or {})
        return code, out, printed.getvalue()

    def test_orgs_with_own_site_become_rows(self):
        t = self.transport()
        code, out, _ = self.run_cli(t)
        self.assertEqual(code, 0)
        rows = read(out)
        self.assertEqual([(r["company"], r["website"], r["source"], r["source_url"]) for r in rows],
                         [("Acme Digital Sdn Bhd", "https://acme.example/", "github-api", "https://github.com/acme-my")])
        search_url, headers = t.calls[0]
        self.assertEqual(urlsplit(search_url).hostname, "api.github.com")
        query = parse_qs(urlsplit(search_url).query)["q"][0]
        self.assertIn("type:org", query)
        self.assertIn('location:"Kuala Lumpur"', query)
        self.assertEqual(headers.get("X-GitHub-Api-Version"), "2022-11-28")
        self.assertNotIn("Authorization", headers)
        self.assertTrue(all(urlsplit(u).hostname == "api.github.com" for u, _ in t.calls))

    def test_token_sent_but_never_printed(self):
        t = self.transport()
        code, _, printed = self.run_cli(t, env={"GITHUB_TOKEN": "ghp_testtoken0123456789"})
        self.assertEqual(code, 0)
        self.assertEqual(t.calls[0][1].get("Authorization"), "Bearer ghp_testtoken0123456789")
        self.assertNotIn("ghp_testtoken0123456789", printed)

    def test_rate_limit_exit_7_network_8_usage_2(self):
        self.assertEqual(self.run_cli(self.transport(search_status=403))[0], 7)
        self.assertEqual(self.run_cli(Transport([("github", OSError("down"))]))[0], 8)
        self.assertEqual(self.run_cli(self.transport(), "--max-orgs", "0")[0], 2)
        t = self.transport()
        self.assertEqual(self.run_cli(t, "--max-orgs", "1")[0], 0)
        self.assertEqual(sum("/users/" in u and "/search/" not in u for u, _ in t.calls), 1)


class FinderLaneCsvTests(unittest.TestCase):
    def test_lane_csv_feeds_the_finder_without_review_claims(self):
        tmp = Path(tempfile.mkdtemp())
        lane = tmp / "lane.csv"
        lane_import.write_lane_csv(lane, [{"company": "Klinik Web", "website": "https://web.example/", "phone": "",
                                           "source": "brave-search", "source_url": "https://web.example/",
                                           "collected_at": NOW.isoformat(), "query": "dental cheras"}])
        pages = tmp / "pages.json"
        pages.write_text(json.dumps({"https://web.example/": "<p>hello@web.example</p>"}), encoding="utf-8")
        suppression = tmp / "suppression.txt"
        suppression.write_text("", encoding="utf-8")
        argv = ["--lane-csv", f"dental={lane}", "--pages", str(pages), "--date", "2026-11-18", "--out", str(tmp / "out"),
                "--ledger", str(tmp / "offered.json"), "--suppression", str(suppression)]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(local_finder.main(argv), 0)
        top = json.loads((tmp / "out" / "2026-11-18" / "daily-top.json").read_text(encoding="utf-8"))["niches"]["dental"]["top"]
        self.assertEqual([(t["company"], t["source"], t["email"]) for t in top],
                         [("Klinik Web", "brave-search", "hello@web.example")])
        self.assertFalse(any("Google" in r for r in top[0]["reasons"]))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(local_finder.main(["--lane-csv", "nosuchniche=x.csv", "--suppression", str(suppression)]), 2)


if __name__ == "__main__":
    unittest.main()
