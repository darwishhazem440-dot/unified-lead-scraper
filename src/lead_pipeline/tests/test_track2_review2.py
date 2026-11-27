"""Regression tests for review cycle 2 (Sol, 2026-11-17-leads-finder-r2b). Written before the fixes."""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import lead_schema as ls  # noqa: E402
import local_drafts  # noqa: E402
import local_finder  # noqa: E402
import places_source as ps  # noqa: E402
import robots  # noqa: E402
import site_email  # noqa: E402
import site_signals  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures" / "local"
MYT = timezone(timedelta(hours=8))
NOW = datetime(2026, 11, 17, 10, 0, tzinfo=MYT)
KEY = "AIza" + "x" * 35


def quiet():
    return contextlib.redirect_stdout(io.StringIO())


def fetcher(pages, finals=None):
    """pages: url -> body (str) or status (int). finals: url -> final_url after a redirect."""
    finals = finals or {}

    def fetch(url):
        value = pages.get(url, 404)
        status, body = (value, "") if isinstance(value, int) else (200, value)
        return {"status": status, "body": body, "final_url": finals.get(url, url), "headers": {}, "seconds": 0.1}
    return fetch


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)


class SharedPhoneSuppressionTests(Base):
    """High: a suppressed phone stays suppressed even when it is shared and dropped as a contact."""

    def test_suppressed_shared_phone_is_never_listed(self):
        raws, pages = [], {}
        for i in range(3):
            host = f"klinik{i}.example"
            raws.append({"company": f"Klinik Gigi {i}", "source": "google-places",
                         "source_url": f"https://maps.google.com/?cid={i}", "website": f"https://{host}/",
                         "phone": "03-9100 5555", "rating": 3.5, "review_count": 10, "place_id": f"ChIJp{i}"})
            pages[f"https://{host}/"] = f'<p>Email <a href="mailto:hi@{host}">hi@{host}</a></p>'
        suppressed = {f"tel:{ls.normalize_phone('03-9100 5555')}"}
        report = local_finder.find_daily(niches=["dental"], areas=[], search=None, fetch_page=fetcher(pages),
                                         ledger_path=self.tmp / "offered.json", now=NOW, suppressed=suppressed,
                                         raw_sources={"dental": raws})
        self.assertEqual(report["niches"]["dental"]["top"], [])
        self.assertEqual(report["niches"]["dental"]["suppressed"], 3)


class RobotsRedirectTests(unittest.TestCase):
    """High: a redirect destination is held to its own host's robots.txt."""

    def test_redirect_to_disallowed_host_is_blocked(self):
        pages = {"https://a.example/robots.txt": "User-agent: *\nAllow: /",
                 "https://a.example/go": "<p>moved</p>",
                 "https://b.example/robots.txt": "User-agent: *\nDisallow: /private"}
        fetch_page = fetcher(pages, {"https://a.example/go": "https://b.example/private"})
        guarded = robots.guarded_fetch(fetch_page, robots.RobotsGuard(fetch_page), min_interval=0)
        with self.assertRaises(robots.RobotsBlocked):
            guarded("https://a.example/go")

    def test_redirect_to_disallowed_path_on_same_host_is_blocked(self):
        pages = {"https://a.example/robots.txt": "User-agent: *\nDisallow: /private", "https://a.example/go": "x"}
        fetch_page = fetcher(pages, {"https://a.example/go": "https://a.example/private/page"})
        guarded = robots.guarded_fetch(fetch_page, robots.RobotsGuard(fetch_page), min_interval=0)
        with self.assertRaises(robots.RobotsBlocked):
            guarded("https://a.example/go")

    def test_allowed_redirect_still_returns_the_page(self):
        pages = {"https://a.example/robots.txt": "User-agent: *\nAllow: /", "https://a.example/go": "<p>ok</p>",
                 "https://b.example/robots.txt": 404}
        fetch_page = fetcher(pages, {"https://a.example/go": "https://b.example/landing"})
        guarded = robots.guarded_fetch(fetch_page, robots.RobotsGuard(fetch_page), min_interval=0)
        self.assertEqual(guarded("https://a.example/go")["body"], "<p>ok</p>")


