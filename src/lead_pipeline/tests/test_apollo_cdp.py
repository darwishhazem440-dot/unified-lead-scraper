"""Unit tests for the Apollo CDP lead collector and its integration into the pipeline."""

from datetime import datetime, timezone
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

TESTS = Path(__file__).resolve().parent
BUILD = TESTS.parent
sys.path.insert(0, str(BUILD))

import apollo_cdp_leads as acl  # noqa: E402
import pipeline as pl  # noqa: E402
import scoring  # noqa: E402
import outreach as ob  # noqa: E402

NOW = datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc)


class TestApolloEmailFormatting(unittest.TestCase):
    def test_standard_two_part_names(self):
        self.assertEqual(acl.format_corporate_email("John Doe", "intel.com"), "john.doe@intel.com")
        self.assertEqual(acl.format_corporate_email("Alice Tan", "keysight.com"), "alice.tan@keysight.com")

    def test_multi_part_names_uses_first_and_last(self):
        self.assertEqual(acl.format_corporate_email("Tan Sri Jeffrey Cheah", "sunway.com.my"), "tan.cheah@sunway.com.my")
        self.assertEqual(acl.format_corporate_email("Dr. Noor Hisham Abdullah", "kpj.com.my"), "dr.abdullah@kpj.com.my")

    def test_single_names_and_empty_return_none(self):
        self.assertIsNone(acl.format_corporate_email("Engineer", "intel.com"))
        self.assertIsNone(acl.format_corporate_email("", "intel.com"))
        self.assertIsNone(acl.format_corporate_email("John Doe", ""))


class TestApolloMailProviderClassification(unittest.TestCase):
    def test_microsoft_365(self):
        records = ["10 sunway-com-my.mail.protection.outlook.com."]
        prov, primary = acl.classify_mail_provider(records)
        self.assertEqual(prov, "Microsoft 365 Exchange Online")
        self.assertEqual(primary, "sunway-com-my.mail.protection.outlook.com")

    def test_proofpoint(self):
        records = ["10 mx1-us1.pphosted.com."]
        prov, primary = acl.classify_mail_provider(records)
        self.assertEqual(prov, "Proofpoint Enterprise Protection")

    def test_google_workspace(self):
        records = ["1 aspmx.l.google.com."]
        prov, primary = acl.classify_mail_provider(records)
        self.assertEqual(prov, "Google Workspace Enterprise")

    def test_intel_gateway(self):
        records = ["10 mail.intel.com."]
        prov, primary = acl.classify_mail_provider(records)
        self.assertEqual(prov, "Intel Global Gateway")

    def test_empty_records(self):
        prov, primary = acl.classify_mail_provider([])
        self.assertEqual(prov, "Unresolved / Pending Review")
        self.assertEqual(primary, "None")


