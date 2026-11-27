"""Regression tests for Sol's review of S20 M2 mediums (2026-11-10).

Evidence: ~/.claude/reviews/Leads/2026-11-10-s20-m2-mediums-sol/findings.json.
Fixtures are synthetic.
"""
import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TESTS = Path(__file__).resolve().parent
BUILD = TESTS.parent
REPO = BUILD.parent
sys.path.insert(0, str(BUILD))

import csv_import as ci  # noqa: E402
import leads_run  # noqa: E402
import mail_dns as md  # noqa: E402
import site_health as sh  # noqa: E402

SCHEDULED_HARVEST_PS1 = REPO / "bin" / "scheduled_harvest.ps1"


def row(company, email, employees="5"):
    return {
        "category": "x",
        "name": "Fake Person",
        "title": "Owner",
        "company": company,
        "employees": employees,
        "industry": "retail",
        "primary_email": email,
    }


class VisibleTextParserHardening(unittest.TestCase):
    def test_malformed_and_self_closing_non_void_tags_stay_hidden(self):
        cases = [
            "<div hidden></span>Roti Mawar</div>",
            "<div hidden/>Roti Mawar</div>",
            "<div hidden/>Roti Mawar",
            "<span style='display:none'/>Roti Mawar<p>Roti Mawar</p>",
            "<div><span hidden>x</div><p>Roti Mawar</p>",
        ]
        for html in cases:
            with self.subTest(html=html):
                self.assertFalse(ci.match_company_page("Roti Mawar", html))

    def test_title_inside_hidden_ancestor_or_hidden_title_is_ignored(self):
        cases = [
            "<div hidden><svg><title>Roti Mawar</title></svg></div>",
            "<head hidden><title>Roti Mawar</title></head>",
            "<head><title hidden>Roti Mawar</title></head>",
            "<title style='display:none'>Roti Mawar</title>",
            "<head>Roti Mawar</head>",
        ]
        for html in cases:
            with self.subTest(html=html):
                self.assertFalse(ci.match_company_page("Roti Mawar", html))

    def test_css_comments_in_style_do_not_bypass_hidden_detection(self):
        cases = [
            '<div style="display:/**/none">Roti Mawar</div>',
            '<div style="display: /* hidden */ none">Roti Mawar</div>',
            '<span style="visibility: /* comment */ hidden">Roti Mawar</span>',
            '<span style="VISIBILITY:/**/HIDDEN">Roti Mawar</span>',
        ]
        for html in cases:
            with self.subTest(html=html):
                self.assertFalse(ci.match_company_page("Roti Mawar", html))

    def test_valid_visible_title_and_svg_remain_accepted(self):
        self.assertTrue(ci.match_company_page("Roti Mawar", "<head><title>Roti Mawar Bakery</title></head>"))
        self.assertTrue(
            ci.match_company_page("Roti Mawar", '<svg><path hidden="hidden"/></svg><p>Roti Mawar</p>')
        )


class EmptyCoreLegalSuffixGrouping(unittest.TestCase):
    def test_all_generic_legal_suffix_variants_still_merge(self):
        raws, _ = ci.convert([
            row("Global Solutions", "a.person@global.example"),
            row("Global Solutions Sdn Bhd", "b.person@global.example"),
        ])
        self.assertEqual(len(raws), 1)
        self.assertIn("import contacts: 2", raws[0]["signals"])

    def test_different_all_generic_companies_on_one_guessed_domain_stay_separate(self):
        raws, _ = ci.convert([
            row("Global Solutions", "a.person@global.example"),
            row("Asia Solutions", "b.person@global.example"),
        ])
        self.assertEqual(sorted(r["company"] for r in raws), ["Asia Solutions", "Global Solutions"])


