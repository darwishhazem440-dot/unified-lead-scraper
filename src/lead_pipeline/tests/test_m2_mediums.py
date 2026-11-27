"""Regression tests for the medium findings 4-9 of the Sol final review (2026-11-10).

Coordinator-written after a Flash fix round (owner asked for Flash first, coordinator revises).
Evidence: ~/.claude/reviews/Leads/2026-11-10-s20-m2-final-sol. Fixtures are synthetic.
"""
from pathlib import Path
import sys
import unittest
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))

import csv_import as ci  # noqa: E402
import leads_run  # noqa: E402
import outreach as ob  # noqa: E402


def row(company, email, employees="5"):
    return {"category": "x", "name": "Fake Person", "title": "Owner", "company": company,
            "employees": employees, "industry": "retail", "primary_email": email}


class CompanyPageMatching(unittest.TestCase):
    def test_token_inside_another_word_is_not_a_match(self):  # item 4
        self.assertFalse(ci.match_company_page("Ace Technologies", "<title>Space Labs</title><p>Space Labs</p>"))
        self.assertFalse(ci.match_company_page("Roti Mawar", "<p>Protim Awards</p>"))

    def test_whole_words_and_joined_name_match(self):  # item 4
        self.assertTrue(ci.match_company_page("Roti Mawar", "<p>Welcome to Kedai Roti Mawar!</p>"))
        self.assertTrue(ci.match_company_page("Roti Mawar", "<title>RotiMawar bakery</title>"))
        self.assertTrue(ci.match_company_page("Roti Mawar", "<p>roti-mawar, since 1999</p>"))

    def test_hidden_text_is_not_evidence(self):  # item 5
        for hidden in ('<p hidden>Roti Mawar</p>', '<div style="display: none"><b>Roti Mawar</b></div>',
                       '<span style="VISIBILITY:hidden">Roti Mawar</span>', '<div aria-hidden="true">Roti Mawar</div>',
                       '<section inert><p>Roti Mawar</p></section>'):
            with self.subTest(hidden=hidden):
                self.assertFalse(ci.match_company_page("Roti Mawar", hidden + "<p>This domain is for sale</p>"))

    def test_visible_text_after_a_hidden_block_still_counts(self):  # item 5
        html = '<div hidden><br><img src="x"><p>other</p></div><p>Roti Mawar</p>'
        self.assertTrue(ci.match_company_page("Roti Mawar", html))


class GuessedDomainGrouping(unittest.TestCase):
    def test_different_companies_on_one_guessed_domain_stay_separate(self):  # item 6
        raws, _ = ci.convert([row("Project Alpha", "a.person@project.example"),
                              row("Project Beta", "b.person@project.example")])
        self.assertEqual(sorted(r["company"] for r in raws), ["Project Alpha", "Project Beta"])
        for raw in raws:
            self.assertIn("import domain (unverified): project.example", raw["signals"])

    def test_legal_suffix_variants_are_still_one_company(self):  # item 6, keeps the M2 contract
        raws, _ = ci.convert([row("Kedai Roti Mawar", "a.person@rotimawar.example"),
                              row("Kedai Roti Mawar Sdn Bhd", "b.person@rotimawar.example")])
        self.assertEqual(len(raws), 1)


class NoPersonalOpener(unittest.TestCase):
    def test_title_signal_never_reaches_the_draft(self):  # item 7
        record = {"lead_id": "dom:kedai.example", "company": "Kedai Contoh", "website": "https://kedai.example",
                  "domain": "kedai.example", "email": "hello@kedai.example",
                  "email_source_url": "https://kedai.example", "industry": "retail", "score": 50,
                  "reasons": ["+10 x"], "signals": ["contact: Alice Tan", "title: Owner", "contact: Bob Lim (Owner)"]}
        draft = ob.make_draft(record, set(), sign_off="KedaiWeb")
        self.assertEqual(draft["status"], "drafted")
        self.assertNotIn("profile", draft["body"].lower())
        self.assertNotIn("Owner", draft["body"])


class HealthWrapper(unittest.TestCase):
    def wrap(self, enrich, signals=("health: down",)):
        patches = [mock.patch.object(leads_run.site_health, "check_site", return_value={"fake": True}),
                   mock.patch.object(leads_run.site_health, "health_signals", return_value=list(signals)),
                   mock.patch.object(leads_run.mail_dns, "lookup_mx", side_effect=OSError("no dns"))]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        return leads_run._with_health(enrich, "FETCH", 2026), mocks[0]

    def test_newly_confirmed_website_is_checked_in_the_same_run(self):  # item 8
        updates = {"website": "https://kedai.example", "signals": ["import domain confirmed on homepage: kedai.example"]}
        enrich, check_site = self.wrap(lambda lead: dict(updates))
        result = enrich({"company": "Kedai Contoh", "website": None, "domain": None, "signals": []})
        check_site.assert_called_once_with("https://kedai.example", "FETCH", 2026)
        self.assertEqual(result["website"], "https://kedai.example")
        self.assertEqual(result["signals"], ["import domain confirmed on homepage: kedai.example", "health: down"])

    def test_health_is_recorded_when_content_fetch_fails(self):  # item 9
        def failing(lead):
            raise OSError("HTTP 500")
        enrich, check_site = self.wrap(failing)
        result = enrich({"company": "Kedai Contoh", "website": "https://kedai.example", "domain": "kedai.example"})
        check_site.assert_called_once()
        self.assertEqual(result, {"signals": ["health: down"]})

    def test_failure_without_health_evidence_still_raises(self):  # item 9
        def failing(lead):
            raise OSError("HTTP 500")
        enrich, _ = self.wrap(failing, signals=())
        with self.assertRaises(OSError):
            enrich({"company": "Kedai Contoh", "website": "https://kedai.example", "domain": "kedai.example"})

    def test_failure_on_a_lead_without_website_still_raises(self):  # item 9
        def failing(lead):
            raise ValueError("bad page")
        enrich, check_site = self.wrap(failing)
        with self.assertRaises(ValueError):
            enrich({"company": "Kedai Contoh", "website": None, "domain": None})
        check_site.assert_not_called()


if __name__ == "__main__":
    unittest.main()
