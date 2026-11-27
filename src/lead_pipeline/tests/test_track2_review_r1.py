"""Frozen regressions for Codex Sol review trackb-leads-r1 (2026-11-18).

Written RED before fixes for all 5 Sol findings:
1. Distinguish transient DoH failures (Status 2 SERVFAIL, Status 5 REFUSED) from confirmed
   empty MX results (Status 0 NOERROR / Status 3 NXDOMAIN).
2. Preserve pre-clear mail: offer keys when MX filtering clears an undeliverable email.
3. Map online booking and WhatsApp chat and auto-reply builds to explicit subjects and pitches.
4. Validate cached builds in local_drafts.draft_for; reject malformed/incompatible builds
   and recompute safely (preserving law-firm restrictions).
5. Award signal: boutique_no_hr (+10) independently of website presence or shared-host URLs.
"""

import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import local_drafts  # noqa: E402
import local_finder  # noqa: E402
import outreach  # noqa: E402
import places_source as ps  # noqa: E402
import scoring  # noqa: E402
import site_signals  # noqa: E402

NOW = datetime(2026, 11, 18, 10, 0, tzinfo=UTC)
CHERAS = ps.Area("Cheras", 3.0790, 101.7330, 6000)


class LiveMxStatusTests(unittest.TestCase):
    def test_servfail_and_refused_fail_open_while_nxdomain_and_empty_filter(self):
        tmp = Path(tempfile.mkdtemp())
        pages = {
            "https://servfail.example/": '<meta name="viewport"><p>hi@servfail.example</p>',
            "https://refused.example/": '<meta name="viewport"><p>hi@refused.example</p>',
            "https://nxdom.example/": '<meta name="viewport"><p>hi@nxdom.example</p>',
        }
        pages_path = tmp / "pages.json"
        pages_path.write_text(json.dumps(pages), encoding="utf-8")
        fetch = local_finder.offline_page_fetch(pages_path)

        raws = [
            {
                "company": "Servfail Dental",
                "source": "maps-cdp",
                "source_url": "https://maps.google.com/?cid=101",
                "website": "https://servfail.example/",
                "phone": "03-9100 1001",
                "rating": 3.5,
                "review_count": 10,
                "place_id": "ChIJsrv",
            },
            {
                "company": "Refused Dental",
                "source": "maps-cdp",
                "source_url": "https://maps.google.com/?cid=102",
                "website": "https://refused.example/",
                "phone": "03-9100 1002",
                "rating": 3.6,
                "review_count": 10,
                "place_id": "ChIJref",
            },
            {
                "company": "Nxdom Dental",
                "source": "maps-cdp",
                "source_url": "https://maps.google.com/?cid=103",
                "website": "https://nxdom.example/",
                "phone": "03-9100 1003",
                "rating": 3.7,
                "review_count": 10,
                "place_id": "ChIJnxd",
            },
        ]

        def fake_doh(url):
            if "servfail.example" in url:
                return {"Status": 2}
            if "refused.example" in url:
                return {"Status": 5}
            return {"Status": 3}

        self.assertTrue(hasattr(local_finder, "live_check_mx"))
        with self.assertRaises(OSError):
            local_finder.live_check_mx("servfail.example", get_json=fake_doh)
        with self.assertRaises(OSError):
            local_finder.live_check_mx("refused.example", get_json=fake_doh)
        self.assertEqual(local_finder.live_check_mx("nxdom.example", get_json=fake_doh), [])

        report = local_finder.find_daily(
            niches=["dental"],
            areas=[CHERAS],
            search=None,
            fetch_page=fetch,
            ledger_path=tmp / "offered.json",
            now=NOW,
            suppressed=set(),
            raw_sources={"dental": raws},
            check_mx=lambda dom: local_finder.live_check_mx(dom, get_json=fake_doh),
        )
        stats = report["niches"]["dental"]
        self.assertEqual(sorted(x["company"] for x in stats["top"]), ["Refused Dental", "Servfail Dental"])
        self.assertEqual([x["company"] for x in stats["call_list"]], ["Nxdom Dental"])


class PreservedOfferKeysTests(unittest.TestCase):
    def test_previously_offered_mail_blocks_call_list_after_mx_clear(self):
        tmp = Path(tempfile.mkdtemp())
        pages_path = tmp / "pages.json"
        pages_path.write_text(
            json.dumps({"https://newclinic.example/": '<meta name="viewport"><p>hi@shared.example</p>'}),
            encoding="utf-8",
        )
        ledger_path = tmp / "offered.json"
        ledger_path.write_text(
            json.dumps({"offered": {"mail:hi@shared.example": NOW.timestamp()}, "days": {}}),
            encoding="utf-8",
        )
        raw = {
            "company": "Klinik Lama Rebranded",
            "source": "maps-cdp",
            "source_url": "https://maps.google.com/?cid=201",
            "website": "https://newclinic.example/",
            "phone": "03-9200 2222",
            "rating": 3.4,
            "review_count": 8,
            "place_id": "ChIJnewplace",
        }
        report = local_finder.find_daily(
            niches=["dental"],
            areas=[CHERAS],
            search=None,
            fetch_page=local_finder.offline_page_fetch(pages_path),
            ledger_path=ledger_path,
            now=NOW,
            suppressed=set(),
            raw_sources={"dental": [raw]},
            check_mx=lambda _dom: [],
        )
        stats = report["niches"]["dental"]
        self.assertEqual(stats["top"], [])
        self.assertEqual(stats["call_list"], [])


