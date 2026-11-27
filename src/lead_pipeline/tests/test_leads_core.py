"""Task 11 (S16) contract tests, written by the coordinator before the build.

Builds: build/runner_core.py (shared runner core: lock, atomic JSON, ledger, run folder + receipt, budgets, diagnostics,
isolated sources) and build/hiredly_leads.py (hiring-pain signal of docs/leads-blueprint.md: Hiredly postings for
manual roles become lead records). Design input: Desktop/Business/work/s12/f11/out.md (edge cases 1, 2, 6, 8, 9, 12,
14, 28-30, 33, 34) and the blueprint's Lead record and Acceptance. No test touches the network: fetch is injected.
The real-data fixture is a trimmed copy of a live Hiredly listing (16 jobs, fetched 2026-11-04).
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import runner_core as rc  # noqa: E402
import hiredly_leads as hl  # noqa: E402

FIXTURE = (Path(__file__).resolve().parent / "fixtures" / "hiredly-admin-2026-11-04.html").read_text(encoding="utf-8")
MANUAL = {"Full Time Admin Executive (Immediate Vacancy)": "Next Level Media",
          "Admin, University Abroad Placement": "Uni Enrol Sdn Bhd",
          "Admin Assistant (KK)": "Forvis Mazars",
          "Admin": "THINK AI (M) SDN. BHD"}
NOW = 1_793_000_000.0  # fixed wall clock (2026-10-26); tests pass `now` explicitly


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="leads core "))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)


# ------------------------------------------------------------------ runner_core
class TestLock(Tmp):
    def test_active_lock_collision_raises_busy(self):
        path = self.tmp / ".lock"
        with rc.RunnerLock(path):
            with self.assertRaises(rc.LockBusy):
                with rc.RunnerLock(path):
                    pass
        self.assertFalse(path.exists(), "lock not released")

    def test_stale_lock_is_reclaimed(self):
        path = self.tmp / ".lock"
        path.write_text('{"pid": 1, "token": "old"}', encoding="utf-8")
        old = time.time() - 7200
        os.utime(path, (old, old))
        with rc.RunnerLock(path, stale_after=3600):
            self.assertNotIn("old", path.read_text(encoding="utf-8"))
        self.assertFalse(path.exists())

    def test_release_leaves_a_lock_that_is_not_ours(self):
        path = self.tmp / ".lock"
        with rc.RunnerLock(path):
            path.write_text('{"pid": 2, "token": "someone-else"}', encoding="utf-8")
        self.assertTrue(path.exists(), "released another run's lock")


class TestAtomicJson(Tmp):
    def test_round_trip_and_no_temp_left(self):
        path = self.tmp / "a.json"
        rc.atomic_write_json(path, {"x": [1, "é"]})
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"x": [1, "é"]})
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["a.json"])

    def test_crash_during_write_keeps_the_old_file(self):
        path = self.tmp / "a.json"
        rc.atomic_write_json(path, {"v": 1})
        with mock.patch("os.replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                rc.atomic_write_json(path, {"v": 2})
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"v": 1})
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["a.json"], "temp file left behind")


class TestLoadJson(Tmp):
    def test_missing_file_is_default_without_problem(self):
        self.assertEqual(rc.load_json(self.tmp / "none.json", {}), ({}, None))

    def test_zero_byte_corrupt_and_wrong_shape_are_quarantined(self):
        for name, data in (("zero.json", b""), ("bad.json", b'{"a": '), ("shape.json", b"[1, 2]")):
            with self.subTest(name=name):
                path = self.tmp / name
                path.write_bytes(data)
                value, problem = rc.load_json(path, {})
                self.assertEqual(value, {})
                self.assertIsInstance(problem, str)
                self.assertTrue(problem)
                self.assertFalse(path.exists(), "bad file left in place")
                self.assertTrue(list(self.tmp.glob(name + ".corrupt-*")), "bad file not kept for inspection")


class TestSeenLedger(Tmp):
    def item(self, url, company="Acme", title="Admin"):
        return {"source_url": url, "company": company, "title": title}

    def test_url_identity_is_canonical(self):
        led = rc.SeenLedger(self.tmp / "seen.json")
        first = led.new_items([self.item("https://Example.com/jobs/a/?ref=x#top")], now=NOW)
        self.assertEqual(len(first), 1)
        led.save()
        again = rc.SeenLedger(self.tmp / "seen.json").new_items([self.item("https://example.com/jobs/a")], now=NOW)
        self.assertEqual(again, [])

    def test_repost_within_window_is_not_new_after_window_it_is(self):
        led = rc.SeenLedger(self.tmp / "seen.json", window_days=30)
        led.new_items([self.item("https://x.test/1")], now=NOW)
        led.save()
        led = rc.SeenLedger(self.tmp / "seen.json", window_days=30)
        self.assertEqual(led.new_items([self.item("https://x.test/2")], now=NOW + 10 * 86400), [])
        self.assertEqual(len(led.new_items([self.item("https://x.test/3")], now=NOW + 31 * 86400)), 1)

    def test_duplicates_inside_one_batch_count_once(self):
        led = rc.SeenLedger(self.tmp / "seen.json")
        out = led.new_items([self.item("https://x.test/1"), self.item("https://x.test/1"),
                             self.item("https://x.test/9")], now=NOW)
        self.assertEqual(len(out), 1)

    def test_suppressed_duplicate_does_not_poison_new_url_or_new_role(self):
        led = rc.SeenLedger(self.tmp / "seen.json", window_days=30)
        self.assertEqual(len(led.new_items([self.item("https://x.test/1", "Acme", "Admin")], now=NOW)), 1)
        # New URL suppressed by 30-day role window must not be recorded in urls:
        self.assertEqual(led.new_items([self.item("https://x.test/2", "Acme", "Admin")], now=NOW + 10 * 86400), [])
        self.assertNotIn("https://x.test/2", led.entries["urls"])
        # Existing URL with a brand-new role suppressed by URL match must not record the new role:
        self.assertEqual(led.new_items([self.item("https://x.test/1", "Acme", "Receptionist")], now=NOW + 10 * 86400), [])
        self.assertNotIn(json.dumps(["acme", "receptionist"]), led.entries["roles"])
        # Once the 30-day role window expires, https://x.test/2 is emitted cleanly:
        emitted = led.new_items([self.item("https://x.test/2", "Acme", "Admin")], now=NOW + 31 * 86400)
        self.assertEqual(len(emitted), 1)
        self.assertIn("https://x.test/2", led.entries["urls"])


class TestRunFolder(Tmp):
    def test_receipt_written_on_success(self):
        with rc.RunFolder(self.tmp / "runs", now=NOW) as run:
            run.receipt.update({"leads": 3})
        receipts = list((self.tmp / "runs").glob("*/receipt.json"))
        self.assertEqual(len(receipts), 1)
        data = json.loads(receipts[0].read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["leads"], 3)

    def test_receipt_written_on_unhandled_crash(self):
        with self.assertRaises(ZeroDivisionError):
            with rc.RunFolder(self.tmp / "runs", now=NOW):
                1 / 0
        data = json.loads(next((self.tmp / "runs").glob("*/receipt.json")).read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "crashed")
        self.assertIn("ZeroDivisionError", data["error"])

    def test_two_runs_in_the_same_second_get_two_folders(self):
        for _ in range(2):
            with rc.RunFolder(self.tmp / "runs", now=NOW):
                pass
        self.assertEqual(len(list((self.tmp / "runs").glob("*/receipt.json"))), 2)


class TestBudgetAndDiagnostics(unittest.TestCase):
    def test_budget_uses_the_given_monotonic_clock(self):
        t = [100.0]
        budget = rc.Budget(5.0, clock=lambda: t[0])
        self.assertFalse(budget.expired())
        t[0] = 105.0
        self.assertTrue(budget.expired())

    def test_truncate_diagnostic(self):
        text = "line one | x\n\n\tline two " + "y" * 1000
        out = rc.truncate_diagnostic(text, limit=300)
        self.assertLessEqual(len(out), 300)
        self.assertNotIn("\n", out)
        self.assertNotIn("\t", out)
        self.assertIn("\\|", out)
        self.assertTrue(out.startswith("line one \\| x line two y"))

    def test_problem_lines_cap(self):
        lines = rc.format_problem_lines([f"p{i}" for i in range(45)], cap=17)
        self.assertEqual(len(lines), 18)
        self.assertEqual(lines[:17], [f"p{i}" for i in range(17)])
        self.assertEqual(lines[17], "... 28 more")
        self.assertEqual(rc.format_problem_lines(["a", "b"], cap=17), ["a", "b"])


class TestRunSources(unittest.TestCase):
    def ok(self):
        return [{"n": 1}]

    def boom(self):
        raise RuntimeError("source down")

    def test_partial_failure_keeps_other_sources(self):
        items, problems, code = rc.run_sources({"a": self.ok, "b": self.boom, "c": self.ok})
        self.assertEqual(len(items), 2)
        self.assertEqual(len(problems), 1)
        self.assertIn("b", problems[0])
        self.assertIn("source down", problems[0])
        self.assertEqual(code, rc.ExitCode.PARTIAL)

    def test_all_ok_and_total_failure_codes(self):
        self.assertEqual(rc.run_sources({"a": self.ok})[2], rc.ExitCode.OK)
        items, problems, code = rc.run_sources({"a": self.boom, "b": self.boom})
        self.assertEqual((items, len(problems), code), ([], 2, rc.ExitCode.FAILED))
        self.assertEqual((int(rc.ExitCode.OK), int(rc.ExitCode.PARTIAL), int(rc.ExitCode.FAILED),
                          int(rc.ExitCode.BUSY)), (0, 1, 2, 3))


# ------------------------------------------------------------------ hiredly_leads
class TestHiredlyParsing(unittest.TestCase):
    def test_real_fixture_parses_all_jobs(self):
        cards = hl.parse_listing(FIXTURE)
        self.assertEqual(len(cards), 16)
        self.assertTrue(all(c["url"].startswith("https://my.hiredly.com/jobs/") for c in cards))

    def test_manual_role_filter(self):
        for title in MANUAL:
            self.assertTrue(hl.is_manual_role(title), title)
        for title in ("Administrative Intern", "Internship Admin", "ASSISTANT HR MANAGER", "Sales Executive",
                      "Senior Analyst, General Ledger (Fixed Asset)", "Badminton Coach", "Software Engineer"):
            self.assertFalse(hl.is_manual_role(title), title)
        for title in ("Data Entry Clerk", "Receptionist", "Billing Executive", "Customer Service Officer",
                      "Front Desk Assistant", "Accounts Assistant"):
            self.assertTrue(hl.is_manual_role(title), title)

    def test_no_data_is_an_empty_list(self):
        self.assertEqual(hl.parse_listing("<html><body>nothing</body></html>"), [])


class TestHiredlyCollect(Tmp):
    def fetch_map(self, mapping):
        def fetch(url):
            value = mapping[url]
            if isinstance(value, Exception):
                raise value
            return value
        return fetch

    def test_leads_from_real_fixture(self):
        leads, problems = hl.collect(self.fetch_map({"u1": FIXTURE}), sources=["u1"], now=NOW)
        self.assertEqual(problems, [])
        self.assertEqual(sorted(lead["company"] for lead in leads), sorted(set(MANUAL.values())))
        for lead in leads:
            self.assertEqual(lead["source"], "hiredly")
            self.assertTrue(lead["source_url"].startswith("https://my.hiredly.com/jobs/"))
            self.assertNotIn("email", lead)
            self.assertTrue(lead["signals"])
            self.assertIsInstance(lead["reasons"], list)
            for key in ("company", "source", "source_url", "collected_at", "signals", "industry", "score",
                        "reasons", "website", "link_status"):
                self.assertIn(key, lead)
        titles = {s for lead in leads for s in lead["signals"]}
        self.assertEqual(titles, {f"hiring: {t}" for t in MANUAL})

    def test_one_lead_per_company_across_sources(self):
        leads, _ = hl.collect(self.fetch_map({"u1": FIXTURE, "u2": FIXTURE}), sources=["u1", "u2"], now=NOW)
        companies = [lead["company"] for lead in leads]
        self.assertEqual(len(companies), len(set(companies)))

    def test_a_failing_source_does_not_stop_the_others(self):
        leads, problems = hl.collect(self.fetch_map({"bad": OSError("timed out"), "u1": FIXTURE}),
                                     sources=["bad", "u1"], now=NOW)
        self.assertEqual(len(leads), 4)
        self.assertEqual(len(problems), 1)
        self.assertIn("bad", problems[0])

    def test_main_rerun_same_day_reports_zero_new(self):
        out = self.tmp / "out"
        with mock.patch.object(hl, "default_fetch", return_value=lambda url: FIXTURE), \
                mock.patch.object(hl, "DEFAULT_SOURCES", ["https://my.hiredly.com/jobs-in-admin-human-resources"]):
            code1 = hl.main(["--out", str(out)])
            code2 = hl.main(["--out", str(out)])
        self.assertEqual((code1, code2), (0, 0))
        receipts = sorted(out.glob("runs/*/receipt.json"))
        self.assertEqual(len(receipts), 2)
        first, second = (json.loads(p.read_text(encoding="utf-8")) for p in receipts)
        self.assertEqual((first["new_leads"], second["new_leads"]), (4, 0))
        self.assertTrue(all("email" not in item for item in json.loads(
            (receipts[0].parent / "leads.json").read_text(encoding="utf-8"))))
        self.assertFalse((out / ".lock").exists())

    def test_main_total_failure_still_writes_receipt(self):
        out = self.tmp / "out"

        def broken(url):
            raise OSError("network down")
        with mock.patch.object(hl, "default_fetch", return_value=broken):
            code = hl.main(["--out", str(out)])
        self.assertEqual(code, 2)
        receipt = json.loads(next(out.glob("runs/*/receipt.json")).read_text(encoding="utf-8"))
        self.assertEqual(receipt["new_leads"], 0)
        self.assertTrue(receipt["problems"])

    def test_main_busy_lock_exits_3(self):
        out = self.tmp / "out"
        out.mkdir()
        with rc.RunnerLock(out / ".lock"):
            with mock.patch.object(hl, "default_fetch", return_value=lambda url: FIXTURE):
                self.assertEqual(hl.main(["--out", str(out)]), 3)


if __name__ == "__main__":
    unittest.main()
