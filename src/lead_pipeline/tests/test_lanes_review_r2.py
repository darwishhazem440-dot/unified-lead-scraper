"""Frozen regressions for review lanes-r2 (Argon, 2026-11-18).

1. Leads moving Qualified -> Unqualified and Unqualified -> Qualified in the same update are never lost,
   whichever file replacement fails.
2. An unread law-firm website never gets "site lists no injury or negligence work".
3. search_lane LinkedIn mode looks up each company's website once per run, even when the same company
   appears in several results or queries (linkedin_rows takes an optional seen set shared by the caller).
"""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import leads_workbook as wb  # noqa: E402
import local_scoring  # noqa: E402
import search_lane  # noqa: E402
import site_signals  # noqa: E402
from tests.test_lanes_review_r1 import keys  # noqa: E402
from tests.test_source_lanes import BRAVE_KEY  # noqa: E402
from tests.test_workbook import row  # noqa: E402

NOW = datetime(2026, 11, 18, 2, 0, tzinfo=UTC)


class BothWaysMoveTests(unittest.TestCase):
    def test_moves_in_both_directions_survive_any_failed_replace(self):
        real = wb.os.replace
        for fail_at in (1, 2, 3, 4):
            with self.subTest(fail_at=fail_at):
                folder = Path(tempfile.mkdtemp())
                xlsx = folder / "leads.xlsx"
                wb.update({"qualified": [row("a", date="2026-11-17"), row("keep")],
                           "unqualified": [row("b", date="2026-11-17", status="not qualified")]}, xlsx)
                calls = {"n": 0}

                def flaky(src, dst):
                    calls["n"] += 1
                    if calls["n"] == fail_at:
                        raise OSError("disk full")
                    return real(src, dst)

                with mock.patch.object(wb.os, "replace", side_effect=flaky):
                    try:
                        wb.update({"unqualified": [row("a", status="not qualified")],
                                   "qualified": [row("b")]}, xlsx)
                    except OSError:
                        pass
                self.assertEqual(keys(folder), {"place:a", "place:b", "place:keep"})

    def test_both_ways_move_lands_in_the_right_sheets(self):
        folder = Path(tempfile.mkdtemp())
        xlsx = folder / "leads.xlsx"
        wb.update({"qualified": [row("a", date="2026-11-17")],
                   "unqualified": [row("b", date="2026-11-17", status="not qualified")]}, xlsx)
        self.assertEqual(wb.update({"unqualified": [row("a", status="not qualified")], "qualified": [row("b")]},
                                   xlsx), {"qualified": 1, "unqualified": 1})


class UnreadLawSiteTests(unittest.TestCase):
    def test_no_fit_claim_for_unread_site(self):
        lead = {"company": "Corp Law", "source": "brave-search", "rating": None, "review_count": None,
                "website": "https://corp.example/", "domain": "corp.example", "signals": [site_signals.NOT_READ]}
        reasons = local_scoring.fail_reasons(lead, "law")
        self.assertIn("website could not be read", reasons)
        self.assertNotIn("site lists no injury or negligence work", reasons)


class LinkedInDedupTests(unittest.TestCase):
    def test_each_company_looked_up_once(self):
        tmp = Path(tempfile.mkdtemp())
        queries = tmp / "q.txt"
        queries.write_text("law firm kuala lumpur\nlawyers kl\n", encoding="utf-8")
        lookups = []
        company = {"title": "Tan & Co | LinkedIn", "url": "https://my.linkedin.com/company/tan-co", "description": ""}

        def transport(url, headers):
            if "official+website" in url or "official%20website" in url:
                lookups.append(url)
                return {"status": 200, "headers": {}, "json": {"web": {"results": [
                    {"title": "Tan & Co", "url": "https://tanco.example/", "description": ""}]}}}
            return {"status": 200, "headers": {}, "json": {"web": {"results": [company, dict(company)]}}}

        with contextlib.redirect_stdout(io.StringIO()):
            code = search_lane.main(["--provider", "brave", "--mode", "linkedin", "--queries", str(queries),
                                     "--csv", str(tmp / "out.csv")], transport=transport, sleep=lambda s: None,
                                    env={"BRAVE_SEARCH_API_KEY": BRAVE_KEY}, cred_reader=lambda t: None)
        self.assertEqual(code, 0)
        self.assertEqual(len(lookups), 1)
        lines = (tmp / "out.csv").read_text(encoding="utf-8-sig").splitlines()
        self.assertEqual(len(lines), 2)  # header + one business
        self.assertNotIn(BRAVE_KEY, json.dumps(lines))


if __name__ == "__main__":
    unittest.main()
