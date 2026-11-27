"""Regression tests for the three HIGH findings of the Sol final review of merged main (2026-11-10).

Coordinator-written and frozen before the fix. Evidence: ~/.claude/reviews/Leads/2026-11-10-s20-m2-final-sol.
H1  Apollo: a guessed first.last@domain address never enters email / email_source_url (or the record at all).
H2  Apollo: a domain inferred from the company name is never website / domain identity; it is carried only as
    the signal "import domain (unverified): <domain>", the same gate csv_import uses.
H3  Obscura: redirects and subresources cannot be SSRF-checked, so --obscura is refused by leads_run.
Fixtures are synthetic.
"""
import contextlib
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

TESTS = Path(__file__).resolve().parent
BUILD = TESTS.parent
sys.path.insert(0, str(BUILD))

import apollo_cdp_leads as acl  # noqa: E402
import leads_run  # noqa: E402
import obscura_fetch as of  # noqa: E402
import outreach as ob  # noqa: E402
import pipeline as pl  # noqa: E402

NOW = datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc)
TABS = [{"type": "page", "url": "https://app.apollo.io/#/people",
         "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/test"}]
ROWS = [
    {"name": "Aminah Yusof", "title": "Owner", "company": "Grab Bag Cafe", "linkedin_url": "", "industry": "cafe"},
    {"name": "Benjamin Tan", "title": "Director", "company": "Roti Mawar Sdn Bhd", "linkedin_url": "", "industry": "bakery"},
    {"name": "Hana Ismail", "title": "", "company": "Intel", "linkedin_url": "", "industry": "semiconductors"},
]
UNVERIFIED = "import domain (unverified): "


class FakeClient:
    def __init__(self, rows):
        self.rows = rows

    def evaluate(self, expression):
        return self.rows

    def close(self):
        pass


def collect(rows=ROWS, mx=True):
    answer = {"Answer": [{"type": 15, "data": "10 mail.protection.outlook.com."}]} if mx else {"Status": 3}
    leads, problems = acl.collect(
        fetch_tabs=lambda url: TABS,
        client_factory=lambda ws: FakeClient(rows),
        fetch_doh=lambda url: answer,
        now=NOW,
    )
    return leads, problems


class ApolloNeverVerifiesGuesses(unittest.TestCase):
    def test_no_email_fields_with_or_without_mx(self):
        for mx in (True, False):
            leads, problems = collect(mx=mx)
            self.assertEqual(problems, [])
            self.assertEqual(len(leads), 3)
            for lead in leads:
                with self.subTest(mx=mx, company=lead["company"]):
                    self.assertIsNone(lead.get("email"))
                    self.assertIsNone(lead.get("email_source_url"))

    def test_no_guessed_address_anywhere_in_the_record(self):
        leads, _ = collect()
        dumped = json.dumps(leads).lower()
        for value in ("@", "aminah.yusof", "benjamin.tan", "hana.ismail"):
            with self.subTest(value=value):
                self.assertNotIn(value, dumped)

    def test_inferred_domain_is_not_identity(self):
        leads, _ = collect()
        for lead in leads:
            with self.subTest(company=lead["company"]):
                self.assertIsNone(lead.get("website"))
                self.assertIsNone(lead.get("domain"))

    def test_inferred_domain_is_carried_as_unverified_signal_only(self):
        leads, _ = collect()
        for lead in leads:
            with self.subTest(company=lead["company"]):
                marked = [s for s in lead["signals"] if s.startswith(UNVERIFIED)]
                self.assertLessEqual(len(marked), 1)
                for signal in lead["signals"]:
                    if not signal.startswith(UNVERIFIED):
                        self.assertNotIn("grab.com", signal)
                        self.assertNotIn("intel.com", signal)
        intel = [lead for lead in leads if lead["company"] == "Intel"][0]
        self.assertIn(UNVERIFIED + "intel.com", intel["signals"])


class ApolloThroughThePipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sol_final_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_collected_leads_are_stored_separately_and_never_drafted(self):
        leads, _ = collect()
        store = pl.LeadStore(self.tmp)
        new_ids, problems = store.add(leads, now=NOW)
        self.assertEqual(problems, [])
        self.assertEqual(len(new_ids), 3)
        for lead_id in new_ids:
            record = store.leads[lead_id]
            with self.subTest(lead=lead_id):
                self.assertFalse(record.get("email"))
                self.assertFalse(record.get("website"))
                draft = ob.make_draft(record, set(), sign_off="KedaiWeb")
                self.assertNotEqual(draft["status"], "drafted")
                self.assertFalse(draft.get("to"))


class ObscuraIsRefused(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sol_final_"))
        self.exe = self.tmp / "obscura.exe"
        self.exe.write_bytes(b"")
        self.fixture = self.tmp / "leads.json"
        self.fixture.write_text("[]", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_leads_run_refuses_obscura_before_any_work(self):
        err = io.StringIO()
        with mock.patch.object(of, "make_obscura_fetch") as make, \
                self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(err):
            leads_run.main(["--root", str(self.tmp / "data"), "--fixture", str(self.fixture),
                            "--date", "2026-11-10", "--obscura", str(self.exe)])
        self.assertNotEqual(stop.exception.code, 0)
        make.assert_not_called()
        self.assertIn("--obscura is disabled", err.getvalue())
        self.assertFalse((self.tmp / "data").exists())


if __name__ == "__main__":
    unittest.main()
