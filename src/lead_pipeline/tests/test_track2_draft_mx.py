"""Frozen contracts for Track B pain-aligned drafts, singular grammar, and DNS MX verification (2026-11-18).

Written test-first (RED) before Codex Terra production implementation:
1. local_drafts.draft_for aligns subject and pitch with the lead's primary build_needed product
   (e.g. review request flow vs website rebuild vs online booking vs WhatsApp chat) rather than
   pitching an unrelated default lane message, sets draft["builds"], and passes style rules.
2. Singular/plural grammar: 1 review renders as "1 review", never "1 reviews", in hooks and builds.
3. local_finder.find_daily accepts check_mx(domain) -> list[str], memoizes per mail domain, adds
   mail_dns.mx_signal(hosts) to signals, drops emails whose domain returns [] MX records from
   top/drafts (routing phone-equipped leads to call_list instead), and fails open on transient
   DNS errors. Zero network calls in tests.
"""

import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import build_needed  # noqa: E402
import local_drafts  # noqa: E402
import local_finder  # noqa: E402
import local_scoring  # noqa: E402
import outreach  # noqa: E402
import places_source as ps  # noqa: E402
import site_signals  # noqa: E402

NOW = datetime(2026, 11, 18, 10, 0, tzinfo=UTC)
CHERAS = ps.Area("Cheras", 3.0790, 101.7330, 6000)


def _scored_lead(niche, *, email="hello@klinik.example", builds=None, pains=None, **over):
    base = {
        "lead_id": "dom:klinik.example",
        "company": "ASR Aircon service",
        "source": "maps-cdp",
        "source_url": "https://www.google.com/maps/place/Test/data=!19sChIJtest1",
        "website": "https://klinik.example/",
        "domain": "klinik.example",
        "phone": "+60123456789",
        "email": email,
        "email_source_url": "https://klinik.example/",
        "rating": 5.0,
        "review_count": 1,
        "signals": [],
        "niche": niche,
        "lane": local_scoring.NICHES[niche].lane,
    }
    base.update(over)
    res = local_scoring.score_local_lead(base, niche)
    base["pains"] = res.pains if pains is None else pains
    base["score"] = res.score
    base["reasons"] = res.reasons
    base["builds"] = build_needed.recommend(base) if builds is None else builds
    return base


class DraftOfferAlignmentTests(unittest.TestCase):
    def test_review_only_home_lead_gets_review_request_pitch_and_builds(self):
        lead = _scored_lead("aircon", company="ANAQIL Aircond", email="crew@outlook.com", review_count=17)
        self.assertEqual([b["build"] for b in lead["builds"]], ["review request flow"])
        draft = local_drafts.draft_for(lead, sign_off="Alex")
        self.assertIsNotNone(draft)
        self.assertEqual(draft["builds"], ["review request flow"])
        self.assertIn("review", draft["subject"].lower())
        self.assertIn("review", draft["body"].lower())
        self.assertNotIn("missed calls", draft["body"].lower())
        self.assertEqual(outreach.validate_email_style(draft["subject"], draft["body"]), [])
        self.assertEqual(local_drafts.style_problems(draft["body"]), [])

    def test_website_rebuild_lead_gets_website_pitch_and_multi_builds_recorded(self):
        lead = _scored_lead(
            "dental",
            company="Klinik Gigi Lama",
            rating=4.8,
            review_count=120,
            signals=["health: parked or expired page", site_signals.NO_BOOKING],
        )
        draft = local_drafts.draft_for(lead, sign_off="Alex")
        self.assertIsNotNone(draft)
        self.assertIn("website rebuild", draft["builds"])
        self.assertIn("online booking", draft["builds"])
        self.assertEqual(outreach.validate_email_style(draft["subject"], draft["body"]), [])
        self.assertEqual(local_drafts.style_problems(draft["body"]), [])

    def test_singular_one_review_grammar_in_hook_and_build_needed(self):
        lead = _scored_lead("aircon", company="ASR Aircon", review_count=1, rating=5.0)
        text = local_drafts.hook(lead)
        self.assertIn("1 review ", text)
        self.assertNotIn("1 reviews", text)
        low_lead = _scored_lead("dental", company="Klinik Baru", review_count=1, rating=3.5)
        low_text = local_drafts.hook(low_lead)
        self.assertIn("1 review.", low_text)
        self.assertNotIn("1 reviews", low_text)
        evidence = " ".join(build_needed.recommend(lead)[0]["evidence"])
        self.assertIn("1 review", evidence)
        self.assertNotIn("1 reviews", evidence)


