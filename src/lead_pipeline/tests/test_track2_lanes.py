"""Contract tests for Track 2 slice L (lanes, drafts, retention, finder wiring), written before the build, 2026-11-17.

Modules under test:
- local_scoring: new niches (law, plumber, electrician, pest_control, cleaning, restaurant), a lane per niche,
  fit words (law qualifies only on a fit hit), booking / WhatsApp pains for the lanes that take bookings.
- local_drafts (new): one short, honest draft per emailable lead with a true hook; never sends.
- retention (new): day lists older than 30 days removed; mail: keys older than 90 days pruned from the ledger.
- local_finder: area presets, robots-guarded live fetch, shared-contact filter, source guard, drafts.json,
  retention sweep on every run.
Site helpers (site_signals, robots) come from slice S. No test touches the network.
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import lead_schema as ls  # noqa: E402
import local_drafts  # noqa: E402
import local_finder  # noqa: E402
import local_scoring  # noqa: E402
import outreach  # noqa: E402
import places_source as ps  # noqa: E402
import retention  # noqa: E402
import robots  # noqa: E402
import site_signals  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures" / "local"
NOW = datetime(2026, 11, 17, 1, 0, tzinfo=UTC)


def lead(**over):
    raw = {"company": "Tetuan Ujian & Co", "source": "google-places", "source_url": "https://maps.google.com/?cid=9",
           "website": "https://ujianlaw.example/", "rating": 4.8, "review_count": 120, "place_id": "ChIJlaw"}
    raw.update(over)
    return ls.make_lead(raw, now=NOW)


class LaneTests(unittest.TestCase):
    def test_new_niches_and_lanes(self):
        lanes = {name: niche.lane for name, niche in local_scoring.NICHES.items()}
        self.assertEqual(lanes["dental"], "clinic")
        self.assertEqual(lanes["aesthetic"], "clinic")
        self.assertEqual(lanes["law"], "law")
        self.assertEqual(lanes["restaurant"], "food")
        self.assertEqual(lanes["gym"], "fitness")
        for home in ("aircon", "plumber", "electrician", "pest_control", "cleaning"):
            self.assertEqual(lanes[home], "home", home)
        for niche in local_scoring.NICHES.values():
            self.assertTrue(niche.queries)

    def test_daily_query_count_fits_the_daily_cap(self):
        total = sum(len(n.queries) for n in local_scoring.NICHES.values()) * local_finder.DEFAULT_MAX_PAGES
        self.assertLessEqual(total, ps.DEFAULT_DAILY_CAP)

    def test_law_qualifies_only_on_fit(self):
        strong_firm = lead(signals=[])
        self.assertFalse(local_scoring.score_local_lead(strong_firm, "law").qualifies)
        weak_unfit = lead(rating=3.1, review_count=4, signals=[])
        self.assertFalse(local_scoring.score_local_lead(weak_unfit, "law").qualifies)
        fit = lead(signals=["fit: personal injury", "fit: medical negligence"])
        result = local_scoring.score_local_lead(fit, "law")
        self.assertTrue(result.qualifies)
        self.assertIn("handles injury or negligence cases", result.pains)
        self.assertTrue(any("personal injury" in r for r in result.reasons))

    def test_law_fit_words_cover_malaysian_terms(self):
        words = local_scoring.NICHES["law"].fit_words
        for word in ("personal injury", "running down", "medical negligence", "accident claim"):
            self.assertIn(word, words)

    def test_booking_and_whatsapp_are_pains_for_booking_lanes(self):
        base = dict(company="Klinik Gigi Ok", website="https://okgigi.example/", rating=4.9, review_count=400,
                    place_id="ChIJok")
        good = lead(**base, signals=[])
        self.assertFalse(local_scoring.score_local_lead(good, "dental").qualifies)
        no_book = lead(**base, signals=[site_signals.NO_BOOKING])
        result = local_scoring.score_local_lead(no_book, "dental")
        self.assertTrue(result.qualifies)
        self.assertIn("no online booking", result.pains)
        no_wa = lead(**base, signals=[site_signals.NO_WHATSAPP])
        self.assertIn("no whatsapp chat", local_scoring.score_local_lead(no_wa, "restaurant").pains)
        # law firms are not judged on booking or WhatsApp
        self.assertFalse(local_scoring.score_local_lead(lead(signals=[site_signals.NO_BOOKING,
                                                                      site_signals.NO_WHATSAPP]), "law").qualifies)


class DraftTests(unittest.TestCase):
    def emailable(self, niche, **over):
        base = dict(email="hello@ujianlaw.example", email_source_url="https://ujianlaw.example/contact",
                    signals=["fit: personal injury"])
        base.update(over)
        item = lead(**base)
        item.update(niche=niche, lane=local_scoring.NICHES[niche].lane)
        result = local_scoring.score_local_lead(item, niche)
        item.update(score=result.score, reasons=result.reasons, pains=result.pains)
        return item

    def test_law_draft_is_short_honest_and_cites_source(self):
        draft = local_drafts.draft_for(self.emailable("law"), sign_off="Alex")
        self.assertEqual(draft["to"], "hello@ujianlaw.example")
        self.assertEqual(outreach.validate_email_style(draft["subject"], draft["body"]), [])
        self.assertEqual(local_drafts.style_problems(draft["body"]), [])
        self.assertIn("personal injury", draft["body"].lower())  # the hook is a fact from their own site
        self.assertIn("https://ujianlaw.example/contact", draft["body"])
        self.assertIn(outreach.OPT_OUT_LINE, draft["body"])
        for key in ("lead_id", "lane", "niche", "email_source_url", "source_url", "template"):
            self.assertIn(key, draft)
        self.assertEqual(draft["status"], "draft-needs-approval")

    def test_clinic_hooks_use_real_facts(self):
        item = self.emailable("dental", company="Klinik Gigi Senyum", website="https://senyum.example/",
                              email="hi@senyum.example", email_source_url="https://senyum.example/",
                              rating=3.8, review_count=40, place_id="ChIJs", signals=[site_signals.NO_BOOKING])
        draft = local_drafts.draft_for(item, sign_off="Alex")
        self.assertTrue("3.8" in draft["body"] or "book" in draft["body"].lower())
        self.assertEqual(outreach.validate_email_style(draft["subject"], draft["body"]), [])

    def test_no_hook_or_no_email_means_no_draft(self):
        self.assertIsNone(local_drafts.draft_for(self.emailable("law", email=None), sign_off="Alex"))
        item = self.emailable("law")
        item["pains"], item["signals"] = [], []
        self.assertIsNone(local_drafts.draft_for(item, sign_off="Alex"))

    def test_banned_phrases_and_curly_quotes_flagged(self):
        self.assertTrue(local_drafts.style_problems("I hope this email finds you well."))
        self.assertTrue(local_drafts.style_problems("We leverage cutting-edge tools."))
        self.assertTrue(local_drafts.style_problems("It’s simple."))
        self.assertEqual(local_drafts.style_problems("Your site has no booking link."), [])

    def test_drafts_module_cannot_send(self):
        source = (BUILD / "local_drafts.py").read_text(encoding="utf-8")
        for word in ("smtplib", "send_message", "sendmail", "check_send", "urlopen"):
            self.assertNotIn(word, source)


class RetentionTests(unittest.TestCase):
    def test_old_day_lists_removed_other_folders_kept(self):
        out = Path(tempfile.mkdtemp())
        for name in ("2026-10-01", "2026-10-20", "2026-11-16", "notes"):
            (out / name).mkdir()
            (out / name / "daily-top.json").write_text("{}", encoding="utf-8")
        removed = retention.sweep_lists(out, NOW.date(), keep_days=30)
        self.assertEqual(removed, ["2026-10-01"])
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["2026-10-20", "2026-11-16", "notes"])

    def test_mail_keys_pruned_after_90_days_place_keys_kept(self):
        old = (NOW - timedelta(days=91)).timestamp()
        fresh = (NOW - timedelta(days=10)).timestamp()
        ledger = {"offered": {"mail:a@x.example": old, "mail:b@y.example": fresh, "place:ChIJ1": old,
                              "dom:x.example": old}, "days": {"2026-07-01": ["dental"], "2026-11-16": ["dental"]}}
        pruned = retention.prune_ledger(ledger, NOW, mail_days=90, day_days=30)
        self.assertEqual(pruned, 1)
        self.assertEqual(set(ledger["offered"]), {"mail:b@y.example", "place:ChIJ1", "dom:x.example"})
        self.assertEqual(set(ledger["days"]), {"2026-11-16"})


class FinderWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_area_presets_cover_klang_valley(self):
        for name in ("cheras", "pj", "kl", "subang", "shah-alam", "klang", "puchong", "ampang"):
            area = local_finder.AREAS[name]
            self.assertTrue(2.8 < area.lat < 3.4 and 101.3 < area.lng < 101.9, name)
        self.assertEqual(local_finder._parse_area("pj"), local_finder.AREAS["pj"])
        self.assertEqual(local_finder._parse_area("X:3.1,101.6,5000").name, "X")

    def test_live_site_fetch_is_robots_guarded(self):
        pages = {"https://g.example/robots.txt": {"status": 200, "body": "User-agent: *\nDisallow: /\n"}}

        def fetch(url):
            if url not in pages:
                raise OSError("nope")
            return {"final_url": url, "headers": {}, "seconds": 0.1, **pages[url]}

        guarded = local_finder.make_site_fetch(fetch, min_interval=0)
        with self.assertRaises(robots.RobotsBlocked):
            guarded("https://g.example/")

    def run_finder(self, raws, fetch_page, niche="dental", **kw):
        return local_finder.find_daily(niches=[niche], areas=[], search=None, fetch_page=fetch_page,
                                       ledger_path=self.tmp / "offered.json", now=NOW, suppressed=set(),
                                       raw_sources={niche: raws}, **kw)

    def test_contact_shared_by_three_businesses_is_dropped(self):
        raws, pages = [], {}
        for i in range(4):
            host = f"klinik{i}.example"
            raws.append({"company": f"Klinik Gigi {i}", "source": "google-places",
                         "source_url": f"https://maps.google.com/?cid={i}", "website": f"https://{host}/",
                         "rating": 3.5, "review_count": 10, "place_id": f"ChIJ{i}"})
            pages[f"https://{host}/"] = "<p>Book via agency@gmail.com</p>"
        pages["https://klinik3.example/"] = "<p>Email klinik3@gmail.com</p>"
        fetch = local_finder.offline_page_fetch(self._json(pages))
        report = self.run_finder(raws, fetch)
        emails = [item["email"] for item in report["niches"]["dental"]["top"]]
        self.assertEqual(emails, ["klinik3@gmail.com"])
        self.assertTrue(any("shared" in p for p in report["problems"]))

    def test_lead_with_email_but_no_email_source_is_not_listed(self):
        raws = [{"company": "Klinik Gigi Z", "source": "google-places", "source_url": "https://maps.google.com/?cid=7",
                 "website": "https://z.example/", "rating": 3.5, "review_count": 5, "place_id": "ChIJz"}]
        fake = {"email": "hi@z.example", "email_source_url": None, "signals": []}
        with mock.patch("site_email.find_published_email", return_value=fake):
            report = self.run_finder(raws, local_finder.offline_page_fetch(self._json({"https://z.example/": "<p/>"})))
        self.assertEqual(report["niches"]["dental"]["top"], [])
        self.assertTrue(any("source" in p for p in report["problems"]))

    def test_listed_rows_carry_source_and_date(self):
        out = self.tmp / "out"
        argv = ["--fixtures", str(FIX), "--date", "2026-11-17", "--out", str(out),
                "--ledger", str(out / "offered.json"), "--usage", str(out / "usage.json")]
        (out / "2026-09-01").mkdir(parents=True)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(local_finder.main(argv), 0)
        self.assertFalse((out / "2026-09-01").exists(), "retention sweep runs on every run")
        day = out / "2026-11-17"
        data = json.loads((day / "daily-top.json").read_text(encoding="utf-8"))
        rows = [item for stats in data["niches"].values() for item in stats["top"]]
        self.assertTrue(rows)
        for row in rows:
            self.assertTrue(row["source"] and row["source_url"] and row["collected_at"] and row["email_source_url"])
            self.assertTrue(row["lane"])
        drafts = json.loads((day / "drafts.json").read_text(encoding="utf-8"))
        self.assertEqual(drafts["sent"], 0)
        self.assertTrue(drafts["drafts"])
        listed = {row["email"] for row in rows}
        for draft in drafts["drafts"]:
            self.assertIn(draft["to"], listed)
            self.assertEqual(outreach.validate_email_style(draft["subject"], draft["body"]), [])
        self.assertIn("drafts", (day / "daily-top.md").read_text(encoding="utf-8").lower())

    def _json(self, pages):
        path = self.tmp / f"pages{len(list(self.tmp.iterdir()))}.json"
        path.write_text(json.dumps(pages), encoding="utf-8")
        return path


if __name__ == "__main__":
    unittest.main()
