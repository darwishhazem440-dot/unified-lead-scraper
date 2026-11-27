"""A chain's branches that share one website are one business, so their shared hotline is not "shared".

Review of the call-list build (2026-11-18): shared-contact detection now also counts listings that
dedupe merged. Branches of one chain (same website) must still count as a single business, or the
chain's only phone is dropped and it falls off the call list.
"""

import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import local_finder  # noqa: E402
import places_source as ps  # noqa: E402

NOW = datetime(2026, 11, 18, 2, 0, tzinfo=UTC)
CHERAS = ps.Area("Cheras", 3.0790, 101.7330, 6000)


def branch(name, place_id, website="https://chain.example/"):
    return {"company": name, "source": "google-places", "source_url": f"https://maps.google.com/?cid={place_id}",
            "rating": 3.5, "review_count": 10, "place_id": place_id, "phone": "03-9100 9090", "website": website}


class ChainBranchTests(unittest.TestCase):
    def run_gym(self, raws):
        tmp = Path(tempfile.mkdtemp())
        pages = tmp / "pages.json"
        pages.write_text(json.dumps({"https://chain.example/": "<p>Call our hotline</p>"}), encoding="utf-8")
        return local_finder.find_daily(niches=["gym"], areas=[CHERAS], search=None,
                                       fetch_page=local_finder.offline_page_fetch(pages),
                                       ledger_path=tmp / "offered.json", now=NOW, suppressed=set(),
                                       raw_sources={"gym": raws})

    def test_branches_of_one_website_keep_their_hotline(self):
        report = self.run_gym([branch("Chain Gym Cheras", "B1"), branch("Chain Gym PJ", "B2"),
                               branch("Chain Gym KL", "B3")])
        calls = report["niches"]["gym"]["call_list"]
        self.assertEqual([c["phone"] for c in calls], ["+60391009090"])
        self.assertFalse(any("shared phone" in p for p in report["problems"]))


class CallThenEmailTests(unittest.TestCase):
    """Codex review r1: a business on the call list must not be emailed later once it gains a site and email."""

    def test_call_list_lead_not_emailed_after_gaining_a_website(self):
        tmp = Path(tempfile.mkdtemp())
        pages = tmp / "pages.json"
        pages.write_text(json.dumps({"https://newsite.example/": "<p>hello@newsite.example</p>"}), encoding="utf-8")
        ledger = tmp / "offered.json"

        def run(raw, now):
            return local_finder.find_daily(niches=["gym"], areas=[CHERAS], search=None,
                                           fetch_page=local_finder.offline_page_fetch(pages), ledger_path=ledger,
                                           now=now, suppressed=set(), raw_sources={"gym": [raw]})["niches"]["gym"]
        raw = {"company": "Late Site Gym", "source": "gosom-maps-csv", "source_url": "https://maps.google.com/?cid=9",
               "rating": 3.5, "review_count": 10, "phone": "03-9100 1212"}
        self.assertEqual(len(run(raw, NOW)["call_list"]), 1)
        later = run({**raw, "website": "https://newsite.example/"}, NOW.replace(day=19))
        self.assertEqual(later["top"], [])
        self.assertEqual(later["call_list"], [])


if __name__ == "__main__":
    unittest.main()
