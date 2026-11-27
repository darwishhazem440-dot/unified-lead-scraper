"""Regression tests for review round 1 (Sol + python-reviewer) on the local finder.

Each test names the finding it pins. Written before the fixes; they fail on de9eba1.
"""
import contextlib
import io
import json
import re
import shutil
import socket
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import gosom_import  # noqa: E402
import local_finder  # noqa: E402
import places_source as ps  # noqa: E402
import runner_core  # noqa: E402
import site_email  # noqa: E402
import site_health  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures" / "local"
MYT = timezone(timedelta(hours=8))
NOW = datetime(2026, 11, 17, 10, 0, tzinfo=MYT)
KEY = "AIza" + "x" * 35


def quiet():
    return contextlib.redirect_stdout(io.StringIO())


def page_fetch(pages):
    def fetch(url):
        if url in pages:
            return {"status": 200, "body": pages[url], "final_url": url, "headers": {}, "seconds": 0.1}
        return {"status": 404, "body": "", "final_url": url, "headers": {}, "seconds": 0.1}
    return fetch


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)


class BudgetClockTests(Base):
    """Sol high 1: every page reservation uses the time it is made, not the run start."""

    def test_each_page_reserves_at_its_own_time(self):
        times = iter([datetime(2026, 11, 16, 23, 59, 59, tzinfo=MYT), datetime(2026, 11, 17, 0, 0, 1, tzinfo=MYT)])
        pages = iter([{"places": [], "nextPageToken": "t2"}, {"places": []}])
        budget = ps.RequestBudget(self.tmp / "usage.json")
        ps.search_places("dental clinic", ps.Area("Cheras", 3.0, 101.7, 5000), api_key=KEY,
                         transport=lambda url, headers, body: next(pages), budget=budget,
                         now=lambda: next(times), max_pages=2)
        state = json.loads((self.tmp / "usage.json").read_text(encoding="utf-8"))
        self.assertEqual(state["day"], "2026-11-17")
        self.assertEqual((state["day_count"], state["month_count"]), (1, 2))

    def test_find_daily_hands_search_a_clock_when_given_one(self):
        seen = []

        def search(text, area, now):
            seen.append(now)
            return []

        local_finder.find_daily(niches=["dental"], areas=[local_finder.DEFAULT_AREA], search=search,
                                fetch_page=page_fetch({}), ledger_path=self.tmp / "offered.json", now=NOW,
                                suppressed=set(), clock=lambda: NOW)
        self.assertTrue(seen and all(callable(item) for item in seen))


class LedgerCommitTests(Base):
    """Sol high 2: a list is never left published when offered.json could not be saved."""

    def test_ledger_write_failure_withdraws_the_list(self):
        out = self.tmp / "out"
        real = runner_core.atomic_write_json

        def failing(path, data, *a, **kw):
            if Path(path).name == "offered.json":
                raise OSError("disk full")
            return real(path, data, *a, **kw)

        argv = ["--fixtures", str(FIX), "--date", "2026-11-17", "--out", str(out)]
        with mock.patch.object(runner_core, "atomic_write_json", side_effect=failing), quiet():
            code = local_finder.main(argv)
        self.assertEqual(code, 6)
        day = out / "2026-11-17"
        for name in ("daily-top.json", "daily-top.md", "drafts.json"):
            self.assertFalse((day / name).exists(), name)


class SuppressionTests(Base):
    """Sol high 3: real rows from a gosom CSV need the suppression list even in a fixtures run."""

    def test_fixtures_plus_gosom_csv_needs_suppression(self):
        argv = ["--fixtures", str(FIX), "--gosom-csv", f"gym={FIX / 'gosom-sample.csv'}",
                "--date", "2026-11-17", "--out", str(self.tmp / "out"),
                "--suppression", str(self.tmp / "missing.txt")]
        with quiet():
            self.assertEqual(local_finder.main(argv), 2)
        argv = argv[:-2]  # default suppression path under --out does not exist either
        with quiet():
            self.assertEqual(local_finder.main(argv), 2)


