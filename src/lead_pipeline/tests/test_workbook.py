"""Frozen contract: the daily Qualified / Unqualified workbook (owner decision 2026-11-18).

New module leads_workbook:
- COLUMNS = ("date", "niche", "lane", "source", "company", "score", "status", "phone", "website",
  "email", "rating", "reviews", "source_url", "reasons", "key"), the same for both sheets.
- update(rows, xlsx_path) merges rows = {"qualified": [...], "unqualified": [...]} (dicts keyed by
  COLUMNS) into xlsx_path (sheets "Qualified", "Unqualified") and its CSV twins next to it,
  leads-qualified.csv and leads-unqualified.csv (UTF-8 with BOM). "key" identifies a business: a newer
  row replaces the old one in whichever sheet it was, so a key is in at most one sheet. Rows are sorted by
  date (newest first), then niche, then score (highest first). Returns {"qualified": n, "unqualified": m}.
- No cell is ever a formula: xlsx cells are values only; a CSV cell that starts with = + - @ tab or CR
  gets a leading apostrophe unless the whole cell is a plain number or phone (e.g. +60391002222, -1.5).
local_scoring.fail_reasons(lead, niche_name) -> list[str]: why a lead did not qualify, one line per check.
local_finder.find_daily adds result["_workbook"] = {"qualified": rows, "unqualified": rows} for every
collected lead except suppressed ones. Qualified status is "email", "call" or "no contact"; unqualified
status is "not qualified" and reasons are the fail reasons. local_finder.main writes the workbook after the
ledger is saved (--workbook PATH; default data/leads.xlsx for the live state folder, else <out>/leads.xlsx),
never puts "_workbook" in daily-top.json, and exits 9 when the list is saved but the workbook is not.
"""

import contextlib
import csv
import io
import json
import sys
import tempfile
import unittest
import zipfile
from datetime import UTC, datetime
from pathlib import Path

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import leads_workbook as wb  # noqa: E402
import local_finder  # noqa: E402
import local_scoring  # noqa: E402
import places_source as ps  # noqa: E402

try:
    import openpyxl
except ImportError:  # pragma: no cover - the project itself never needs openpyxl
    openpyxl = None

NOW = datetime(2026, 11, 18, 2, 0, tzinfo=UTC)
CHERAS = ps.Area("Cheras", 3.0790, 101.7330, 6000)
STRONG_PAGE = ("<html><head><meta name='viewport' content='width=device-width'><title>Strong</title></head><body>"
               "<a href='/book'>Book now</a><a href='https://wa.me/60123'>WhatsApp</a><p>hello@strong.example</p>"
               "<footer>2026</footer></body></html>")


def row(key, *, date="2026-11-18", niche="dental", score=50, status="email", company=None, **over):
    base = {c: "" for c in wb.COLUMNS}
    base.update(date=date, niche=niche, lane="clinic", source="maps-cdp", company=company or f"Klinik {key}",
                score=score, status=status, phone="+60391002222", website=f"https://{key}.example/",
                email="", rating=4.0, reviews=12, source_url=f"https://maps.google.com/?cid={key}",
                reasons="+25 no website", key=f"place:{key}")
    base.update(over)
    return base


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


class WorkbookUpdateTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.xlsx = self.dir / "leads.xlsx"

    def test_columns_and_files(self):
        self.assertEqual(wb.COLUMNS, ("date", "niche", "lane", "source", "company", "score", "status", "phone",
                                      "website", "email", "rating", "reviews", "source_url", "reasons", "key"))
        counts = wb.update({"qualified": [row("a")], "unqualified": [row("b", status="not qualified")]}, self.xlsx)
        self.assertEqual(counts, {"qualified": 1, "unqualified": 1})
        self.assertTrue(self.xlsx.is_file())
        self.assertTrue((self.dir / "leads-qualified.csv").read_bytes().startswith(b"\xef\xbb\xbf"))
        self.assertEqual(read_csv(self.dir / "leads-qualified.csv")[0]["company"], "Klinik a")
        self.assertEqual(read_csv(self.dir / "leads-unqualified.csv")[0]["key"], "place:b")
        with zipfile.ZipFile(self.xlsx) as book:
            self.assertIn("xl/workbook.xml", book.namelist())
            names = book.read("xl/workbook.xml").decode("utf-8")
        self.assertIn('name="Qualified"', names)
        self.assertIn('name="Unqualified"', names)

    def test_appended_per_day_deduplicated_and_moved_between_sheets(self):
        wb.update({"qualified": [row("a"), row("b")], "unqualified": [row("c", status="not qualified")]}, self.xlsx)
        counts = wb.update({"qualified": [row("c", date="2026-11-19", score=70)],
                            "unqualified": [row("a", date="2026-11-19", status="not qualified")]}, self.xlsx)
        self.assertEqual(counts, {"qualified": 2, "unqualified": 1})
        qualified = read_csv(self.dir / "leads-qualified.csv")
        self.assertEqual([r["key"] for r in qualified], ["place:c", "place:b"])  # newest first
        self.assertEqual(qualified[0]["date"], "2026-11-19")
        self.assertEqual([r["key"] for r in read_csv(self.dir / "leads-unqualified.csv")], ["place:a"])
        again = wb.update({"qualified": [row("b")], "unqualified": []}, self.xlsx)  # same day, same lead
        self.assertEqual(again["qualified"], 2)

    def test_sorted_by_date_niche_then_score(self):
        rows = [row("a", niche="law", score=90), row("b", niche="dental", score=40),
                row("c", niche="dental", score=80), row("d", date="2026-11-17", niche="aircon", score=99)]
        wb.update({"qualified": rows, "unqualified": []}, self.xlsx)
        self.assertEqual([r["key"] for r in read_csv(self.dir / "leads-qualified.csv")],
                         ["place:c", "place:b", "place:a", "place:d"])

    def test_no_formulas_in_csv_or_xlsx(self):
        evil = row("e", company="=HYPERLINK(\"http://x.example\")", reasons="+25 no website; -2+3+cmd|' /C calc'!A0",
                   email="@x", phone="+60391002222", rating=-1.5)
        wb.update({"qualified": [evil], "unqualified": []}, self.xlsx)
        got = read_csv(self.dir / "leads-qualified.csv")[0]
        self.assertEqual(got["company"], "'=HYPERLINK(\"http://x.example\")")
        self.assertTrue(got["reasons"].startswith("'+25"))
        self.assertEqual(got["email"], "'@x")
        self.assertEqual(got["phone"], "+60391002222")
        self.assertEqual(got["rating"], "-1.5")
        with zipfile.ZipFile(self.xlsx) as book:
            sheets = [book.read(n).decode("utf-8") for n in book.namelist() if n.startswith("xl/worksheets/")]
        self.assertTrue(sheets)
        self.assertFalse(any("<f>" in s or "<f " in s for s in sheets))

    @unittest.skipIf(openpyxl is None, "openpyxl not installed")
    def test_excel_can_open_it(self):
        wb.update({"qualified": [row("a", score=55, rating=4.1, reviews=7)],
                   "unqualified": [row("b", status="not qualified")]}, self.xlsx)
        book = openpyxl.load_workbook(self.xlsx)
        self.assertEqual(book.sheetnames, ["Qualified", "Unqualified"])
        sheet = book["Qualified"]
        self.assertEqual([c.value for c in sheet[1]], list(wb.COLUMNS))
        values = dict(zip(wb.COLUMNS, [c.value for c in sheet[2]]))
        self.assertEqual(values["company"], "Klinik a")
        self.assertEqual(values["score"], 55)
        self.assertEqual(values["rating"], 4.1)
        self.assertEqual(values["phone"], "+60391002222")


class FailReasonTests(unittest.TestCase):
    def test_strong_clinic_reasons(self):
        lead = {"company": "Strong Dental", "source": "maps-cdp", "rating": 4.8, "review_count": 200,
                "website": "https://strong.example/", "domain": "strong.example", "signals": []}
        self.assertFalse(local_scoring.score_local_lead(lead, "dental").qualifies)
        reasons = " | ".join(local_scoring.fail_reasons(lead, "dental"))
        for part in ("Google rating 4.8 meets the 4.3 bar", "200 Google reviews", "has its own website",
                     "website has online booking", "website has WhatsApp chat"):
            self.assertIn(part, reasons)

    def test_law_firm_without_fit(self):
        lead = {"company": "Corp Law", "source": "maps-cdp", "rating": 4.9, "review_count": 80,
                "website": "https://corp.example/", "domain": "corp.example", "signals": []}
        self.assertIn("site lists no injury or negligence work", local_scoring.fail_reasons(lead, "law"))


class FinderWorkbookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        pages = self.tmp / "pages.json"
        pages.write_text(json.dumps({"https://strong.example/": STRONG_PAGE,
                                     "https://weak.example/": "<p>hello@weak.example</p>"}), encoding="utf-8")
        self.pages = pages

    def raws(self):
        def maps(**r):
            return {"source": "maps-cdp", "source_url": f"https://maps.google.com/?cid={r['place_id']}", **r}
        return [maps(company="Strong Dental", rating=4.8, review_count=200, place_id="S1", phone="03-9100 0001",
                     website="https://strong.example/"),
                maps(company="Weak Dental", rating=3.6, review_count=9, place_id="W1", phone="03-9100 0002",
                     website="https://weak.example/"),
                maps(company="Phone Dental", rating=3.9, review_count=5, place_id="P1", phone="03-9100 0003"),
                maps(company="Opted Out Dental", rating=3.1, review_count=4, place_id="O1", phone="03-9100 0004")]

    def test_find_daily_rows(self):
        result = local_finder.find_daily(niches=["dental"], areas=[CHERAS], search=None,
                                         fetch_page=local_finder.offline_page_fetch(self.pages),
                                         ledger_path=self.tmp / "offered.json", now=NOW,
                                         suppressed={"tel:+60391000004"}, raw_sources={"dental": self.raws()})
        rows = result["_workbook"]
        qualified = {r["company"]: r for r in rows["qualified"]}
        self.assertEqual(set(qualified), {"Weak Dental", "Phone Dental"})
        self.assertEqual(qualified["Weak Dental"]["status"], "email")
        self.assertEqual(qualified["Weak Dental"]["email"], "hello@weak.example")
        self.assertEqual(qualified["Phone Dental"]["status"], "call")
        self.assertEqual(qualified["Phone Dental"]["phone"], "+60391000003")
        unqualified = rows["unqualified"]
        self.assertEqual([r["company"] for r in unqualified], ["Strong Dental"])
        self.assertEqual(unqualified[0]["status"], "not qualified")
        self.assertIn("meets the 4.3 bar", unqualified[0]["reasons"])
        for r in rows["qualified"] + unqualified:
            self.assertLessEqual(set(wb.COLUMNS), set(r))
            self.assertEqual(r["date"], "2026-11-18")
            self.assertEqual(r["niche"], "dental")
            self.assertTrue(r["source_url"].startswith("https://maps.google.com/"))
            self.assertTrue(r["key"])
        self.assertNotIn("Opted Out Dental", json.dumps(rows))

    def cli(self, *extra):
        csv_path = self.tmp / "dental.csv"
        csv_path.write_text(
            "input_id,link,title,category,address,website,phone,review_count,review_rating,place_id,status,emails,source\n"
            "1,https://www.google.com/maps/place/A/data=x,Weak Dental,Dentist,1 Jalan,https://weak.example/,"
            "03-9100 0002,9,3.6,ChIJweak,,,maps-cdp\n"
            "2,https://www.google.com/maps/place/B/data=y,Strong Dental,Dentist,2 Jalan,https://strong.example/,"
            "03-9100 0001,200,4.8,ChIJstrong,,,maps-cdp\n", encoding="utf-8")
        suppression = self.tmp / "suppression.txt"
        suppression.write_text("", encoding="utf-8")
        out = self.tmp / "out"
        argv = ["--gosom-csv", f"dental={csv_path}", "--pages", str(self.pages), "--date", "2026-11-18",
                "--out", str(out), "--ledger", str(self.tmp / "offered.json"), "--suppression", str(suppression),
                *extra]
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            code = local_finder.main(argv)
        return code, out, printed.getvalue()

    def test_cli_writes_workbook_next_to_out_by_default(self):
        code, out, _ = self.cli()
        self.assertEqual(code, 0)
        self.assertEqual([r["company"] for r in read_csv(out / "leads-qualified.csv")], ["Weak Dental"])
        self.assertEqual([r["company"] for r in read_csv(out / "leads-unqualified.csv")], ["Strong Dental"])
        self.assertTrue((out / "leads.xlsx").is_file())
        daily = (out / "2026-11-18" / "daily-top.json").read_text(encoding="utf-8")
        self.assertNotIn("_workbook", daily)

    def test_cli_workbook_flag_and_exit_9_when_it_cannot_be_saved(self):
        target = self.tmp / "book" / "leads.xlsx"
        code, _, _ = self.cli("--workbook", str(target))
        self.assertEqual(code, 0)
        self.assertTrue(target.is_file())
        blocked = self.tmp / "blocked.xlsx"
        blocked.mkdir()  # a folder where the file should be: the save fails
        (self.tmp / "offered.json").unlink()
        code, out, printed = self.cli("--workbook", str(blocked), "--date", "2026-11-19")
        self.assertEqual(code, 9)
        self.assertTrue((out / "2026-11-19" / "daily-top.json").is_file())  # the list itself is kept
        self.assertIn("workbook", printed.lower())


if __name__ == "__main__":
    unittest.main()
