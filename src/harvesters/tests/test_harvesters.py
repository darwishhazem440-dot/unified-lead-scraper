"""Offline unit tests for Phase 4 Step 4 harvester hardening."""

import csv
import importlib.util
import json
import os
import sys
import tempfile
import unittest

import openpyxl

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
TOOLS_DIR = os.path.join(REPO_ROOT, "src", "harvesters")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


def _load_module(name: str, rel_path: str):
    path = os.path.join(REPO_ROOT, rel_path)
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load {rel_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


harvester_common = _load_module("src.harvesters.harvester_common", "src/harvesters/harvester_common.py")
harvester = _load_module("src.harvesters.harvester", "src/harvesters/harvester.py")
overnight = _load_module("src.harvesters.overnight_harvester_500", "src/harvesters/overnight_harvester_500.py")


class _FakeSocket:
    """Minimal socket double returning scripted byte chunks then EOF."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.closed = False

    def settimeout(self, _timeout: float) -> None:
        return None

    def recv(self, num_bytes: int) -> bytes:
        if not self._chunks:
            return b""
        chunk = self._chunks.pop(0)
        if len(chunk) > num_bytes:
            self._chunks.insert(0, chunk[num_bytes:])
            return chunk[:num_bytes]
        return chunk

    def close(self) -> None:
        self.closed = True


class _FakeHarvesterCDP:
    """Offline CDP double supporting evaluate() and send() for both harvesters."""

    def __init__(self, evaluate_fn) -> None:
        self._evaluate_fn = evaluate_fn
        self.navigated_urls: list[str] = []
        self.closed = False

    def send(self, method: str, params=None) -> int:
        if method == "Page.navigate" and params:
            self.navigated_urls.append(params.get("url", ""))
        return len(self.navigated_urls) + 1

    def evaluate(self, expression: str):
        return self._evaluate_fn(expression, len(self.navigated_urls))

    def close(self) -> None:
        self.closed = True


class HarvesterCommonTests(unittest.TestCase):
    """Tests for shared email synthesis, sanitization, CDP, and CSV guards."""

    def test_synthesize_corporate_email_labels_and_edge_cases(self) -> None:
        email, status, conf = harvester_common.synthesize_corporate_email("Alice Tan Mei", "Acme.com")
        self.assertEqual(email, "alice.mei@acme.com")
        self.assertEqual(status, harvester_common.STATUS_PATTERN_GUESS)
        self.assertEqual(conf, harvester_common.UNVERIFIED_CONFIDENCE)

        single_email, single_status, single_conf = harvester_common.synthesize_corporate_email("Cher", "acme.com")
        self.assertEqual(single_email, "cher@acme.com")
        self.assertEqual(single_status, harvester_common.STATUS_PATTERN_GUESS)
        self.assertEqual(single_conf, harvester_common.UNVERIFIED_CONFIDENCE)

        fb_email, fb_status, fb_conf = harvester_common.synthesize_corporate_email("123 -- !!", "acme.com")
        self.assertEqual(fb_email, "contact@acme.com")
        self.assertEqual(fb_status, harvester_common.STATUS_GENERIC_FALLBACK)
        self.assertEqual(fb_conf, harvester_common.UNVERIFIED_CONFIDENCE)
        self.assertFalse(fb_email.startswith(".@"))

    def test_normalize_lead_verification_downgrades_unproven_verified_rows(self) -> None:
        legacy_row = {
            "name": "Bob Lee",
            "company": "Intel",
            "primary_email": "bob.lee@intel.com",
            "email_status": "VERIFIED",
            "confidence_score": "95%",
        }
        normalized = harvester_common.normalize_lead_verification(legacy_row)
        self.assertEqual(normalized["email_status"], harvester_common.STATUS_PATTERN_GUESS)
        self.assertEqual(normalized["confidence_score"], harvester_common.UNVERIFIED_CONFIDENCE)

        smtp_row = {
            "name": "Carol Ng",
            "company": "Intel",
            "primary_email": "carol.ng@intel.com",
            "email_status": "SMTP_VERIFIED",
            "confidence_score": "99%",
            "verification_method": "SMTP_VERIFIED",
        }
        preserved = harvester_common.normalize_lead_verification(smtp_row)
        self.assertEqual(preserved["email_status"], "SMTP_VERIFIED")
        self.assertEqual(preserved["confidence_score"], "99%")

    def test_sanitize_spreadsheet_cell_blocks_formula_injection(self) -> None:
        for payload in ("=SUM(1,2)", "+1+1", "-2+3", "@cmd", "\t=1", "\r=1", "  =CMD()", "\uff1d1+1"):
            escaped = harvester_common.sanitize_spreadsheet_cell(payload)
            self.assertTrue(escaped.startswith("'"), f"Payload was not escaped: {payload!r}")
        self.assertEqual(harvester_common.sanitize_spreadsheet_cell("alice.mei@acme.com"), "alice.mei@acme.com")

    def test_classify_mail_provider_reports_unresolved_when_mx_empty(self) -> None:
        self.assertEqual(harvester_common.classify_mail_provider([]), "Unresolved / MX Lookup Failed")
        self.assertEqual(overnight.classify_mail_provider([]), "Unresolved / MX Lookup Failed")
        self.assertIn("Microsoft 365", overnight.classify_mail_provider(["10 acme.mail.protection.outlook.com."]))

    def test_cdp_client_rejects_remote_host_and_handles_eof_close(self) -> None:
        with self.assertRaises(ValueError):
            harvester_common.CDPClient("ws://evil.example:9222/devtools/page/1")

        eof_client = object.__new__(harvester_common.CDPClient)
        eof_client.s = _FakeSocket([b"\x81"])
        with self.assertRaises(ConnectionError):
            eof_client.recv()

        close_client = object.__new__(harvester_common.CDPClient)
        close_client.s = _FakeSocket([b"\x88\x00"])
        with self.assertRaises(ConnectionError):
            close_client.recv()

    def test_read_csv_rows_fail_closed_rejects_corrupt_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_csv = os.path.join(tmp, "bad.csv")
            with open(bad_csv, "w", encoding="utf-8") as handle:
                handle.write("col_a,col_b\n1,2,3\n")
            with self.assertRaises(RuntimeError):
                harvester_common.read_csv_rows_fail_closed(bad_csv, required_columns=("name", "company"))


class HarvesterPipelineTests(unittest.TestCase):
    """Fail-closed and honest-labeling tests for harvester.py."""

    def test_missing_tab_fails_closed_without_clobbering_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "leads.csv")
            xlsx_path = os.path.join(tmp, "leads.xlsx")
            tel_path = os.path.join(tmp, "telemetry.json")
            with open(csv_path, "w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=harvester.HEADERS)
                writer.writeheader()
                writer.writerow(
                    {
                        "category": "Tech",
                        "name": "Existing User",
                        "title": "Engineer",
                        "company": "Acme",
                        "linkedin_url": "",
                        "location": "Malaysia",
                        "employees": "500+",
                        "industry": "Software",
                        "primary_email": "existing.user@acme.com",
                        "email_status": "VERIFIED",
                        "confidence_score": "95%",
                        "mail_provider": "Microsoft 365",
                        "primary_mx": "acme.com",
                        "outreach_channel": "Corporate Email",
                    }
                )
            with open(csv_path, "r", encoding="utf-8") as handle:
                before = handle.read()

            rc, telemetry = harvester.harvest_until_1000(
                master_csv=csv_path,
                master_xlsx=xlsx_path,
                telemetry_path=tel_path,
                target_count=5,
                tab_getter=lambda error_sink=None: None,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(telemetry["status"], "FAILED")
            self.assertEqual(telemetry["cdp_errors"], 1)
            with open(csv_path, "r", encoding="utf-8") as handle:
                self.assertEqual(handle.read(), before)
            self.assertFalse(os.path.exists(xlsx_path))
            with open(tel_path, "r", encoding="utf-8") as handle:
                loaded_tel = json.loads(handle.read())
            self.assertEqual(loaded_tel["status"], "FAILED")

    def test_corrupt_csv_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "leads.csv")
            tel_path = os.path.join(tmp, "telemetry.json")
            with open(csv_path, "w", encoding="utf-8") as handle:
                handle.write("broken_header_only\n")

            rc, telemetry = harvester.harvest_until_1000(
                master_csv=csv_path,
                master_xlsx=os.path.join(tmp, "leads.xlsx"),
                telemetry_path=tel_path,
                target_count=2,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(telemetry["status"], "FAILED")
            with open(csv_path, "r", encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "broken_header_only\n")

    def test_happy_path_relabels_emails_and_sanitizes_formulas(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "leads.csv")
            xlsx_path = os.path.join(tmp, "leads.xlsx")
            tel_path = os.path.join(tmp, "telemetry.json")

            fake_rows = [
                {"name": "Jane Doe", "company": "Acme Corp", "title": "=CMD()", "linkedin_url": "https://linkedin.com/in/jane"},
                {"name": "42 99", "company": "Acme Corp", "title": "Engineer", "linkedin_url": ""},
            ]
            clients: list[_FakeHarvesterCDP] = []

            def _factory(_ws_url: str) -> _FakeHarvesterCDP:
                client = _FakeHarvesterCDP(lambda _expr, _step: fake_rows)
                clients.append(client)
                return client

            rc, telemetry = harvester.harvest_until_1000(
                master_csv=csv_path,
                master_xlsx=xlsx_path,
                telemetry_path=tel_path,
                target_count=10,
                targets=[{"company": "Acme Corp", "domain": "acme.com", "provider": "Microsoft 365", "category": "AI & Machine Learning Software", "industry": "Software"}],
                tab_getter=lambda error_sink=None: {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1", "title": "Apollo"},
                client_factory=_factory,
                sleep_fn=lambda _s: None,
                step_delay_s=0.0,
            )

            self.assertEqual(rc, 0)
            self.assertEqual(telemetry["status"], "OK")
            self.assertTrue(clients[0].closed)
            self.assertEqual(telemetry["pattern_guess_count"], 1)
            self.assertEqual(telemetry["generic_fallback_count"], 1)

            with open(csv_path, "r", encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["email_status"], "PATTERN_GUESS")
            self.assertEqual(rows[0]["confidence_score"], "UNVERIFIED")
            self.assertEqual(rows[0]["title"], "'=CMD()")
            self.assertEqual(rows[1]["primary_email"], "contact@acme.com")
            self.assertEqual(rows[1]["email_status"], "GENERIC_FALLBACK")

            wb = openpyxl.load_workbook(xlsx_path)
            try:
                ws_dash = wb["Executive Dashboard"]
                self.assertNotIn("100% Verified", str(ws_dash["B3"].value))
                self.assertEqual(ws_dash["B10"].value, "PATTERN_GUESS")
                ws_all = wb["All Leads"]
                self.assertEqual(ws_all["C2"].value, "'=CMD()")
                self.assertEqual(ws_all["J2"].value, "PATTERN_GUESS")
                self.assertEqual(ws_all["K2"].value, "UNVERIFIED")
            finally:
                wb.close()

    def test_partial_and_total_target_failures_return_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "leads.csv")
            xlsx_path = os.path.join(tmp, "leads.xlsx")
            tel_path = os.path.join(tmp, "telemetry.json")

            def _mixed_eval(_expr: str, step: int):
                if step == 1:
                    raise RuntimeError("CDP evaluate exploded")
                return [{"name": "John Smith", "company": "Beta", "title": "Engineer", "linkedin_url": ""}]

            rc_partial, tel_partial = harvester.harvest_until_1000(
                master_csv=csv_path,
                master_xlsx=xlsx_path,
                telemetry_path=tel_path,
                target_count=5,
                targets=[
                    {"company": "Alpha", "domain": "alpha.com", "provider": "Google", "category": "AI & Machine Learning Software", "industry": "AI"},
                    {"company": "Beta", "domain": "beta.com", "provider": "Microsoft", "category": "AI & Machine Learning Software", "industry": "AI"},
                ],
                tab_getter=lambda error_sink=None: {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1", "title": "Apollo"},
                client_factory=lambda _url: _FakeHarvesterCDP(_mixed_eval),
                sleep_fn=lambda _s: None,
                step_delay_s=0.0,
                retry_delay_s=0.0,
            )
            self.assertEqual(rc_partial, 1)
            self.assertEqual(tel_partial["status"], "FAILED_PARTIAL")
            self.assertEqual(tel_partial["targets_failed"], 1)

            rc_all_fail, tel_all_fail = harvester.harvest_until_1000(
                master_csv=os.path.join(tmp, "empty.csv"),
                master_xlsx=os.path.join(tmp, "empty.xlsx"),
                telemetry_path=os.path.join(tmp, "tel_fail.json"),
                target_count=5,
                targets=[{"company": "Alpha", "domain": "alpha.com", "provider": "Google", "category": "AI", "industry": "AI"}],
                tab_getter=lambda error_sink=None: {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1", "title": "Apollo"},
                client_factory=lambda _url: _FakeHarvesterCDP(lambda _expr, _step: None),
                sleep_fn=lambda _s: None,
                step_delay_s=0.0,
                retry_delay_s=0.0,
            )
            self.assertEqual(rc_all_fail, 1)
            self.assertEqual(tel_all_fail["status"], "FAILED")


class OvernightHarvesterTests(unittest.TestCase):
    """Fail-closed and honest-labeling tests for overnight_harvester_500.py."""

    def test_import_does_not_override_module_print(self) -> None:
        self.assertIs(getattr(overnight, "print", print), print)

    def test_timeout_and_missing_tab_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc_missing, tel_missing = overnight.run_overnight_harvest(
                target_count=10,
                output_csv=os.path.join(tmp, "o.csv"),
                output_xlsx=os.path.join(tmp, "o.xlsx"),
                telemetry_path=os.path.join(tmp, "t.json"),
                tab_getter=lambda error_sink=None: None,
            )
            self.assertEqual(rc_missing, 1)
            self.assertEqual(tel_missing["status"], "FAILED")

            rc_timeout, tel_timeout = overnight.run_overnight_harvest(
                target_count=10,
                output_csv=os.path.join(tmp, "o2.csv"),
                output_xlsx=os.path.join(tmp, "o2.xlsx"),
                telemetry_path=os.path.join(tmp, "t2.json"),
                targets=[{"category": "AI & Engineering Internships", "name": "Acme", "domain": "acme.com", "titles": ["Engineer"], "industry": "Software"}],
                tab_getter=lambda error_sink=None: {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/2", "title": "Apollo"},
                client_factory=lambda _url: _FakeHarvesterCDP(lambda _expr, _step: []),
                mx_lookup=lambda _dom, error_sink=None: [],
                table_waiter=lambda _client, max_wait=20.0: False,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(rc_timeout, 1)
            self.assertEqual(tel_timeout["status"], "FAILED")
            self.assertEqual(tel_timeout["table_timeouts"], 1)
            self.assertEqual(tel_timeout["mx_lookup_failures"], 1)

    def test_happy_path_p1_p2_and_empty_mx_honesty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "overnight.csv")
            xlsx_path = os.path.join(tmp, "overnight.xlsx")
            tel_path = os.path.join(tmp, "overnight_tel.json")

            call_state = {"extracts": 0}

            def _eval_fn(expr: str, _step: int):
                if "window.location.reload" in expr:
                    return None
                if "clicked: true" in expr:
                    return {"clicked": True}
                call_state["extracts"] += 1
                if call_state["extracts"] == 1:
                    return [{"name": "Lim Wei", "company": "Acme", "title": "+HACK()", "linkedin_url": ""}]
                return [{"name": "Nur Aisyah", "company": "Acme", "title": "AI Intern", "linkedin_url": "https://linkedin.com/in/nur"}]

            clients: list[_FakeHarvesterCDP] = []

            def _factory(_url: str) -> _FakeHarvesterCDP:
                c = _FakeHarvesterCDP(_eval_fn)
                clients.append(c)
                return c

            rc, telemetry = overnight.run_overnight_harvest(
                target_count=10,
                output_csv=csv_path,
                output_xlsx=xlsx_path,
                telemetry_path=tel_path,
                targets=[{"category": "AI & Engineering Internships", "name": "Acme", "domain": "acme.com", "titles": ["Engineer"], "industry": "Software"}],
                tab_getter=lambda error_sink=None: {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/2", "title": "Apollo"},
                client_factory=_factory,
                mx_lookup=lambda _dom, error_sink=None: [],
                table_waiter=lambda _client, max_wait=20.0: True,
                sleep_fn=lambda _s: None,
                page2_delay_s=0.0,
            )

            self.assertEqual(rc, 0)
            self.assertEqual(telemetry["status"], "OK")
            self.assertEqual(telemetry["mx_lookup_failures"], 1)
            self.assertEqual(telemetry["leads_extracted"], 2)
            self.assertTrue(clients[0].closed)

            with open(csv_path, "r", encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertEqual(row["email_status"], "PATTERN_GUESS")
                self.assertEqual(row["confidence_score"], "UNVERIFIED")
                self.assertEqual(row["mail_provider"], "Unresolved / MX Lookup Failed")
                self.assertEqual(row["primary_mx"], "Unresolved")
            self.assertEqual(rows[0]["title"], "'+HACK()")

            wb = openpyxl.load_workbook(xlsx_path)
            try:
                ws_all = wb["All 500 Leads"]
                self.assertNotIn("Verified via", str(ws_all["A2"].value))
                self.assertEqual(ws_all["I5"].value, "PATTERN_GUESS")
                self.assertEqual(ws_all["J5"].value, "UNVERIFIED")
            finally:
                wb.close()


if __name__ == "__main__":
    unittest.main()
