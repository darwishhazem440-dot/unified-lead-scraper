"""Task 11 review round 1 (Sol t11-sol-final finding 1), written before the fix.

A listing whose company name or title is not a string must fail only its own source: the other sources still give
their leads, the problem names the malformed source, and the run exits PARTIAL.
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_leads_core import FIXTURE, NOW, hl, rc  # noqa: E402


def page(company, title):
    job = {"id": 1, "title": title, "slug": "jobs-malaysia-x", "company": {"name": company}}
    return ('<html><body><script id="__NEXT_DATA__" type="application/json">'
            + json.dumps({"props": {"pageProps": {"jobs": [job]}}}) + "</script></body></html>")


class TestR1F1_MalformedFieldsStayIsolated(unittest.TestCase):
    def check(self, bad_page):
        pages = {"bad": bad_page, "good": FIXTURE}
        leads, problems, code = hl._collect(pages.__getitem__, ["bad", "good"],
                                            hl.datetime.fromtimestamp(NOW).astimezone())
        self.assertEqual(len(leads), 4)
        self.assertEqual(len(problems), 1)
        self.assertIn("bad", problems[0])
        self.assertEqual(code, rc.ExitCode.PARTIAL)

    def test_numeric_company_name(self):
        self.check(page(12345, "Admin"))

    def test_numeric_title(self):
        self.check(page("Acme Sdn Bhd", 42))


if __name__ == "__main__":
    unittest.main()