class HealthPartialRetry(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="leads m2 retry "))
        self.fixture = self.tmp / "leads.json"
        self.fixture.write_text(
            json.dumps([{
                "company": "Kedai Contoh",
                "source": "fixture",
                "source_url": "https://directory.example/kedai-contoh",
                "website": "https://kedai.example",
            }]),
            encoding="utf-8",
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_once(self, content_fn, health_fn):
        root = self.tmp / "root"
        out = io.StringIO()
        with mock.patch.object(sh, "make_live_fetch", return_value=health_fn), \
                mock.patch.object(
                    md,
                    "default_get_json",
                    return_value={"Status": 0, "Answer": [{"type": 15, "data": "1 aspmx.l.google.com."}]},
                ), \
                mock.patch.object(leads_run.hiredly_leads, "default_fetch", return_value=content_fn), \
                mock.patch.object(leads_run, "check_public_url", return_value=None), \
                contextlib.redirect_stdout(out):
            code = leads_run.main([
                "--root", str(root),
                "--fixture", str(self.fixture),
                "--live-enrich",
                "--health",
                "--date", "2026-11-10",
            ])
        store = json.loads((root / "leads.json").read_text(encoding="utf-8"))["leads"]
        return code, out.getvalue(), store["dom:kedai.example"]

    def test_two_run_recovery_after_transient_content_timeout_with_health(self):
        calls = {"n": 0}

        def content_fetch(url):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("transient content timeout")
            return '<meta name="viewport"><a href="mailto:hello@kedai.example">Contact</a>'

        def health_fetch(url):
            return {"final_url": url, "status": 200, "body": "<html>ok</html>", "seconds": 0.1, "headers": {}}

        code1, _, lead1 = self._run_once(content_fetch, health_fetch)
        self.assertEqual(code1, 1)
        self.assertEqual(lead1["stage"], "collected")
        self.assertIn("mail: google workspace", lead1["signals"])
        self.assertIsNone(lead1["email"])

        code2, _, lead2 = self._run_once(content_fetch, health_fetch)
        self.assertEqual(code2, 0)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(lead2["stage"], "drafted")
        self.assertEqual(lead2["email"], "hello@kedai.example")
        self.assertEqual(lead2["draft"]["status"], "drafted")

    def test_three_partial_content_failures_finish_with_health_signals(self):
        def failing_content(url):
            raise OSError("persistent content timeout")

        def health_fetch(url):
            return {"final_url": url, "status": 200, "body": "<html>ok</html>", "seconds": 0.1, "headers": {}}

        for expected_stage in ("collected", "collected", "drafted"):
            code, _, lead = self._run_once(failing_content, health_fetch)
            self.assertEqual(code, 1)
            self.assertEqual(lead["stage"], expected_stage)

        self.assertIn("site: could not load", lead["signals"])
        self.assertIn("mail: google workspace", lead["signals"])


class ScheduledHarvestPowerShellArgs(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="leads m2 ps "))
        self.root_dir = self.tmp / "Some Folder" / "data"
        self.root_dir.mkdir(parents=True)
        self.fixture = self.tmp / "fixture leads.json"
        self.fixture.write_text(
            json.dumps([{
                "company": "Kedai Spaced",
                "source": "fixture",
                "source_url": "https://directory.example/kedai-spaced",
                "website": "https://spaced.example",
                "email": "hello@spaced.example",
                "email_source_url": "https://spaced.example",
            }]),
            encoding="utf-8",
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @unittest.skipUnless(sys.platform == "win32", "Windows PowerShell 5.1 test")
    def test_trailing_backslash_spaced_root_and_quoted_signoff_roundtrip(self):
        root_with_trailing_bs = str(self.root_dir) + "\\"
        sign_off = 'Jane "The Boss" Tan'
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy", "Bypass",
                "-File", str(SCHEDULED_HARVEST_PS1),
                "-Root", root_with_trailing_bs,
                "-Fixture", str(self.fixture),
                "-SignOff", sign_off,
                "-MinBattery", "0",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        leads_json = self.root_dir / "leads.json"
        self.assertTrue(leads_json.is_file(), f"Missing {leads_json}; stdout:\n{proc.stdout}")
        leads = json.loads(leads_json.read_text(encoding="utf-8"))["leads"]
        self.assertIn("dom:spaced.example", leads)
        draft_body = leads["dom:spaced.example"]["draft"]["body"]
        self.assertIn(sign_off, draft_body)


if __name__ == "__main__":
    unittest.main()