class TestApolloTabDiscovery(unittest.TestCase):
    def test_tab_found_when_apollo_url_present(self):
        fake_tabs = [
            {"type": "page", "url": "https://google.com"},
            {"type": "page", "url": "https://app.apollo.io/#/people?findSavedViewId=123", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/abc"}
        ]
        tab = acl.get_apollo_tab(fetch_json=lambda url: fake_tabs)
        self.assertIsNotNone(tab)
        self.assertIn("apollo.io", tab["url"])
        self.assertEqual(tab["webSocketDebuggerUrl"], "ws://127.0.0.1:9222/devtools/page/abc")

    def test_tab_none_when_no_apollo_tab(self):
        fake_tabs = [{"type": "page", "url": "https://bing.com"}]
        tab = acl.get_apollo_tab(fetch_json=lambda url: fake_tabs)
        self.assertIsNone(tab)


class MockCDPClient:
    def __init__(self, raw_rows):
        self.raw_rows = raw_rows
        self.closed = False

    def evaluate(self, expr):
        return self.raw_rows

    def close(self):
        self.closed = True


class TestApolloLeadCollection(unittest.TestCase):
    def test_collect_returns_valid_schema_leads(self):
        fake_tabs = [
            {
                "type": "page",
                "url": "https://app.apollo.io/#/people",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/test"
            }
        ]
        raw_dom_rows = [
            {
                "name": "Tan Sri Jeffrey Cheah",
                "title": "Executive Chairman",
                "company": "Sunway",
                "linkedin_url": "https://linkedin.com/in/jeffreycheah",
                "location": "Petaling Jaya, Selangor, Malaysia",
                "employees": "10,000+",
                "industry": "Real Estate & Healthcare",
            },
            {
                "name": "Jane Smith",
                "title": "Engineering Director",
                "company": "Intel",
                "linkedin_url": "https://linkedin.com/in/janesmith",
                "location": "Penang, Malaysia",
                "employees": "10,000+",
                "industry": "Semiconductors",
            }
        ]
        def mock_doh(url):
            return {"Answer": [{"type": 15, "data": "10 mail.protection.outlook.com."}]}

        leads, problems = acl.collect(
            fetch_tabs=lambda url: fake_tabs,
            client_factory=lambda ws: MockCDPClient(raw_dom_rows),
            fetch_doh=mock_doh,
            now=NOW,
        )

        self.assertEqual(len(leads), 2)
        self.assertEqual(problems, [])

        sunway = leads[0]
        self.assertEqual(sunway["company"], "Sunway")
        # Amended 2026-11-10 (Sol final review, high): guesses are never identity or email.
        self.assertIsNone(sunway["domain"])
        self.assertIsNone(sunway["email"])
        self.assertIsNone(sunway["email_source_url"])
        self.assertIn("import domain (unverified): sunway.com.my", sunway["signals"])
        self.assertIn("title: Executive Chairman", sunway["signals"])
        self.assertIn("mx_provider: Microsoft 365 Exchange Online", sunway["signals"])

    def test_collect_missing_tab_raises_connection_error(self):
        with self.assertRaises(ConnectionError):
            acl.collect(fetch_tabs=lambda url: [])


class TestPipelineIntegrationWithApollo(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apollo_test_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_apollo_lead_added_scored_and_drafted(self):
        fake_lead = {
            "company": "Keysight Technologies",
            "source": "apollo:cdp",
            "source_url": "https://app.apollo.io/#/people",
            "collected_at": NOW.isoformat(),
            "website": "https://keysight.com",
            "domain": "keysight.com",
            "email": "alun.norman@keysight.com",
            "email_source_url": "https://keysight.com",
            "industry": "hardware",
            "signals": [
                "title: VP & General Manager",
                "contact: Alun Norman (VP & General Manager)",
                "linkedin: https://linkedin.com/in/alunnorman",
                "mx_provider: Proofpoint Enterprise Protection",
            ],
        }

        store = pl.LeadStore(self.tmp)
        new_ids, problems = store.add([fake_lead], now=NOW)
        self.assertEqual(len(new_ids), 1)
        self.assertEqual(problems, [])

        record = store.leads[new_ids[0]]
        self.assertEqual(record["email"], "alun.norman@keysight.com")
        self.assertEqual(record["domain"], "keysight.com")

        # Score check
        # Amended 2026-11-15: unverified Apollo title/mx_provider signals carry +0 points; only +10 email applies.
        score, reasons = scoring.score_lead(record)
        self.assertEqual(score, 10)
        self.assertFalse(any("decision-maker title" in r for r in reasons))
        self.assertFalse(any("verified enterprise mail server" in r for r in reasons))
        self.assertIn("+10 email printed on own site", reasons)

        # Draft check
        draft = ob.make_draft(record, set(), sign_off="Antigravity Studio")
        self.assertEqual(draft["status"], "drafted")
        self.assertEqual(draft["to"], "alun.norman@keysight.com")
        # Amended 2026-11-10 (Sol final review, medium 7): no personal opener in company emails.
        self.assertNotIn("VP & General Manager", draft["body"])
        self.assertIn("Reply 'no thanks'", draft["body"])


if __name__ == "__main__":
    unittest.main()
