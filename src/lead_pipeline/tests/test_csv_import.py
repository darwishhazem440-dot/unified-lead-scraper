"""S20 Track A milestone 2: contract tests for build/csv_import.py (owner's harvester CSV exports).

Coordinator-written and frozen before the build. The owner's real files (Downloads/learning/data/leads.csv and
overnight_500_leads.csv, 1,683 rows) are Apollo exports of named employees whose primary_email was built as
first.last@<target domain> and stamped "VERIFIED 95%" without any mailbox check. The importer therefore keeps
company-level facts only and never carries a person's name, title, LinkedIn URL or guessed email into the
lead store. Fixtures are synthetic (fake names, .example domains).
Run: python -I build/tests/test_csv_import.py
"""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BUILD = TESTS.parent
FIX = TESTS / "fixtures" / "import"
sys.path.insert(0, str(BUILD))
import csv_import as ci  # noqa: E402
import lead_schema as ls  # noqa: E402
import pipeline as pl  # noqa: E402
import scoring  # noqa: E402
import leads_run  # noqa: E402

NOW = datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc)
A = FIX / "export-a.csv"
B = FIX / "export-b.csv"
PERSONAL_VALUES = (
    "Aminah", "Yusof", "Benjamin", "Chong", "Wei Ling", "Devi", "Raman", "Ethan Lim", "Farah", "Gopal", "Nair",
    "Hana", "Ismail", "Ivan", "Jason Ong", "linkedin", "aminah.yusof", "benjamin.tan", "hana.ismail",
    "jason.ong", "Managing Director", "Operations Manager", "Finance Manager", "pphosted", "aspmx",
    "VERIFIED 95", "95%",
)


def by_company(raws):
    return {r["company"]: r for r in raws}


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="leads m2 import "))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class ParseEmployees(unittest.TestCase):
    def test_counts_ranges_and_blanks(self):
        cases = {"12": 12, "814,000": 814000, "10,000+": 10000, "51-200": 200, " 8 ": 8,
                 "": None, None: None, "unknown": None, "1,001-5,000": 5000}
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(ci.parse_employees(value), expected)


