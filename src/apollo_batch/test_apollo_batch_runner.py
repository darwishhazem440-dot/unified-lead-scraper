"""Red-first verification suite for automations/apollo-n8n pipeline.

Tests 6 sequential 30-lead dry runs (180 unique leads, 0 duplicates), CSV column-order
normalization, formula-injection defenses, live-cdp fail-closed behavior, mocked CDP/DoH
collection without invented emails, XSS-safe live_status.html generation, file-lock
contention handling, and the 30-minute n8n workflow + Code node JS execution.
"""

from __future__ import annotations

import contextlib
import csv
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import openpyxl

APOLLO_N8N_DIR = Path(__file__).resolve().parent
RUNNER_PATH = APOLLO_N8N_DIR / "apollo_batch_runner.py"
WORKFLOW_PATH = APOLLO_N8N_DIR / "apollo-30min-sheet-workflow.json"
DEPLOY_PATH = APOLLO_N8N_DIR.parent / "n8n" / "deploy_n8n.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def run_n8n_js_node(js_code: str, input_json: dict) -> list[dict]:
    """Execute an n8n Code node snippet in Node.js with an $input shim."""
    harness = (
        "const inputPayload = JSON.parse(process.argv[1]);\n"
        "const $input = {\n"
        "  first: () => ({ json: inputPayload }),\n"
        "  all: () => [{ json: inputPayload }],\n"
        "};\n"
        f"const fn = () => {{\n{js_code}\n}};\n"
        "const out = fn();\n"
        "process.stdout.write(JSON.stringify(out));\n"
    )
    proc = subprocess.run(
        ["node", "-e", harness, json.dumps(input_json)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=True,
    )
    return json.loads(proc.stdout)


def write_fixture_csvs(source_dir: Path, count_a: int = 120, count_b: int = 100) -> None:
    """Create fixture Apollo CSVs mirroring the different column orders in data/."""
    source_dir.mkdir(parents=True, exist_ok=True)
    cols_a = [
        "category", "name", "title", "company", "linkedin_url", "location",
        "employees", "industry", "primary_email", "email_status",
        "confidence_score", "mail_provider", "primary_mx", "outreach_channel",
    ]
    cols_b = [
        "category", "name", "title", "company", "location", "employees",
        "industry", "primary_email", "email_status", "confidence_score",
        "mail_provider", "primary_mx", "linkedin_url", "outreach_channel",
    ]

    with (source_dir / "leads.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=cols_a)
        writer.writeheader()
        for i in range(1, count_a + 1):
            writer.writerow({
                "category": "IT / Cybersecurity",
                "name": f"Lead Alpha {i:03d}",
                "title": "Head of IT",
                "company": f"Alpha Tech {i:03d} Sdn Bhd",
                "linkedin_url": f"https://linkedin.com/in/alpha-{i:03d}",
                "location": "Kuala Lumpur, Malaysia",
                "employees": str(100 + i),
                "industry": "information technology & services",
                "primary_email": f"alpha.{i:03d}@alphatech{i:03d}.com.my",
                "email_status": "VERIFIED",
                "confidence_score": "88",
                "mail_provider": "Microsoft 365 Exchange Online",
                "primary_mx": f"alphatech{i:03d}.mail.protection.outlook.com",
                "outreach_channel": "Email -> LinkedIn",
            })

    with (source_dir / "overnight_500_leads.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=cols_b)
        writer.writeheader()
        # First 5 rows intentionally duplicate leads.csv to test cross-file deduplication.
        for i in range(1, 6):
            writer.writerow({
                "category": "IT / Cybersecurity",
                "name": f"Lead Alpha {i:03d}",
                "title": "Head of IT",
                "company": f"Alpha Tech {i:03d} Sdn Bhd",
                "location": "Kuala Lumpur, Malaysia",
                "employees": str(100 + i),
                "industry": "information technology & services",
                "primary_email": f"alpha.{i:03d}@alphatech{i:03d}.com.my",
                "email_status": "VERIFIED",
                "confidence_score": "88",
                "mail_provider": "Microsoft 365 Exchange Online",
                "primary_mx": f"alphatech{i:03d}.mail.protection.outlook.com",
                "linkedin_url": f"https://linkedin.com/in/alpha-{i:03d}",
                "outreach_channel": "Email -> LinkedIn",
            })
        for j in range(1, count_b + 1):
            writer.writerow({
                "category": "Enterprise Ops",
                "name": f"Lead Beta {j:03d}",
                "title": "IT Director",
                "company": f"Beta Manufacturing {j:03d} Bhd",
                "location": "Penang, Malaysia",
                "employees": str(500 + j),
                "industry": "semiconductors",
                "primary_email": f"beta.{j:03d}@betamfg{j:03d}.com.my",
                "email_status": "VERIFIED",
                "confidence_score": "92",
                "mail_provider": "Google Workspace Enterprise",
                "primary_mx": "aspmx.l.google.com",
                "linkedin_url": f"https://linkedin.com/in/beta-{j:03d}",
                "outreach_channel": "Email -> LinkedIn",
            })


class ApolloBatchRunnerTests(unittest.TestCase):
    def test_six_sequential_dry_runs_yield_180_unique_leads(self):
        runner = load_module("apollo_batch_runner", RUNNER_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "source"
            state_dir = root / "state"
            write_fixture_csvs(source_dir, count_a=110, count_b=110)

            for expected_run_id in range(1, 7):
                receipt = runner.run_batch(
                    mode="dry-run",
                    batch_size=30,
                    state_dir=state_dir,
                    source_dir=source_dir,
                )
                self.assertEqual(receipt["status"], "OK")
                self.assertEqual(receipt["run_id"], expected_run_id)
                self.assertEqual(receipt["appended_count"], 30)
                self.assertEqual(receipt["total_unique_leads"], expected_run_id * 30)

            status = json.loads((state_dir / "live_status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "OK")
            self.assertEqual(status["total_runs"], 6)
            self.assertEqual(status["successful_runs"], 6)
            self.assertEqual(status["failed_runs"], 0)
            self.assertEqual(status["total_unique_leads"], 180)
            self.assertEqual(len(status["recent_runs"]), 6)

            with (state_dir / "apollo_leads_sheet.csv").open("r", encoding="utf-8", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 180)
            keys = {r["lead_key"] for r in rows}
            self.assertEqual(len(keys), 180)
            beta_rows = [r for r in rows if r["name"].startswith("Lead Beta")]
            self.assertGreater(len(beta_rows), 50)
            self.assertTrue(all(r["linkedin_url"].startswith("https://linkedin.com/in/beta-") for r in beta_rows))

            wb = openpyxl.load_workbook(state_dir / "apollo_leads_sheet.xlsx", data_only=True)
            self.assertIn("Live Leads", wb.sheetnames)
            self.assertIn("Run History & KPIs", wb.sheetnames)
            ws_leads = wb["Live Leads"]
            self.assertEqual(ws_leads.max_row, 181)
            ws_hist = wb["Run History & KPIs"]
            self.assertGreaterEqual(ws_hist.max_row, 14)

    def test_formula_injection_and_unicode_evasion_sanitized(self):
        runner = load_module("apollo_batch_runner", RUNNER_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "source"
            state_dir = root / "state"
            source_dir.mkdir(parents=True)
            cols = [
                "category", "name", "title", "company", "linkedin_url", "location",
                "employees", "industry", "primary_email", "email_status",
                "confidence_score", "mail_provider", "primary_mx", "outreach_channel",
            ]
            payloads = [
                "=CMD('calc')",
                "  +1+1",
                "-2+3",
                "@SUM(A1:A2)",
                "\t=1",
                "\n=2",
                "\u200b=HYPERLINK(\"http://evil\")",
                "\ufeff+cmd",
                "\u00ad=1",
                "\u2066+1",
                "\u00a0=1",
                "\uff1d1+1",
                "\u22121+1",
            ]
            with (source_dir / "leads.csv").open("w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=cols)
                writer.writeheader()
                for idx, evil in enumerate(payloads, start=1):
                    writer.writerow({
                        "category": "Test",
                        "name": evil,
                        "title": "Security Lead",
                        "company": f"EvilCo {idx}",
                        "linkedin_url": "",
                        "location": "Malaysia",
                        "employees": "50",
                        "industry": "tech",
                        "primary_email": "",
                        "email_status": "UNVERIFIED",
                        "confidence_score": "=1+1" if idx == 1 else "85",
                        "mail_provider": "None",
                        "primary_mx": "None",
                        "outreach_channel": "LinkedIn",
                    })

            receipt = runner.run_batch(mode="dry-run", batch_size=30, state_dir=state_dir, source_dir=source_dir)
            self.assertEqual(receipt["status"], "OK")
            self.assertEqual(receipt["appended_count"], len(payloads))
            self.assertEqual(runner.sanitize_confidence(float("nan")), "nan")

            with (state_dir / "apollo_leads_sheet.csv").open("r", encoding="utf-8", newline="") as f:
                csv_rows = list(csv.DictReader(f))
            for idx, row in enumerate(csv_rows, start=1):
                self.assertTrue(row["name"].startswith("'"), f"CSV cell not formula-escaped: {row['name']!r}")
                if idx == 1:
                    self.assertEqual(row["confidence_score"], "'=1+1")

            wb = openpyxl.load_workbook(state_dir / "apollo_leads_sheet.xlsx", data_only=False)
            ws = wb["Live Leads"]
            headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
            name_col = headers.index("name") + 1
            conf_col = headers.index("confidence_score") + 1
            for r in range(2, ws.max_row + 1):
                cell_val = str(ws.cell(r, name_col).value)
                self.assertTrue(cell_val.startswith("'"), f"XLSX cell not formula-escaped: {cell_val!r}")
                expected_conf = "'=1+1" if r == 2 else 85
                self.assertEqual(ws.cell(r, conf_col).value, expected_conf)

    def test_live_cdp_fails_closed_when_apollo_tab_missing(self):
        runner = load_module("apollo_batch_runner", RUNNER_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "source"
            state_dir = root / "state"
            write_fixture_csvs(source_dir, count_a=40, count_b=0)

            first = runner.run_batch(mode="dry-run", batch_size=30, state_dir=state_dir, source_dir=source_dir)
            self.assertEqual(first["appended_count"], 30)

            blocked = runner.run_batch(
                mode="live-cdp",
                batch_size=30,
                state_dir=state_dir,
                source_dir=source_dir,
                fetch_tabs=lambda _url: [],
            )
            self.assertEqual(blocked["status"], "BLOCKED_NO_CDP_TAB")
            self.assertEqual(blocked["appended_count"], 0)
            self.assertEqual(blocked["total_unique_leads"], 30)

            status = json.loads((state_dir / "live_status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "BLOCKED_NO_CDP_TAB")
            self.assertEqual(status["total_runs"], 2)
            self.assertEqual(status["successful_runs"], 1)
            self.assertEqual(status["failed_runs"], 1)
            self.assertEqual(status["total_unique_leads"], 30)

            cli_stdout = io.StringIO()
            with contextlib.redirect_stdout(cli_stdout):
                exit_code = runner.main([
                    "--mode", "live-cdp",
                    "--batch-size", "30",
                    "--state-dir", str(state_dir),
                    "--source-dir", str(source_dir),
                    "--cdp-port", "59999",
                ])
            self.assertEqual(exit_code, 2)
            cli_receipt = json.loads(cli_stdout.getvalue().strip())
            self.assertEqual(cli_receipt["status"], "BLOCKED_NO_CDP_TAB")
            self.assertEqual(cli_receipt["error_code"], "NO_APOLLO_CDP_TAB")

    def test_live_cdp_mocked_extract_never_invents_emails(self):
        runner = load_module("apollo_batch_runner", RUNNER_PATH)

        class FakeCDP:
            def evaluate(self, _expr):
                return [
                    {
                        "name": "Alice Tan",
                        "title": "VP Engineering",
                        "company": "Intel Malaysia",
                        "linkedin_url": "https://linkedin.com/in/alice-tan",
                        "location": "Penang, Malaysia",
                        "employees": "5000",
                        "industry": "Semiconductors",
                    },
                    {
                        "name": "Alice Tan",
                        "title": "VP Engineering",
                        "company": "Intel Malaysia",
                        "linkedin_url": "https://linkedin.com/in/alice-tan",
                        "location": "Penang, Malaysia",
                        "employees": "5000",
                        "industry": "Semiconductors",
                    },
                    {
                        "name": "Bob Lim",
                        "title": "Head of Security",
                        "company": "Grab Holdings",
                        "linkedin_url": "https://linkedin.com/in/bob-lim",
                        "location": "Kuala Lumpur, Malaysia",
                        "employees": "8000",
                        "industry": "Internet",
                    },
                ]

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            receipt = runner.run_batch(
                mode="live-cdp",
                batch_size=30,
                state_dir=state_dir,
                source_dir=Path(tmp) / "empty_src",
                fetch_tabs=lambda _u: [
                    {
                        "type": "page",
                        "url": "https://app.apollo.io/#/people",
                        "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/fake",
                    }
                ],
                client_factory=lambda _ws: FakeCDP(),
                fetch_doh=lambda url: {"Answer": [{"type": 15, "data": "10 aspmx.l.google.com."}]},
            )
            self.assertEqual(receipt["status"], "OK")
            self.assertEqual(receipt["appended_count"], 2)
            self.assertEqual(receipt["duplicates_skipped"], 1)

            with (state_dir / "apollo_leads_sheet.csv").open("r", encoding="utf-8", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 2)
            for r in rows:
                self.assertEqual(r["primary_email"], "")
                self.assertEqual(r["email_status"], "UNVERIFIED_DOM_ONLY")
                self.assertEqual(r["mail_provider"], "Google Workspace Enterprise")

    def test_live_status_html_xss_safe_and_auto_refresh(self):
        runner = load_module("apollo_batch_runner", RUNNER_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "source"
            state_dir = root / "state"
            source_dir.mkdir(parents=True)
            cols = [
                "category", "name", "title", "company", "linkedin_url", "location",
                "employees", "industry", "primary_email", "email_status",
                "confidence_score", "mail_provider", "primary_mx", "outreach_channel",
            ]
            with (source_dir / "leads.csv").open("w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=cols)
                writer.writeheader()
                writer.writerow({
                    "category": "XSS",
                    "name": "Evil </script><img src=x onerror=alert(1)> Lead",
                    "title": "Director",
                    "company": "Test & <Corp>",
                    "linkedin_url": "",
                    "location": "Malaysia",
                    "employees": "10",
                    "industry": "Tech",
                    "primary_email": "",
                    "email_status": "UNVERIFIED",
                    "confidence_score": "70",
                    "mail_provider": "None",
                    "primary_mx": "None",
                    "outreach_channel": "LinkedIn",
                })

            runner.run_batch(mode="dry-run", batch_size=30, state_dir=state_dir, source_dir=source_dir)
            html = (state_dir / "live_status.html").read_text(encoding="utf-8")
            self.assertIn('<meta http-equiv="refresh" content="30">', html)
            self.assertNotIn("</script><img", html)
            self.assertNotIn("onerror=alert(1)>", html)
            self.assertIn("\\u003c/script\\u003e\\u003cimg", html)
            self.assertNotIn(".innerHTML", html)
            self.assertIn(".textContent", html)

    def test_lockfile_prevents_concurrent_runs(self):
        runner = load_module("apollo_batch_runner", RUNNER_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "source"
            state_dir = root / "state"
            write_fixture_csvs(source_dir, count_a=35, count_b=0)

            held = threading.Event()
            release = threading.Event()

            def hold_lock():
                with runner.acquire_run_lock(state_dir, timeout_s=1.0):
                    held.set()
                    release.wait(timeout=3.0)

            worker = threading.Thread(target=hold_lock, daemon=True)
            worker.start()
            self.assertTrue(held.wait(timeout=2.0))
            try:
                contended = runner.run_batch(
                    mode="dry-run",
                    batch_size=30,
                    state_dir=state_dir,
                    source_dir=source_dir,
                    lock_timeout_s=0.15,
                )
                self.assertEqual(contended["status"], "BLOCKED_LOCK_CONTENTION")
                self.assertEqual(contended["appended_count"], 0)
            finally:
                release.set()
                worker.join(timeout=2.0)

    def test_cdp_tab_url_validation_and_empty_dom_fail_closed(self):
        runner = load_module("apollo_batch_runner", RUNNER_PATH)

        # Reject non-page tabs and lookalike/query-string URLs containing 'apollo.io'.
        fake_tabs = [
            {"type": "background_page", "url": "https://app.apollo.io/bg", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/1"},
            {"type": "page", "url": "https://www.google.com/search?q=apollo.io", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/2"},
            {"type": "page", "url": "https://evilapollo.io/login", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/3"},
        ]
        self.assertIsNone(runner.get_apollo_tab(port=9222, fetch_json=lambda _u: fake_tabs))

        with self.assertRaises(runner.CDPBlockedError):
            runner.CDPClient("ws://evil.example.com:9222/devtools/page/1")

        # Empty DOM extraction must fail closed as BLOCKED_EMPTY_DOM, never OK.
        class EmptyDomCDP:
            def evaluate(self, _expr):
                return []

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            receipt = runner.run_batch(
                mode="live-cdp",
                batch_size=30,
                state_dir=state_dir,
                source_dir=Path(tmp) / "empty",
                fetch_tabs=lambda _u: [
                    {"type": "page", "url": "https://app.apollo.io/#/people", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/ok"}
                ],
                client_factory=lambda _ws: EmptyDomCDP(),
            )
            self.assertEqual(receipt["status"], "BLOCKED_EMPTY_DOM")
            self.assertEqual(receipt["error_code"], "EMPTY_APOLLO_DOM")

    def test_cdp_websocket_frames_ping_fragmentation_and_eof(self):
        runner = load_module("apollo_batch_runner", RUNNER_PATH)

        def build_server_frame(opcode: int, payload: bytes, fin: bool = True) -> bytes:
            b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
            length = len(payload)
            if length <= 125:
                return bytes([b1, length]) + payload
            return bytes([b1, 126]) + length.to_bytes(2, "big") + payload

        client_sock, server_sock = socket.socketpair()
        try:
            cdp = runner.CDPClient("ws://127.0.0.1:9222/fake", sock=client_sock)
            full_json = json.dumps({"id": 1, "result": {"result": {"value": [{"name": "Test"}]}}}).encode("utf-8")
            mid = len(full_json) // 2
            ping_frame = build_server_frame(0x9, b"hi", fin=True)
            frag1 = build_server_frame(0x1, full_json[:mid], fin=False)
            frag2 = build_server_frame(0x0, full_json[mid:], fin=True)
            server_sock.sendall(ping_frame + frag1 + frag2)

            msg = cdp.recv(target_id=1, timeout=2.0)
            self.assertIsNotNone(msg)
            self.assertEqual(msg["result"]["result"]["value"][0]["name"], "Test")

            # Verify client replied with a Pong frame (opcode 0xA masked) and clean EOF raises CDPBlockedError.
            pong_hdr = server_sock.recv(2)
            self.assertEqual(pong_hdr[0] & 0x0F, 0xA)
            server_sock.close()
            with self.assertRaises(runner.CDPBlockedError):
                cdp.recv(target_id=2, timeout=0.5)
        finally:
            try:
                client_sock.close()
            except OSError:
                pass
            try:
                server_sock.close()
            except OSError:
                pass

    def test_xlsx_open_lock_writes_pending_without_split_brain_and_heals_next_run(self):
        runner = load_module("apollo_batch_runner", RUNNER_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "source"
            state_dir = root / "state"
            write_fixture_csvs(source_dir, count_a=70, count_b=0)

            real_replace = os.replace
            target_xlsx = state_dir / "apollo_leads_sheet.xlsx"

            def deny_xlsx_replace(src, dst):
                if Path(dst) == target_xlsx:
                    raise PermissionError("Simulated Excel exclusive lock")
                return real_replace(src, dst)

            with mock.patch("os.replace", side_effect=deny_xlsx_replace):
                r1 = runner.run_batch(mode="dry-run", batch_size=30, state_dir=state_dir, source_dir=source_dir)

            self.assertEqual(r1["status"], "OK")
            self.assertEqual(r1["appended_count"], 30)
            self.assertIn("pending.xlsx", r1["note"])
            self.assertTrue((state_dir / "apollo_leads_sheet.pending.xlsx").is_file())
            self.assertFalse(target_xlsx.exists())
            status1 = json.loads((state_dir / "live_status.json").read_text(encoding="utf-8"))
            self.assertEqual(status1["total_unique_leads"], 30)

            # Once Excel closes, the next run replaces apollo_leads_sheet.xlsx cleanly and clears pending.xlsx.
            r2 = runner.run_batch(mode="dry-run", batch_size=30, state_dir=state_dir, source_dir=source_dir)
            self.assertEqual(r2["total_unique_leads"], 60)
            self.assertTrue(target_xlsx.is_file())
            self.assertFalse((state_dir / "apollo_leads_sheet.pending.xlsx").exists())
            wb = openpyxl.load_workbook(target_xlsx, data_only=True)
            self.assertEqual(wb["Live Leads"].max_row, 61)

    def test_source_exhausted_and_n8n_zero_exit_flag(self):
        runner = load_module("apollo_batch_runner", RUNNER_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "source"
            state_dir = root / "state"
            write_fixture_csvs(source_dir, count_a=5, count_b=0)

            runner.run_batch(mode="dry-run", batch_size=30, state_dir=state_dir, source_dir=source_dir)
            stdout_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf):
                exit_cli = runner.main(["--mode", "dry-run", "--state-dir", str(state_dir), "--source-dir", str(source_dir)])
            self.assertEqual(exit_cli, 2)
            self.assertEqual(json.loads(stdout_buf.getvalue())["status"], "SOURCE_EXHAUSTED")

            stdout_n8n = io.StringIO()
            with contextlib.redirect_stdout(stdout_n8n):
                exit_n8n = runner.main([
                    "--mode", "live-cdp", "--cdp-port", "59999",
                    "--state-dir", str(state_dir), "--source-dir", str(source_dir),
                    "--n8n-zero-exit",
                ])
            self.assertEqual(exit_n8n, 0)
            self.assertEqual(json.loads(stdout_n8n.getvalue())["status"], "BLOCKED_NO_CDP_TAB")

    def test_zero_append_run_skips_sheet_writes_and_appends_incrementally(self):
        runner = load_module("apollo_batch_runner", RUNNER_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "source"
            state_dir = root / "state"
            write_fixture_csvs(source_dir, count_a=50, count_b=0)

            r1 = runner.run_batch(mode="dry-run", batch_size=30, state_dir=state_dir, source_dir=source_dir)
            self.assertEqual(r1["appended_count"], 30)

            r2 = runner.run_batch(mode="dry-run", batch_size=30, state_dir=state_dir, source_dir=source_dir)
            self.assertEqual(r2["appended_count"], 20)
            self.assertEqual(r2["total_unique_leads"], 50)

            csv_path = state_dir / "apollo_leads_sheet.csv"
            xlsx_path = state_dir / "apollo_leads_sheet.xlsx"
            with csv_path.open("r", encoding="utf-8", newline="") as fh:
                csv_rows = list(csv.DictReader(fh))
            self.assertEqual(len(csv_rows), 50)
            wb = openpyxl.load_workbook(xlsx_path, data_only=True)
            self.assertEqual(wb["Live Leads"].max_row, 51)
            self.assertEqual(wb["Run History & KPIs"]["B4"].value, 50)

            # On exhausted / zero-append run, write_leads_csv and write_leads_xlsx must not be invoked.
            with mock.patch.object(runner, "write_leads_csv", side_effect=AssertionError("should skip CSV")), \
                 mock.patch.object(runner, "write_leads_xlsx", side_effect=AssertionError("should skip XLSX")):
                r3 = runner.run_batch(mode="dry-run", batch_size=30, state_dir=state_dir, source_dir=source_dir)
            self.assertEqual(r3["status"], "SOURCE_EXHAUSTED")
            self.assertEqual(r3["appended_count"], 0)

    def test_runner_exception_honors_n8n_zero_exit(self):
        runner = load_module("apollo_batch_runner", RUNNER_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            source_dir = Path(tmp) / "source"
            with mock.patch.object(runner, "run_batch", side_effect=OSError("disk error")):
                buf_zero = io.StringIO()
                with contextlib.redirect_stdout(buf_zero):
                    rc_zero = runner.main([
                        "--state-dir", str(state_dir), "--source-dir", str(source_dir), "--n8n-zero-exit",
                    ])
                self.assertEqual(rc_zero, 0)
                self.assertEqual(json.loads(buf_zero.getvalue())["error_code"], "RUNNER_EXCEPTION")

                buf_cli = io.StringIO()
                with contextlib.redirect_stdout(buf_cli):
                    rc_cli = runner.main(["--state-dir", str(state_dir), "--source-dir", str(source_dir)])
                self.assertEqual(rc_cli, 2)
                self.assertEqual(json.loads(buf_cli.getvalue())["error_code"], "RUNNER_EXCEPTION")


class ApolloN8nWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow = json.loads(WORKFLOW_PATH.read_text(encoding="utf-8"))
        self.nodes_by_name = {n["name"]: n for n in self.workflow["nodes"]}

    def test_workflow_structure_and_deploy_compatibility(self):
        deployer = load_module("deploy_n8n", DEPLOY_PATH)
        payload = deployer.prepare_workflow_payload(self.workflow)
        self.assertEqual(payload["settings"]["executionOrder"], "v1")
        self.assertFalse(self.workflow.get("active", False))
        self.assertEqual(len(self.workflow["nodes"]), 8)

        ids = [n["id"] for n in self.workflow["nodes"]]
        names = [n["name"] for n in self.workflow["nodes"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(names), len(set(names)))

        sched = self.nodes_by_name["Schedule Every 30 Min"]
        self.assertEqual(sched["type"], "n8n-nodes-base.scheduleTrigger")
        self.assertEqual(sched["parameters"]["rule"]["interval"][0]["expression"], "*/30 * * * *")

        cmd = self.nodes_by_name["Run Apollo Batch Pull"]
        self.assertEqual(cmd["type"], "n8n-nodes-base.executeCommand")
        self.assertIn("apollo_batch_runner.py", cmd["parameters"]["command"])
        self.assertIn("%LEARNING_PYTHON_EXE%", cmd["parameters"]["command"])
        self.assertIn("%LEARNING_REPO_ROOT%", cmd["parameters"]["command"])
        self.assertNotIn("C:\\Users\\", cmd["parameters"]["command"])

        reachable = {"Schedule Every 30 Min"}
        queue = ["Schedule Every 30 Min"]
        connections = self.workflow["connections"]
        while queue:
            cur = queue.pop(0)
            for branches in connections.get(cur, {}).values():
                for branch in branches:
                    for link in branch:
                        target = link["node"]
                        self.assertIn(target, self.nodes_by_name)
                        if target not in reachable:
                            reachable.add(target)
                            queue.append(target)

        self.assertEqual(reachable, set(names))
        for gate_name in ("Batch Pull Succeeded?", "New Leads Appended?"):
            if_branches = connections[gate_name]["main"]
            self.assertEqual(len(if_branches), 2)
            self.assertTrue(if_branches[0])
            self.assertTrue(if_branches[1])

    def test_parse_runner_receipt_js_node_handles_ok_blocked_and_corrupt(self):
        js_code = self.nodes_by_name["Parse Runner Receipt"]["parameters"]["jsCode"]

        ok_receipt = {
            "status": "OK",
            "mode": "dry-run",
            "run_id": 1,
            "appended_count": 30,
            "duplicates_skipped": 0,
            "total_unique_leads": 30,
            "last_run_at_myt": "2026-11-10T15:00:00+08:00",
            "error_code": "",
        }
        out_ok = run_n8n_js_node(js_code, {"exitCode": 0, "stdout": json.dumps(ok_receipt), "stderr": ""})
        self.assertTrue(out_ok[0]["json"]["ok"])
        self.assertEqual(out_ok[0]["json"]["status"], "OK")
        self.assertEqual(out_ok[0]["json"]["appended_count"], 30)

        blocked_receipt = {
            "status": "BLOCKED_NO_CDP_TAB",
            "mode": "live-cdp",
            "run_id": 2,
            "appended_count": 0,
            "duplicates_skipped": 0,
            "total_unique_leads": 30,
            "last_run_at_myt": "2026-11-10T15:30:00+08:00",
            "error_code": "NO_APOLLO_CDP_TAB",
        }
        out_blocked = run_n8n_js_node(js_code, {"exitCode": 0, "stdout": json.dumps(blocked_receipt), "stderr": ""})
        self.assertFalse(out_blocked[0]["json"]["ok"])
        self.assertEqual(out_blocked[0]["json"]["status"], "BLOCKED_NO_CDP_TAB")
        self.assertEqual(out_blocked[0]["json"]["appended_count"], 0)

        out_exec_err = run_n8n_js_node(js_code, {"error": {"message": "Command failed: exit code 2"}})
        self.assertFalse(out_exec_err[0]["json"]["ok"])
        self.assertEqual(out_exec_err[0]["json"]["status"], "PARSE_ERROR")
        self.assertIn("Command failed: exit code 2", out_exec_err[0]["json"]["note"])

        out_corrupt = run_n8n_js_node(js_code, {"exitCode": 1, "stdout": "not-json-garbage", "stderr": "boom"})
        self.assertFalse(out_corrupt[0]["json"]["ok"])
        self.assertEqual(out_corrupt[0]["json"]["status"], "PARSE_ERROR")
        self.assertEqual(out_corrupt[0]["json"]["error_code"], "INVALID_RUNNER_OUTPUT")


if __name__ == "__main__":
    unittest.main()