class RobotsRfcTests(unittest.TestCase):
    """Medium: RFC 9309 matching (longest match wins, allow on ties, wildcards, merged groups)."""

    def allowed(self, txt, path):
        fetch_page = fetcher({"https://h.example/robots.txt": txt})
        return robots.RobotsGuard(fetch_page).allowed("https://h.example" + path)

    def test_longest_match_wins(self):
        txt = "User-agent: *\nAllow: /\nDisallow: /private"
        self.assertFalse(self.allowed(txt, "/private/x"))
        self.assertTrue(self.allowed(txt, "/public"))
        txt = "User-agent: *\nDisallow: /shop\nAllow: /shop/contact"
        self.assertTrue(self.allowed(txt, "/shop/contact"))
        self.assertFalse(self.allowed(txt, "/shop/cart"))

    def test_tie_allows(self):
        self.assertTrue(self.allowed("User-agent: *\nDisallow: /a\nAllow: /a", "/a"))

    def test_wildcards_and_end_anchor(self):
        txt = "User-agent: *\nDisallow: /*.pdf$\nDisallow: /tmp*/x"
        self.assertFalse(self.allowed(txt, "/files/a.pdf"))
        self.assertTrue(self.allowed(txt, "/files/a.pdf.html"))
        self.assertFalse(self.allowed(txt, "/tmp123/x"))

    def test_specific_group_beats_star_and_groups_merge(self):
        txt = ("User-agent: *\nDisallow: /\n\nUser-agent: KedaiWebSiteCheck\nDisallow: /a\n\n"
               "User-agent: kedaiwebsitecheck\nDisallow: /b\n")
        self.assertTrue(self.allowed(txt, "/c"))
        self.assertFalse(self.allowed(txt, "/a"))
        self.assertFalse(self.allowed(txt, "/b"))

    def test_empty_disallow_allows_all(self):
        self.assertTrue(self.allowed("User-agent: *\nDisallow:", "/anything"))


class FixtureStateGuardTests(Base):
    """Medium: no fixture run may point any state file or output inside the live state folder."""

    def run_main(self, extra):
        live = self.tmp / "live"
        with mock.patch.object(local_finder, "STATE_DIR", live), quiet():
            code = local_finder.main(["--fixtures", str(FIX), "--date", "2026-11-17"] + extra)
        return code, live

    def test_fixture_ledger_in_live_state_refused(self):
        code, live = self.run_main(["--out", str(self.tmp / "out"), "--ledger", str(self.tmp / "live" / "offered.json")])
        self.assertEqual(code, 2)
        self.assertFalse(live.exists())

    def test_fixture_usage_in_live_state_refused(self):
        code, live = self.run_main(["--out", str(self.tmp / "out"),
                                    "--usage", str(self.tmp / "live" / "places-usage.json")])
        self.assertEqual(code, 2)
        self.assertFalse(live.exists())

    def test_fixture_out_below_live_state_refused(self):
        code, live = self.run_main(["--out", str(self.tmp / "live" / "sub")])
        self.assertEqual(code, 2)
        self.assertFalse(live.exists())


class LiveLedgerTests(Base):
    """Medium: live runs always use the one shared offered ledger."""

    def test_live_refuses_a_custom_ledger(self):
        (self.tmp / "supp.txt").write_text("", encoding="utf-8")
        no_network = mock.Mock(side_effect=AssertionError("live transport called"))
        argv = ["--live", "--ledger", str(self.tmp / "fresh.json"), "--date", "2026-11-17",
                "--out", str(self.tmp / "out"), "--suppression", str(self.tmp / "supp.txt")]
        with mock.patch.object(ps, "load_api_key", return_value=KEY), \
                mock.patch.object(ps, "live_transport", no_network), \
                mock.patch.object(local_finder, "STATE_DIR", self.tmp / "state"), quiet(), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(local_finder.main(argv), 2)
        self.assertFalse((self.tmp / "fresh.json").exists())
        self.assertFalse((self.tmp / "state").exists())
        no_network.assert_not_called()