class NoRedirectTests(Base):
    """Sol high 4: the Places call never follows a redirect, so the key header cannot travel (no sockets)."""

    def test_live_transport_opener_refuses_redirects(self):
        built = []

        class FakeOpener:
            def open(self, request, timeout=None):
                raise urllib.error.HTTPError(request.full_url, 302, "Found", {}, None)

        def build_opener(*handlers):
            built.extend(handlers)
            return FakeOpener()

        with mock.patch("urllib.request.build_opener", side_effect=build_opener),                 mock.patch("urllib.request.urlopen", side_effect=AssertionError("urlopen follows redirects")):
            with self.assertRaises(ps.PlacesHTTPError):
                ps.live_transport(ps.ENDPOINT, {"X-Goog-Api-Key": KEY}, {"textQuery": "x"}, timeout=5)
        redirectors = [h for h in built if isinstance(h, urllib.request.HTTPRedirectHandler)]
        self.assertTrue(redirectors)
        req = urllib.request.Request(ps.ENDPOINT, data=b"{}", headers={"X-Goog-Api-Key": KEY}, method="POST")
        for handler in redirectors:
            self.assertIsNone(handler.redirect_request(req, None, 302, "Found", {}, "https://elsewhere.example/"))


class MarkdownEscapeTests(unittest.TestCase):
    """Sol medium 5: names from listings cannot inject links, images or HTML into daily-top.md."""

    def test_md_escapes_links_images_and_html(self):
        out = local_finder._md("[Click](https://evil.example) ![x](https://t.example/p.png) <script>&")
        self.assertNotIn("<", out)
        self.assertNotIn(">", out)
        self.assertIsNone(re.search(r"(?<!\\)[\[\]]", out))
        self.assertNotIn("](", out)

    def test_plain_names_stay_readable(self):
        self.assertEqual(local_finder._md("Klinik Gigi Senyum Cheras"), "Klinik Gigi Senyum Cheras")


class NestedCreditTests(unittest.TestCase):
    """Sol medium 6: a designer address inside a credit link is still the designer's."""

    def test_credit_link_address_is_ignored(self):
        body = '<p>Website by <a href="mailto:studio.dev@gmail.com">studio.dev@gmail.com</a></p>'
        found = site_email.find_published_email("https://senyum.example/",
                                                page_fetch({"https://senyum.example/": body}), year=2026)
        self.assertIsNone(found["email"])

    def test_clinic_address_after_a_credit_element_is_kept(self):
        body = ('<p>Site by Studio</p><p>Email: <a href="mailto:hi@senyum.example">hi@senyum.example</a></p>')
        found = site_email.find_published_email("https://senyum.example/",
                                                page_fetch({"https://senyum.example/": body}), year=2026)
        self.assertEqual(found["email"], "hi@senyum.example")


class FixtureOutTests(Base):
    """Reviewer: a fixtures run without --out never touches the live state folder."""

    def test_fixtures_default_out_is_not_live_state(self):
        live = self.tmp / "data" / "local-finder"
        with mock.patch.object(local_finder, "ROOT", self.tmp), mock.patch.object(local_finder, "STATE_DIR", live), \
                quiet():
            self.assertEqual(local_finder.main(["--fixtures", str(FIX), "--date", "2026-11-17"]), 0)
        self.assertFalse(live.exists())
        self.assertTrue((self.tmp / "data" / "local-finder-fixtures" / "2026-11-17" / "daily-top.json").exists())

    def test_fixtures_into_live_state_is_refused(self):
        live = self.tmp / "data" / "local-finder"
        with mock.patch.object(local_finder, "STATE_DIR", live), quiet():
            code = local_finder.main(["--fixtures", str(FIX), "--date", "2026-11-17", "--out", str(live)])
        self.assertEqual(code, 2)
        self.assertFalse((live / "offered.json").exists())


class FailedRunTests(Base):
    """Reviewer: when every Places search fails, no done marker is written, so the day can be retried."""

    def test_all_searches_failed_leaves_no_marker(self):
        def broken(text, area, now):
            raise OSError("Places request failed (URLError)")

        out = self.tmp / "out"
        argv = ["--fixtures", str(FIX), "--date", "2026-11-17", "--out", str(out)]
        with mock.patch.object(local_finder, "make_places_search", return_value=broken), quiet():
            code = local_finder.main(argv)
        self.assertEqual(code, 5)
        self.assertFalse((out / "2026-11-17" / "daily-top.json").exists())
        self.assertFalse((out / "offered.json").exists())


