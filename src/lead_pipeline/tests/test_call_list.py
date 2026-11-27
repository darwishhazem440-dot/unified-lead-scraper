"""Frozen contract: qualified leads with no published email become a phone call list (2026-11-18).

On the 2026-11-18 Maps run, 14 of 15 qualified dental clinics had a phone but no published email and
were only counted. local_finder.find_daily now keeps them per niche under stats["call_list"]:
- qualified, not suppressed (tel: keys included), no email, a phone after _drop_shared_contacts,
  and source + source_url present;
- sorted like the emailable list (score desc, then rating, then company), at most DAILY_PER_NICHE;
- each entry has company, score, rating, review_count, phone, website, source_url, builds;
- marked in the offered ledger (its offer keys plus "tel:<phone>") so it never repeats, and skipped
  when any of those keys was offered before; nothing listed when the niche was already listed today;
- stats["no_email"] stays a count; render_markdown adds "Call list (no published email)";
- nothing is called, messaged or drafted: drafts.json never holds a call-list lead.
No test touches the network.
"""

import contextlib
import io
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
ENTRY_KEYS = {"company", "score", "rating", "review_count", "phone", "website", "source_url", "builds"}


def gym(company, phone, place_id, *, rating=3.5, reviews=10, website=None, email=None):
    raw = {"company": company, "source": "google-places", "source_url": f"https://maps.google.com/?cid={place_id}",
           "rating": rating, "review_count": reviews, "place_id": place_id, "phone": phone}
    if website:
        raw["website"] = website
    if email:
        raw["email"] = email
    return raw


class CallListTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ledger = self.tmp / "offered.json"
        pages = self.tmp / "pages.json"
        pages.write_text(json.dumps({"https://mail.example/": "<p>hello@mail.example</p>",
                                     "https://nomail.example/": "<p>Call us</p>"}), encoding="utf-8")
        self.fetch = local_finder.offline_page_fetch(pages)

    def run_gym(self, raws, *, now=NOW, suppressed=frozenset()):
        return local_finder.find_daily(niches=["gym"], areas=[CHERAS], search=None, fetch_page=self.fetch,
                                       ledger_path=self.ledger, now=now, suppressed=set(suppressed),
                                       raw_sources={"gym": raws})["niches"]["gym"]

    def test_no_email_lead_with_phone_goes_to_call_list(self):
        stats = self.run_gym([gym("Mail Gym", "03-9100 1111", "P1", website="https://mail.example/"),
                              gym("Phone Gym", "03-9100 2222", "P2", website="https://nomail.example/")])
        self.assertEqual([lead["company"] for lead in stats["top"]], ["Mail Gym"])
        self.assertEqual([lead["company"] for lead in stats["call_list"]], ["Phone Gym"])
        entry = stats["call_list"][0]
        self.assertLessEqual(ENTRY_KEYS, set(entry))
        self.assertEqual(entry["phone"], "+60391002222")
        self.assertEqual(entry["source_url"], "https://maps.google.com/?cid=P2")
        self.assertIsInstance(entry["builds"], list)
        self.assertTrue(entry["builds"])
        self.assertEqual(stats["no_email"], 1)  # still a plain count

    def test_lead_without_phone_is_left_out(self):
        stats = self.run_gym([gym("Silent Gym", None, "P3")])
        self.assertEqual(stats["call_list"], [])
        self.assertEqual(stats["no_email"], 1)

    def test_shared_phone_is_left_out(self):
        raws = [gym(f"Branch {n}", "03-9100 3333", f"S{n}") for n in range(3)]
        self.assertEqual(self.run_gym(raws)["call_list"], [])

    def test_suppressed_by_phone_is_left_out(self):
        stats = self.run_gym([gym("Opted Out Gym", "03-9100 4444", "P4")], suppressed={"tel:+60391004444"})
        self.assertEqual(stats["call_list"], [])
        self.assertEqual(stats["suppressed"], 1)

    def test_sorted_by_score_and_capped(self):
        raws = [gym(f"Gym {n:02d}", f"03-9100 5{n:03d}", f"C{n}", rating=3.0 + (n % 5) / 10)
                for n in range(local_finder.DAILY_PER_NICHE + 3)]
        stats = self.run_gym(raws)
        calls = stats["call_list"]
        self.assertEqual(len(calls), local_finder.DAILY_PER_NICHE)
        order = [(-c["score"], c["rating"] if c["rating"] is not None else 0, c["company"]) for c in calls]
        self.assertEqual(order, sorted(order))

    def test_offered_once_across_days_and_overflow_kept_for_tomorrow(self):
        raws = [gym(f"Gym {n:02d}", f"03-9100 6{n:03d}", f"D{n}") for n in range(local_finder.DAILY_PER_NICHE + 2)]
        first = self.run_gym(raws)
        self.assertEqual(len(first["call_list"]), local_finder.DAILY_PER_NICHE)
        ledger = json.loads(self.ledger.read_text(encoding="utf-8"))["offered"]
        for entry in first["call_list"]:
            self.assertIn(f"tel:{entry['phone']}", ledger)
        same_day = self.run_gym(raws)
        self.assertEqual(same_day["call_list"], [])
        self.assertTrue(same_day.get("already_listed_today"))
        tomorrow = self.run_gym(raws, now=NOW.replace(day=19))
        self.assertEqual(len(tomorrow["call_list"]), 2)
        self.assertFalse({c["company"] for c in tomorrow["call_list"]} & {c["company"] for c in first["call_list"]})

    def test_same_phone_under_a_new_place_id_is_not_repeated(self):
        self.assertEqual(len(self.run_gym([gym("Moved Gym", "03-9100 7777", "OLD")])["call_list"]), 1)
        later = self.run_gym([gym("Moved Gym Sdn Bhd", "03-9100 7777", "NEW")], now=NOW.replace(day=19))
        self.assertEqual(later["call_list"], [])

    def test_markdown_has_call_list_section(self):
        stats = self.run_gym([gym("Phone Gym", "03-9100 2222", "P2", website="https://nomail.example/")])
        text = local_finder.render_markdown({"date": "2026-11-18", "drafts_count": 0,
                                             "niches": {"gym": stats}, "problems": []})
        self.assertIn("Call list (no published email)", text)
        self.assertIn("Phone Gym", text)
        self.assertIn("+60391002222", text)


class CallListCliTests(unittest.TestCase):
    def test_call_list_written_but_never_drafted(self):
        out = Path(tempfile.mkdtemp())
        csv_path = out / "gym.csv"
        csv_path.write_text(
            "input_id,link,title,category,address,website,phone,review_count,review_rating,place_id,status,emails\n"
            "1,https://www.google.com/maps/place/Call+Gym/data=x,Call Gym Cheras,Gym,1 Jalan Ujian,,"
            "03-9100 8181,9,3.4,ChIJcall0001,,\n", encoding="utf-8")
        pages = out / "pages.json"
        pages.write_text("{}", encoding="utf-8")
        suppression = out / "suppression.txt"
        suppression.write_text("", encoding="utf-8")
        argv = ["--gosom-csv", f"gym={csv_path}", "--pages", str(pages), "--date", "2026-11-18",
                "--out", str(out), "--ledger", str(out / "offered.json"), "--suppression", str(suppression)]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(local_finder.main(argv), 0)
        day = out / "2026-11-18"
        data = json.loads((day / "daily-top.json").read_text(encoding="utf-8"))
        self.assertEqual([c["company"] for c in data["niches"]["gym"]["call_list"]], ["Call Gym Cheras"])
        self.assertIn("Call list (no published email)", (day / "daily-top.md").read_text(encoding="utf-8"))
        self.assertNotIn("Call Gym", (day / "drafts.json").read_text(encoding="utf-8"))
        self.assertEqual(data["drafts_count"], 0)


if __name__ == "__main__":
    unittest.main()