class FinderMxVerificationTests(unittest.TestCase):
    def _pages_and_raws(self):
        raws = [
            {
                "company": "Good Mail Clinic",
                "source": "maps-cdp",
                "source_url": "https://www.google.com/maps/place/Good/data=!19sChIJgood",
                "website": "https://good.example/",
                "phone": "03-9100 1111",
                "rating": 4.9,
                "review_count": 100,
                "place_id": "ChIJgood",
            },
            {
                "company": "Dead MX Clinic",
                "source": "maps-cdp",
                "source_url": "https://www.google.com/maps/place/Dead/data=!19sChIJdead",
                "website": "https://deadmx.example/",
                "phone": "03-9100 2222",
                "rating": 3.5,
                "review_count": 10,
                "place_id": "ChIJdead",
            },
            {
                "company": "Timeout DNS Clinic",
                "source": "maps-cdp",
                "source_url": "https://www.google.com/maps/place/Retry/data=!19sChIJretry",
                "website": "https://retry.example/",
                "phone": "03-9100 3333",
                "rating": 4.9,
                "review_count": 20,
                "place_id": "ChIJretry",
            },
        ]
        pages = {
            "https://good.example/": '<meta name="viewport"><p>hi@good.example</p>',
            "https://deadmx.example/": '<meta name="viewport"><p>info@deadmx.example</p>',
            "https://retry.example/": '<meta name="viewport"><p>care@retry.example</p>',
        }
        tmp = Path(tempfile.mkdtemp())
        pages_path = tmp / "pages.json"
        pages_path.write_text(json.dumps(pages), encoding="utf-8")
        return tmp, raws, local_finder.offline_page_fetch(pages_path)

    def test_mx_filters_undeliverable_domains_and_fails_open_on_dns_errors(self):
        tmp, raws, fetch = self._pages_and_raws()
        seen_domains = []

        def check_mx(domain):
            seen_domains.append(domain)
            if domain == "good.example":
                return ["aspmx.l.google.com"]
            if domain == "deadmx.example":
                return []
            raise OSError("dns timeout")

        report = local_finder.find_daily(
            niches=["dental"],
            areas=[CHERAS],
            search=None,
            fetch_page=fetch,
            ledger_path=tmp / "offered.json",
            now=NOW,
            suppressed=set(),
            raw_sources={"dental": raws},
            check_mx=check_mx,
        )
        stats = report["niches"]["dental"]
        top_names = [item["company"] for item in stats["top"]]
        call_names = [item["company"] for item in stats["call_list"]]
        self.assertEqual(sorted(top_names), ["Good Mail Clinic", "Timeout DNS Clinic"])
        self.assertIn("Dead MX Clinic", call_names)
        good_item = next(item for item in stats["top"] if item["company"] == "Good Mail Clinic")
        self.assertIn("mail: google workspace", good_item["signals"])
        self.assertEqual(seen_domains.count("good.example"), 1)

    def test_offline_pages_mode_makes_no_dns_network_calls(self):
        from unittest import mock
        import contextlib
        import io
        import mail_dns

        tmp = Path(tempfile.mkdtemp())
        csv_path = tmp / "dental.csv"
        csv_path.write_text(
            "input_id,link,title,category,address,website,phone,review_count,review_rating,place_id,status,emails\n"
            "1,https://www.google.com/maps/place/Test/data=x,Test Dental,Dentist,1 Jalan Ujian,"
            "https://testclinic.example/,03-9100 1111,10,3.8,ChIJmx001,,\n",
            encoding="utf-8",
        )
        pages = tmp / "pages.json"
        pages.write_text(
            json.dumps({
                "https://testclinic.example/robots.txt": {"status": 404, "body": ""},
                "https://testclinic.example/": '<meta name="viewport"><p>hi@testclinic.example</p>',
            }),
            encoding="utf-8",
        )
        suppression = tmp / "suppression.txt"
        suppression.write_text("", encoding="utf-8")
        argv = [
            "--gosom-csv", f"dental={csv_path}",
            "--pages", str(pages),
            "--date", "2026-11-18",
            "--out", str(tmp),
            "--ledger", str(tmp / "offered.json"),
            "--suppression", str(suppression),
        ]
        with mock.patch.object(mail_dns, "default_get_json", side_effect=AssertionError("network DoH forbidden")):
            with contextlib.redirect_stdout(io.StringIO()):
                code = local_finder.main(argv)
        self.assertEqual(code, 0)
        drafts = json.loads((tmp / "2026-11-18" / "drafts.json").read_text(encoding="utf-8"))["drafts"]
        self.assertEqual(len(drafts), 1)
        self.assertTrue(drafts[0]["builds"])


if __name__ == "__main__":
    unittest.main()