class ReadRows(Tmp):
    def test_reads_both_column_orders_with_bom(self):
        path = self.tmp / "bom.csv"
        path.write_bytes(b"\xef\xbb\xbf" + A.read_bytes())
        rows = ci.read_rows(path)
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[0]["company"], "Kedai Roti Mawar")
        self.assertEqual(len(ci.read_rows(B)), 3)
        self.assertEqual(ci.read_rows(B)[0]["primary_email"], "hana.ismail@rotimawar.example")

    def test_header_names_are_stripped_and_lowercased(self):
        path = self.tmp / "caps.csv"
        path.write_text(" Company ,Primary_Email,Employees\nKedai X,a.b@x.example,5\n", encoding="utf-8")
        self.assertEqual(ci.read_rows(path), [{"company": "Kedai X", "primary_email": "a.b@x.example",
                                                "employees": "5"}])

    def test_file_without_company_column_is_rejected(self):
        path = self.tmp / "nocompany.csv"
        path.write_text("name,primary_email\nA B,a.b@x.example\n", encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            ci.read_rows(path)
        self.assertIn("nocompany.csv", str(caught.exception))
        self.assertIn("company", str(caught.exception))


class Convert(unittest.TestCase):
    def setUp(self):
        self.raws, self.report = ci.import_files([A, B])

    def test_one_lead_per_company_domain_across_files(self):
        self.assertEqual([r["company"] for r in self.raws],
                         ["Kedai Roti Mawar", "MegaCorp Malaysia", "Klinik Sentosa Kecil", "Bengkel Ethan",
                          '=HYPERLINK("http://evil.example")', "Bigger Group Bhd", "Kafe Jason"])

    def test_raw_lead_shape(self):
        roti = by_company(self.raws)["Kedai Roti Mawar"]
        self.assertEqual(roti, {
            "company": "Kedai Roti Mawar",
            "source": "csv-import",
            "source_url": "https://app.apollo.io/",
            "website": None,  # amended (M2 contract change 1): imported domains are unverified guesses
            "industry": "Bakery",
            "signals": ["employees: 12", "location: Kuala Lumpur, Malaysia",
                        "import domain (unverified): rotimawar.example", "import contacts: 3",
                        "import category: AI Automation Prospects"],
        })
        klinik = by_company(self.raws)["Klinik Sentosa Kecil"]
        self.assertEqual(klinik["signals"], ["employees: 51-200", "location: Ipoh, Malaysia",
                                             "import domain (unverified): kliniksentosa.example", "import contacts: 1",
                                             "import category: Technology & Business Leadership"])

    def test_free_mail_gives_no_website(self):
        ethan = by_company(self.raws)["Bengkel Ethan"]
        self.assertIsNone(ethan["website"])
        self.assertNotIn("gmail", json.dumps(ethan))

    def test_unknown_size_is_kept_and_has_no_employee_signal(self):
        jason = by_company(self.raws)["Kafe Jason"]
        self.assertIsNone(jason["website"])
        self.assertIn("import domain (unverified): kafejason.example", jason["signals"])
        self.assertFalse(any(s.startswith("employees:") for s in jason["signals"]))

    def test_report(self):
        self.assertEqual(self.report["rows"], 10)
        self.assertEqual(self.report["leads"], 7)
        self.assertEqual(self.report["skipped"], {"no company": 1})
        self.assertEqual(self.report["merged_rows"], 2)
        self.assertEqual(self.report["no_domain"], 1)
        self.assertEqual(self.report["unverified_domains"], 6)
        self.assertNotIn("no_website", self.report)
        self.assertEqual(self.report["guessed_emails_dropped"], 10)
        self.assertEqual(self.report["claimed_verified_ignored"], 9)
        self.assertEqual(self.report["personal_fields_dropped"],
                         ["confidence_score", "email_status", "linkedin_url", "mail_provider", "name",
                          "outreach_channel", "primary_email", "primary_mx", "title"])
        self.assertEqual(self.report["files"], [A.name, B.name])

    def test_no_personal_data_leaves_the_importer(self):
        dumped = json.dumps(self.raws, ensure_ascii=False)
        self.assertNotIn("@", dumped)
        for value in PERSONAL_VALUES:
            with self.subTest(value=value):
                self.assertNotIn(value.lower(), dumped.lower())

    def test_max_employees_none_keeps_large_companies(self):
        raws, report = ci.import_files([A, B], max_employees=None)
        self.assertIn("MegaCorp Malaysia", by_company(raws))
        self.assertIn("Bigger Group Bhd", by_company(raws))
        self.assertEqual(report["skipped"], {"no company": 1})

    def test_explicit_max_employees_cap_still_filters(self):
        raws, report = ci.import_files([A, B], max_employees=200)
        self.assertNotIn("MegaCorp Malaysia", by_company(raws))
        self.assertNotIn("Bigger Group Bhd", by_company(raws))
        self.assertEqual(report["skipped"], {"no company": 1, "over max employees": 2})

    def test_deterministic(self):
        self.assertEqual(ci.import_files([A, B]), (self.raws, self.report))

    def test_rows_without_email_column_still_import(self):
        raws, report = ci.convert([{"company": "Kedai Y", "employees": "3"}], source="csv-import")
        self.assertEqual(raws[0]["website"], None)
        self.assertEqual(report["guessed_emails_dropped"], 0)
        self.assertEqual(report["personal_fields_dropped"], [])


class IntoPipeline(Tmp):
    def test_store_accepts_every_raw_and_rerun_adds_nothing(self):
        raws, _ = ci.import_files([A, B])
        store = pl.LeadStore(self.tmp)
        new, problems = store.add(raws, NOW)
        self.assertEqual((len(new), problems), (7, []))
        self.assertEqual(store.leads["name:kedai roti mawar"]["industry"], "bakery")
        again, _ = store.add(ci.import_files([A, B])[0], NOW)
        self.assertEqual(again, [])

    def test_leads_run_import_end_to_end_offline(self):
        pages = {
            "https://rotimawar.example": ('<title>Roti Mawar Bakery</title><meta name="viewport">'
                                          '<a href="mailto:hello@rotimawar.example">x</a>'),
            "https://kliniksentosa.example": '<meta name="viewport">no email here',
            "https://kedaiklang.example": "<p>(c) 2019</p>",
            "https://kafejason.example": '<meta name="viewport">',
            "https://megacorp.example": '<meta name="viewport">',
            "https://biggergroup.example": '<meta name="viewport">',
        }
        pages_path = self.tmp / "pages.json"
        pages_path.write_text(json.dumps(pages), encoding="utf-8")
        root = self.tmp / "root"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = leads_run.main(["--root", str(root), "--import-csv", str(A), "--import-csv", str(B),
                                   "--pages", str(pages_path), "--date", "2026-11-10"])
        text = out.getvalue()
        self.assertEqual(code, 0, text)
        self.assertIn("Import: 10 rows -> 7 leads", text)
        batch = json.loads((root / "outbox" / "2026-11-10" / "batch.json").read_text(encoding="utf-8"))
        self.assertEqual([i["to"] for i in batch["items"]], ["hello@rotimawar.example"])
        for path in (root / "leads.json", root / "leads.csv", root / "outbox" / "2026-11-10" / "morning-list.md"):
            content = path.read_text(encoding="utf-8-sig").lower()
            for value in PERSONAL_VALUES:
                with self.subTest(file=path.name, value=value):
                    self.assertNotIn(value.lower(), content)
        csv_text = (root / "leads.csv").read_text(encoding="utf-8-sig")
        self.assertIn("'=HYPERLINK", csv_text)
        leads = json.loads((root / "leads.json").read_text(encoding="utf-8"))["leads"]
        roti = leads["name:kedai roti mawar"]
        self.assertEqual(roti["website"], "https://rotimawar.example")
        self.assertIn("import domain confirmed on homepage: rotimawar.example", roti["signals"])
        klinik = leads["name:klinik sentosa kecil"]
        self.assertIsNone(klinik["website"])
        self.assertIn("import domain not confirmed: kliniksentosa.example", klinik["signals"])
        self.assertIn("+0 website not confirmed (imported domain)", klinik["reasons"])
        self.assertNotIn("+30 no website on record", klinik["reasons"])

    def test_leads_run_max_employees_option(self):
        root = self.tmp / "root2"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = leads_run.main(["--root", str(root), "--import-csv", str(A), "--max-employees", "1000000",
                                   "--date", "2026-11-10"])
        self.assertIn(code, (0, 1), out.getvalue())
        self.assertIn("Import: 7 rows -> 5 leads", out.getvalue())
        self.assertIn("name:megacorp malaysia", json.loads((root / "leads.json").read_text(encoding="utf-8"))["leads"])

    def test_leads_run_bad_import_file_fails_cleanly(self):
        bad = self.tmp / "bad.csv"
        bad.write_text("name\nA B\n", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = leads_run.main(["--root", str(self.tmp / "root3"), "--import-csv", str(bad)])
        self.assertEqual(code, 2)
        self.assertIn("import error", out.getvalue())
        self.assertFalse((self.tmp / "root3" / "leads.json").exists())


# ------------------------------------------------------------------ M2 contract change 1: domain check
# The owner's real file holds domains guessed from the company's first word (e.g. "The Project 3 & OnerPro"
# -> project.com, "Stealth" -> stealth.com). A guessed domain is only used after its homepage names the company.
class DomainCheck(unittest.TestCase):
    def test_distinctive_tokens(self):
        cases = {"The Project 3 & OnerPro Klang Valley": ["project", "onerpro"],
                 "Kedai Roti Mawar": ["roti", "mawar"],
                 "Sapura Holdings Sdn. Bhd.": ["sapura"],
                 "HT Group": [],
                 "Olive Technologies (SAP Gold Partner)": ["olive", "sap"],
                 "12 Kedai Sdn Bhd": [],
                 "": []}
        for company, expected in cases.items():
            with self.subTest(company=company):
                self.assertEqual(ci.distinctive_tokens(company), expected)

    def test_match_company_page(self):
        self.assertTrue(ci.match_company_page("Kedai Roti Mawar", "<title>Roti Mawar Bakery</title>"))
        self.assertTrue(ci.match_company_page("Kedai Roti Mawar", "<p>Welcome to ROTI-MAWAR!</p>"))
        self.assertTrue(ci.match_company_page("Sapura Holdings Sdn. Bhd.", "<title>Sapura Energy</title>"))
        self.assertFalse(ci.match_company_page("The Project 3 & OnerPro Klang Valley",
                                               "<title>Project.com - premium domain names</title>"))
        self.assertFalse(ci.match_company_page("HT Group", "<title>HT Group</title>"))  # nothing distinctive
        self.assertFalse(ci.match_company_page("Kedai Roti Mawar",
                                               "<script>var x='roti mawar'</script><p>other shop</p>"))
        self.assertFalse(ci.match_company_page("Kedai Roti Mawar", None))

    def lead(self, company, signals=(), website=None):
        return ls.make_lead({"company": company, "source": "csv-import", "source_url": "https://app.apollo.io/",
                             "website": website, "signals": list(signals)}, now=NOW)

    def test_enricher(self):
        pages = {"https://rotimawar.example": ('<title>Roti Mawar</title><a href="mailto:hello@rotimawar.example">'
                                               'x</a><a href="mailto:x@other.example">y</a>'),
                 "https://project.example": "<title>Project - domain for sale</title>"}
        calls = []

        def fetch(url):
            calls.append(url)
            return pages[url]

        site_calls = []

        def site_enricher(lead):
            site_calls.append(lead["company"])
            return {"signals": ["site: from site enricher"]}

        enrich = ci.make_domain_check_enricher(fetch, 2026, site_enricher)
        confirmed = enrich(self.lead("Kedai Roti Mawar", ["import domain (unverified): rotimawar.example"]))
        self.assertEqual(confirmed["website"], "https://rotimawar.example")
        self.assertEqual((confirmed["email"], confirmed["email_source_url"]),
                         ("hello@rotimawar.example", "https://rotimawar.example"))
        self.assertIn("import domain confirmed on homepage: rotimawar.example", confirmed["signals"])
        self.assertIn("site: no whatsapp link", confirmed["signals"])
        rejected = enrich(self.lead("The Project 3 & OnerPro", ["import domain (unverified): project.example"]))
        self.assertEqual(rejected, {"signals": ["import domain not confirmed: project.example"]})
        self.assertEqual(calls, ["https://rotimawar.example", "https://project.example"])
        self.assertEqual(site_calls, [])
        with_site = enrich(self.lead("Kedai Lain", website="https://lain.example"))
        self.assertEqual(with_site, {"signals": ["site: from site enricher"]})
        self.assertEqual(site_calls, ["Kedai Lain"])
        for bad in ("127.0.0.1", "facebook.com", "x y", ""):
            with self.subTest(bad=bad):
                self.assertEqual(enrich(self.lead("Kedai Roti Mawar", [f"import domain (unverified): {bad}"])), {})
        self.assertEqual(enrich(self.lead("Kedai Tanpa Domain")), {})
        self.assertEqual(len(calls), 2)
        self.assertEqual(site_calls, ["Kedai Lain"])

    def test_scoring_does_not_claim_no_website_for_unconfirmed_domains(self):
        for signal in ("import domain (unverified): rotimawar.example",
                       "import domain not confirmed: rotimawar.example"):
            with self.subTest(signal=signal):
                _, reasons = scoring.score_lead(self.lead("Kedai Roti Mawar", [signal]))
                self.assertIn("+0 website not confirmed (imported domain)", reasons)
                self.assertNotIn("+30 no website on record", reasons)
        _, reasons = scoring.score_lead(self.lead("Kedai Tanpa Laman"))
        self.assertIn("+30 no website on record", reasons)


if __name__ == "__main__":
    unittest.main()