class ExplicitBuildProductDraftTests(unittest.TestCase):
    def test_whatsapp_only_restaurant_gets_whatsapp_subject_and_pitch(self):
        lead = {
            "lead_id": "dom:sedap.example",
            "company": "Restoran Sedap",
            "website": "https://sedap.example/",
            "domain": "sedap.example",
            "email": "hello@sedap.example",
            "email_source_url": "https://sedap.example/",
            "source_url": "https://maps.google.com/?cid=301",
            "rating": 4.7,
            "review_count": 250,
            "signals": [site_signals.NO_WHATSAPP],
            "pains": ["no whatsapp chat"],
            "niche": "restaurant",
            "lane": "food",
        }
        draft = local_drafts.draft_for(lead, sign_off="Alex")
        self.assertIsNotNone(draft)
        self.assertEqual(draft["builds"], ["WhatsApp chat and auto-reply"])
        self.assertIn("whatsapp", draft["subject"].lower())
        self.assertIn("whatsapp", draft["body"].lower())
        self.assertNotIn("table bookings", draft["subject"].lower())
        self.assertEqual(outreach.validate_email_style(draft["subject"], draft["body"]), [])
        self.assertEqual(local_drafts.style_problems(draft["body"]), [])

    def test_online_booking_only_fitness_gets_booking_subject_and_pitch(self):
        lead = {
            "lead_id": "dom:fitkl.example",
            "company": "FitKL Studio",
            "website": "https://fitkl.example/",
            "domain": "fitkl.example",
            "email": "hi@fitkl.example",
            "email_source_url": "https://fitkl.example/",
            "source_url": "https://maps.google.com/?cid=302",
            "rating": 4.9,
            "review_count": 120,
            "signals": [site_signals.NO_BOOKING],
            "pains": ["no online booking"],
            "niche": "gym",
            "lane": "fitness",
        }
        draft = local_drafts.draft_for(lead, sign_off="Alex")
        self.assertIsNotNone(draft)
        self.assertEqual(draft["builds"], ["online booking"])
        self.assertIn("book", draft["subject"].lower())
        self.assertIn("book", draft["body"].lower())
        self.assertEqual(outreach.validate_email_style(draft["subject"], draft["body"]), [])
        self.assertEqual(local_drafts.style_problems(draft["body"]), [])


class ValidatedCachedBuildsTests(unittest.TestCase):
    def _law_lead(self, builds):
        return {
            "lead_id": "dom:lawfirm.example",
            "company": "Tan Injury Law",
            "website": "https://lawfirm.example/",
            "domain": "lawfirm.example",
            "email": "hello@lawfirm.example",
            "email_source_url": "https://lawfirm.example/",
            "source_url": "https://maps.google.com/?cid=401",
            "rating": 3.5,
            "review_count": 5,
            "signals": ["fit: personal injury"],
            "pains": ["handles injury or negligence cases"],
            "niche": "law",
            "lane": "law",
            "builds": builds,
        }

    def test_stale_or_malformed_builds_recompute_safely(self):
        stale = self._law_lead([{"build": "review request flow", "evidence": ["stale"]}])
        d_stale = local_drafts.draft_for(stale, sign_off="Alex")
        self.assertEqual(d_stale["subject"], "Medical chronologies")
        self.assertEqual(d_stale["builds"], ["medical chronologies"])

        for bad in (7, {"build": "website"}, ["website"]):
            with self.subTest(bad=bad):
                draft = local_drafts.draft_for(self._law_lead(bad), sign_off="Alex")
                self.assertIsNotNone(draft)
                self.assertEqual(draft["subject"], "Medical chronologies")
                self.assertEqual(draft["builds"], ["medical chronologies"])


class BoutiqueIndependentScoringTests(unittest.TestCase):
    def test_boutique_no_hr_awards_ten_without_own_website(self):
        cases = [
            {"company": "No Site Studio", "website": None, "domain": None},
            {"company": "FB Only Studio", "website": "https://www.facebook.com/fbstudio", "domain": "facebook.com"},
            {"company": "Own Site Studio", "website": "https://ownstudio.example/", "domain": "ownstudio.example"},
        ]
        for base in cases:
            with self.subTest(company=base["company"]):
                plain, _ = scoring.score_lead({**base, "signals": []})
                boosted, reasons = scoring.score_lead({**base, "signals": ["signal: boutique_no_hr"]})
                self.assertEqual(boosted, plain + 10)
                self.assertIn("+10 small boutique firm (no HR gatekeeper)", reasons)


if __name__ == "__main__":
    unittest.main()
