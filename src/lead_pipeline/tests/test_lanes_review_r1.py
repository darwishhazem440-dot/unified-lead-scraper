"""Frozen regressions for Codex review lanes-r1 (2026-11-18) of the workbook and source lanes.

1. Lane CSVs escape formula-like cells on write and undo the escape on read.
2. Moving a lead between sheets never loses it when a file replacement fails part-way.
3. update(rows, xlsx_path, *, keep=None): keep(row) -> bool filters every merged row, old ones too;
   local_finder passes a suppression check, so a lead suppressed today leaves the workbook.
4. A row with an empty key is refused (OSError) and the stores stay as they were.
5. A cell starting with a line feed followed by a formula is escaped too.
6. A website that could not be read never yields "website has online booking" / "WhatsApp chat";
   the reasons say "website could not be read" instead.
7. A search result on a plain-http business site keeps its http source_url through the import.
"""

import contextlib
import io
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import lane_import  # noqa: E402
import leads_workbook as wb  # noqa: E402
import local_finder  # noqa: E402
import places_source as ps  # noqa: E402
from tests.test_workbook import STRONG_PAGE, read_csv, row  # noqa: E402,F401

NOW = datetime(2026, 11, 18, 2, 0, tzinfo=UTC)
CHERAS = ps.Area("Cheras", 3.0790, 101.7330, 6000)
FORMULA = '=HYPERLINK("https://attacker.example","Open")'


def lane_row(**over):
    base = {"company": "Klinik Senyum", "website": "https://senyum.example/", "phone": "",
            "source": "brave-search", "source_url": "https://senyum.example/", "collected_at": NOW.isoformat(),
            "query": "dental clinic cheras"}
    base.update(over)
    return base


def keys(directory):
    found = set()
    for sheet in ("qualified", "unqualified"):
        path = directory / f"leads-{sheet}.csv"
        if path.exists():
            found |= {r["key"] for r in read_csv(path)}
    return found


class LaneCsvEscapeTests(unittest.TestCase):
    def test_formula_company_escaped_on_disk_and_restored_on_read(self):
        path = Path(tempfile.mkdtemp()) / "lane.csv"
        lane_import.write_lane_csv(path, [lane_row(company=FORMULA, query="+cheras")])
        raw = read_csv(path)[0]
        self.assertEqual(raw["company"], "'" + FORMULA)
        self.assertEqual(raw["query"], "'+cheras")
        leads = lane_import.read_lane_csv(path, "dental")
        self.assertEqual(leads[0]["company"], FORMULA)

    def test_http_business_source_url_survives_import(self):
        path = Path(tempfile.mkdtemp()) / "lane.csv"
        lane_import.write_lane_csv(path, [lane_row(company="Gigi Ceria", website="http://gigiceria.example/",
                                                   source_url="http://gigiceria.example/")])
        leads = lane_import.read_lane_csv(path, "dental")
        self.assertEqual([lead["source_url"] for lead in leads], ["http://gigiceria.example/"])


class WorkbookSafetyTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.xlsx = self.dir / "leads.xlsx"

    def test_move_between_sheets_survives_a_failed_replace(self):
        real = wb.os.replace
        for direction in (("qualified", "unqualified"), ("unqualified", "qualified")):
            for fail_at in (1, 2, 3):
                with self.subTest(direction=direction, fail_at=fail_at):
                    folder = Path(tempfile.mkdtemp())
                    xlsx = folder / "leads.xlsx"
                    initial = {direction[0]: [row("a", date="2026-11-17")]}
                    initial.setdefault("qualified", []).append(row("b"))
                    wb.update(initial, xlsx)
                    calls = {"n": 0}

                    def flaky(src, dst):
                        calls["n"] += 1
                        if calls["n"] == fail_at:
                            raise OSError("disk full")
                        return real(src, dst)

                    with mock.patch.object(wb.os, "replace", side_effect=flaky):
                        with self.assertRaises(OSError):
                            wb.update({direction[1]: [row("a", date="2026-11-18")]}, xlsx)
                    self.assertEqual(keys(folder), {"place:a", "place:b"})

    def test_keep_filters_old_rows_too(self):
        wb.update({"qualified": [row("a"), row("b")]}, self.xlsx)
        counts = wb.update({"unqualified": [row("c", status="not qualified")]}, self.xlsx,
                           keep=lambda r: r["key"] != "place:a")
        self.assertEqual(counts, {"qualified": 1, "unqualified": 1})
        self.assertEqual(keys(self.dir), {"place:b", "place:c"})

    def test_empty_key_refused_and_store_unchanged(self):
        wb.update({"qualified": [row("a")]}, self.xlsx)
        before = (self.dir / "leads-qualified.csv").read_bytes()
        with self.assertRaises(OSError):
            blank = [{**row(name), "key": ""} for name in ("x", "y")]
            wb.update({"qualified": blank}, self.xlsx)
        self.assertEqual((self.dir / "leads-qualified.csv").read_bytes(), before)

    def test_line_feed_before_formula_escaped(self):
        wb.update({"qualified": [row("a", company="\n" + FORMULA)]}, self.xlsx)
        self.assertTrue(read_csv(self.dir / "leads-qualified.csv")[0]["company"].startswith("'"))


class FinderSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def cli(self, date, suppression_text):
        csv_path = self.tmp / "dental.csv"
        csv_path.write_text(
            "input_id,link,title,category,address,website,phone,review_count,review_rating,place_id,status,emails,source\n"
            "1,https://www.google.com/maps/place/A/data=x,Weak Dental,Dentist,1 Jalan,https://weak.example/,"
            "03-9100 0002,9,3.6,ChIJweak,,,maps-cdp\n", encoding="utf-8")
        pages = self.tmp / "pages.json"
        pages.write_text('{"https://weak.example/": "<p>hello@weak.example</p>"}', encoding="utf-8")
        suppression = self.tmp / "suppression.txt"
        suppression.write_text(suppression_text, encoding="utf-8")
        argv = ["--gosom-csv", f"dental={csv_path}", "--pages", str(pages), "--date", date,
                "--out", str(self.tmp / "out"), "--ledger", str(self.tmp / "offered.json"),
                "--suppression", str(suppression)]
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            code = local_finder.main(argv)
        self.printed = printed.getvalue()
        return code

    def test_lead_suppressed_today_leaves_the_workbook(self):
        self.assertEqual(self.cli("2026-11-18", ""), 0)
        out = self.tmp / "out"
        self.assertEqual([r["company"] for r in read_csv(out / "leads-qualified.csv")], ["Weak Dental"])
        (self.tmp / "offered.json").unlink()  # the ledger day comes from the real clock
        self.assertEqual(self.cli("2026-11-19","hello@weak.example\n"), 0)
        for sheet in ("qualified", "unqualified"):
            self.assertNotIn("Weak Dental", [r["company"] for r in read_csv(out / f"leads-{sheet}.csv")])

    def test_unread_site_makes_no_feature_claims(self):
        def down(url):
            raise OSError("network down")

        lead = {"company": "Klinik Senyum", "website": "https://senyum.example/", "phone": None,
                "source": "brave-search", "source_url": "https://senyum.example/", "collected_at": NOW.isoformat(),
                "industry": "dental", "rating": None, "review_count": None, "signals": []}
        result = local_finder.find_daily(niches=["dental"], areas=[CHERAS], search=None, fetch_page=down,
                                         ledger_path=self.tmp / "offered.json", now=NOW, suppressed=set(),
                                         raw_sources={"dental": [lead]})
        rows = result["_workbook"]["qualified"] + result["_workbook"]["unqualified"]
        self.assertEqual([r["company"] for r in rows], ["Klinik Senyum"])
        reasons = rows[0]["reasons"]
        self.assertNotIn("online booking", reasons)
        self.assertNotIn("WhatsApp chat", reasons)
        if rows[0]["status"] == "not qualified":
            self.assertIn("website could not be read", reasons)


if __name__ == "__main__":
    unittest.main()