class OffSiteFitTests(unittest.TestCase):
    """Medium: law fit words only count from a page that is still on the firm's own site."""

    def test_redirected_homepage_gives_no_fit_signals(self):
        lead = ls.make_lead({"company": "Tetuan Ujian & Co", "source": "google-places",
                             "source_url": "https://maps.google.com/?cid=9", "website": "https://ujianlaw.example/",
                             "place_id": "ChIJlaw"}, now=NOW)
        fetch = fetcher({"https://ujianlaw.example/": "<p>Personal injury and medical negligence lawyers</p>"},
                        {"https://ujianlaw.example/": "https://lawyer-directory.example/list"})
        local_finder._enrich(lead, fetch, 2026, "law")
        self.assertFalse([s for s in lead.get("signals") or [] if s.startswith("fit: ")])
        self.assertNotIn(site_signals.NO_BOOKING, lead.get("signals") or [])


class NestedBlockCreditTests(unittest.TestCase):
    """Medium: a credit in an outer block still covers an address wrapped in an inner block."""

    def test_credit_in_outer_block_covers_inner_block(self):
        body = ('<footer>Website designed by <div><a href="mailto:studio.dev@gmail.com">studio.dev@gmail.com</a>'
                '</div></footer>')
        found = site_email.find_published_email("https://senyum.example/",
                                                fetcher({"https://senyum.example/": body}), year=2026)
        self.assertIsNone(found["email"])

    def test_own_block_after_unrelated_text_is_kept(self):
        body = ('<footer><p>Website designed by Studio</p><div>Contact us: '
                '<a href="mailto:hi@senyum.example">hi@senyum.example</a></div></footer>')
        found = site_email.find_published_email("https://senyum.example/",
                                                fetcher({"https://senyum.example/": body}), year=2026)
        self.assertEqual(found["email"], "hi@senyum.example")


class RetentionDateTests(Base):
    """Medium: the retention sweep uses the real Malaysian date, never --date."""

    def test_future_date_does_not_delete_recent_folders(self):
        out = self.tmp / "out"
        recent = (datetime.now(MYT).date() - timedelta(days=5)).isoformat()
        (out / recent).mkdir(parents=True)
        (out / recent / "daily-top.json").write_text("{}", encoding="utf-8")
        argv = ["--fixtures", str(FIX), "--date", "2030-06-01", "--out", str(out)]
        with quiet():
            self.assertEqual(local_finder.main(argv), 0)
        self.assertTrue((out / recent).exists())


class HonestHookTests(unittest.TestCase):
    """Medium: a missing link is reported as not found, never as a fact about the whole website."""

    def lead(self, signals):
        return {"company": "Klinik Gigi Senyum", "niche": "dental", "lane": "clinic", "rating": 4.8,
                "review_count": 300, "signals": signals, "email": "hi@senyum.example",
                "email_source_url": "https://senyum.example/", "source_url": "https://maps.google.com/?cid=1"}

    def test_no_booking_hook_says_not_found(self):
        text = local_drafts.hook(self.lead([site_signals.NO_BOOKING]))
        self.assertIn("could not find", text.lower())
        self.assertNotIn("has no", text.lower())

    def test_no_whatsapp_hook_says_not_found(self):
        text = local_drafts.hook(self.lead([site_signals.NO_WHATSAPP]))
        self.assertIn("could not find", text.lower())
        self.assertNotIn("has no", text.lower())

    def test_draft_still_valid(self):
        draft = local_drafts.draft_for(self.lead([site_signals.NO_BOOKING]), sign_off="Alex")
        self.assertIsNotNone(draft)
        self.assertFalse(local_drafts.style_problems(draft["body"]))


class LedgerDoneTodayTests(Base):
    """Medium: when the shared ledger already lists every requested niche today, exit 3 and write nothing."""

    def test_all_niches_done_in_ledger_exits_3(self):
        out = self.tmp / "out"
        out.mkdir()
        today = datetime.now(MYT).date().isoformat()
        (out / "offered.json").write_text(json.dumps({"offered": {}, "days": {today: ["dental"]}}), encoding="utf-8")
        argv = ["--fixtures", str(FIX), "--niche", "dental", "--date", today, "--out", str(out)]
        with quiet():
            self.assertEqual(local_finder.main(argv), 3)
        self.assertFalse((out / today / "daily-top.json").exists())


if __name__ == "__main__":
    unittest.main()