class DoneTodayTests(Base):
    """Reviewer: niches already listed today cost no Places requests."""

    def test_done_niche_is_not_searched(self):
        ledger = self.tmp / "offered.json"
        ledger.write_text(json.dumps({"offered": {}, "days": {"2026-11-17": ["dental"]}}), encoding="utf-8")
        queries = []

        def search(text, area, now):
            queries.append(text)
            return []

        local_finder.find_daily(niches=["dental", "aesthetic"], areas=[local_finder.DEFAULT_AREA], search=search,
                                fetch_page=page_fetch({}), ledger_path=ledger, now=NOW, suppressed=set())
        self.assertTrue(queries)
        self.assertFalse(any(q.startswith("dental clinic") for q in queries))


class LiveUsageTests(Base):
    """Reviewer: a live run always counts against the one shared usage file."""

    def test_live_refuses_a_custom_usage_file(self):
        usage = self.tmp / "fresh-usage.json"
        (self.tmp / "supp.txt").write_text("", encoding="utf-8")
        argv = ["--live", "--usage", str(usage), "--date", "2026-11-17", "--out", str(self.tmp / "out"),
                "--suppression", str(self.tmp / "supp.txt")]
        no_network = mock.Mock(side_effect=AssertionError("live transport called"))
        with mock.patch.object(ps, "load_api_key", return_value=KEY), \
                mock.patch.object(ps, "live_transport", no_network), \
                mock.patch.object(local_finder, "STATE_DIR", self.tmp / "state"), quiet(), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(local_finder.main(argv), 2)
        self.assertFalse(usage.exists())
        self.assertFalse((self.tmp / "state").exists())
        no_network.assert_not_called()


class DnsTests(unittest.TestCase):
    """Reviewer: a temporary DNS failure is not scored as 'domain does not resolve'."""

    def test_temporary_failure_is_not_dns(self):
        for err in (socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"),
                    urllib.error.URLError(socket.gaierror(11002, "getaddrinfo failed"))):
            self.assertNotEqual(site_health.classify_error(err)[0], "dns", err)

    def test_unknown_host_is_dns(self):
        for err in (socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
                    urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed"))):
            self.assertEqual(site_health.classify_error(err)[0], "dns", err)


class GosomNumberTests(Base):
    """Reviewer: NaN or infinite ratings from a CSV never reach scoring."""

    def test_non_finite_rating_is_rejected(self):
        header = (FIX / "gosom-sample.csv").read_text(encoding="utf-8").splitlines()[0]
        rows = [header,
                "1,https://www.google.com/maps/place/A/data=x,Gym A,Gym,1 Jalan A,https://a.example/,03-9100 1111,"
                "12,NaN,ChIJa,,",
                "2,https://www.google.com/maps/place/B/data=y,Gym B,Gym,2 Jalan B,https://b.example/,03-9100 2222,"
                "inf,4.1,ChIJb,,"]
        path = self.tmp / "g.csv"
        path.write_text("\n".join(rows) + "\n", encoding="utf-8")
        for row in gosom_import.read_gosom_csv(path, "gym"):
            for field in ("rating", "review_count"):
                value = row.get(field)
                self.assertTrue(value is None or value == value and abs(value) != float("inf"), (field, value))


class MailKeyTests(Base):
    """Reviewer test gap: an email already offered under another listing is not offered again."""

    def test_email_offered_before_is_not_listed(self):
        ledger = self.tmp / "offered.json"
        ts = NOW.timestamp() - 3600
        ledger.write_text(json.dumps({"offered": {"mail:hi@senyum.example": ts}, "days": {}}), encoding="utf-8")
        raws = [{"company": "Klinik Gigi Senyum Baru", "source": "google-places",
                 "source_url": "https://maps.google.com/?cid=42", "website": "https://senyum.example/",
                 "rating": 3.6, "review_count": 9, "place_id": "ChIJnew42"}]
        pages = {"https://senyum.example/": '<p>Email: <a href="mailto:hi@senyum.example">hi@senyum.example</a></p>'}
        report = local_finder.find_daily(niches=["dental"], areas=[], search=None, fetch_page=page_fetch(pages),
                                         ledger_path=ledger, now=NOW, suppressed=set(),
                                         raw_sources={"dental": raws})
        self.assertEqual(report["niches"]["dental"]["top"], [])


if __name__ == "__main__":
    unittest.main()
