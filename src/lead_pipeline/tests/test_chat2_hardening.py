"""Hardening regression tests for Chat 2 outreach, pipeline, CLI, collector, scoring, and PS1 wrappers."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_BUILD_DIR = Path(__file__).resolve().parents[1]
_BIN_DIR = _BUILD_DIR.parent / "bin"
if str(_BUILD_DIR) not in sys.path:
    sys.path.insert(0, str(_BUILD_DIR))

import hiredly_leads  # noqa: E402
import leads_run  # noqa: E402
import outreach  # noqa: E402
import pipeline  # noqa: E402
import runner_core  # noqa: E402
import scoring  # noqa: E402


def _make_lead(
    lead_id: str,
    *,
    company: str = "Acme Sdn Bhd",
    domain: str = "acme.my",
    email: str = "hello@acme.my",
    phone: str = "+60123456789",
    score: int = 80,
    stage: str = "drafted",
    privacy_notice_url: str | None = None,
    alt_keys: list[str] | None = None,
) -> dict:
    lead = {
        "lead_id": lead_id,
        "company": company,
        "source": "fixture",
        "source_url": "https://example.my/jobs/1",
        "collected_at": "2026-11-14T00:00:00+00:00",
        "website": f"http://{domain}" if domain else "",
        "domain": domain,
        "phone": phone,
        "email": email,
        "email_source_url": f"https://{domain}/contact" if domain else "https://example.my/contact",
        "industry": "services",
        "signals": ["no_https"],
        "score": score,
        "reasons": ["no https"],
        "stage": stage,
        "errors": [],
        "draft": None,
        "schema_version": 1,
    }
    if alt_keys is not None:
        lead["alt_keys"] = alt_keys
    if stage == "drafted":
        lead["draft"] = outreach.make_draft(
            lead,
            frozenset(),
            privacy_notice_url=privacy_notice_url,
        )
    return lead


def _hiredly_html(jobs: list[dict]) -> str:
    payload = {"props": {"pageProps": {"jobs": jobs}}}
    return f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></body></html>'


class Chat2HardeningTests(unittest.TestCase):
    def test_suppression_keys_includes_alt_keys(self) -> None:
        lead = _make_lead(
            "l1",
            alt_keys=["mail:Alt.User+sales@Acme.MY", "dom:Legacy.Acme.my", "tel:+60198887766"],
            stage="collected",
        )
        keys = outreach.suppression_keys(lead)
        self.assertIn("mail:hello@acme.my", keys)
        self.assertIn("dom:acme.my", keys)
        self.assertIn("tel:+60123456789", keys)
        self.assertIn("mail:alt.user+sales@acme.my", keys)
        self.assertIn("mail:alt.user@acme.my", keys)
        self.assertIn("dom:legacy.acme.my", keys)
        self.assertIn("tel:+60198887766", keys)
        self.assertTrue(outreach.is_suppressed(lead, frozenset({"dom:legacy.acme.my"})))

    def test_cap_is_bound_to_batch_sha_and_approval_check_send(self) -> None:
        lead = _make_lead("l1")
        batch = outreach.build_batch([lead], "2026-11-14", cap=1)
        outreach.verify_batch(batch)

        tampered = json.loads(json.dumps(batch))
        tampered["cap"] = 10
        with self.assertRaises(ValueError):
            outreach.verify_batch(tampered)

        now = datetime(2026, 11, 14, 1, 0, tzinfo=timezone.utc)
        approval = outreach.approve(batch, ["l1"], "ali@kedaiweb.my", now)
        self.assertEqual(approval["cap"], 1)

        ok, reason = outreach.check_send(
            approval,
            batch["items"][0],
            "ali@kedaiweb.my",
            frozenset(),
            [],
            "2026-11-14",
            cap=1,
        )
        self.assertTrue(ok, reason)

        sent_one = [{"lead_id": "prior", "to": "prior@other.my", "date": "2026-11-14"}]
        ok_enforced, reason_enforced = outreach.check_send(
            approval,
            batch["items"][0],
            "ali@kedaiweb.my",
            frozenset(),
            sent_one,
            "2026-11-14",
            cap=10,
        )
        self.assertFalse(ok_enforced)
        self.assertIn("cap", reason_enforced.lower())

        tampered_approval = json.loads(json.dumps(approval))
        tampered_approval["cap"] = 99
        ok_tampered, reason_tampered = outreach.check_send(
            tampered_approval,
            batch["items"][0],
            "ali@kedaiweb.my",
            frozenset(),
            [],
            "2026-11-14",
            cap=99,
        )
        self.assertFalse(ok_tampered)
        self.assertEqual(reason_tampered, "approval tampered")

    def test_plus_tag_and_company_domain_dedupe_with_freemail_exception(self) -> None:
        f1 = _make_lead(
            "f1",
            company="Alpha Enterprise",
            domain="",
            email="owner+one@gmail.com",
            phone="",
            score=70,
        )
        f2 = _make_lead(
            "f2",
            company="Alpha Second",
            domain="",
            email="owner+two@gmail.com",
            phone="",
            score=90,
        )
        f3 = _make_lead(
            "f3",
            company="Beta Bakery",
            domain="",
            email="otherperson@gmail.com",
            phone="",
            score=85,
        )
        c1 = _make_lead(
            "c1",
            company="Acme Sdn Bhd",
            domain="acme.my",
            email="ceo@acme.my",
            phone="",
            score=95,
        )
        c2 = _make_lead(
            "c2",
            company="Acme HQ",
            domain="acme.my",
            email="ops@acme.my",
            phone="",
            score=88,
        )

        batch = outreach.build_batch([f1, f2, f3, c1, c2], "2026-11-14", cap=10)
        selected_ids = {item["lead_id"] for item in batch["items"]}
        self.assertEqual(selected_ids, {"f2", "f3", "c1"})

        now = datetime(2026, 11, 14, 2, 0, tzinfo=timezone.utc)
        approval = outreach.approve(batch, list(selected_ids), "ali@kedaiweb.my", now)
        by_id = {item["lead_id"]: item for item in batch["items"]}

        sent_plus = [{"lead_id": "old", "to": "owner+prior@gmail.com", "date": "2026-11-14"}]
        ok_plus, _ = outreach.check_send(
            approval, by_id["f2"], "ali@kedaiweb.my", frozenset(), sent_plus, "2026-11-14", cap=10
        )
        self.assertFalse(ok_plus)

        sent_other_gmail = [{"lead_id": "old", "to": "stranger@gmail.com", "date": "2026-11-14"}]
        ok_gmail, gmail_reason = outreach.check_send(
            approval, by_id["f3"], "ali@kedaiweb.my", frozenset(), sent_other_gmail, "2026-11-14", cap=10
        )
        self.assertTrue(ok_gmail, gmail_reason)

        sent_domain = [{"lead_id": "old", "to": "hr@acme.my", "date": "2026-11-14"}]
        ok_domain, _ = outreach.check_send(
            approval, by_id["c1"], "ali@kedaiweb.my", frozenset(), sent_domain, "2026-11-14", cap=10
        )
        self.assertFalse(ok_domain)

    def test_render_draft_privacy_notice_url(self) -> None:
        lead = _make_lead("l1", stage="scored")
        rendered_without = outreach.render_draft(lead)
        self.assertNotIn("Privacy notice:", rendered_without["body"])

        rendered_with = outreach.render_draft(
            lead,
            privacy_notice_url="https://kedaiweb.example/privacy",
        )
        self.assertIn("Privacy notice: https://kedaiweb.example/privacy", rendered_with["body"])

        with self.assertRaises(ValueError):
            outreach.render_draft(lead, privacy_notice_url="ftp://bad.example/privacy")
        with self.assertRaises(ValueError):
            outreach.render_draft(lead, privacy_notice_url="https://kedaiweb.example/{id}")

    def test_run_pipeline_purges_suppressed_drafts_and_skips_enrich(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sup_drafted = _make_lead("sup-1", domain="blocked.my", email="nope@blocked.my", stage="drafted")
            sup_collected = _make_lead("sup-2", domain="blocked.my", email="two@blocked.my", stage="collected")
            sup_collected["draft"] = None
            ok_lead = _make_lead("ok-1", domain="good.my", email="hi@good.my", stage="collected")
            ok_lead["draft"] = None

            store = pipeline.LeadStore(root)
            store.leads[sup_drafted["lead_id"]] = sup_drafted
            store.leads[sup_collected["lead_id"]] = sup_collected
            store.leads[ok_lead["lead_id"]] = ok_lead
            store.save()

            enriched_ids: list[str] = []

            def spy_enrich(lead: dict) -> dict:
                enriched_ids.append(lead["lead_id"])
                return {}

            pipeline.run_pipeline(
                root,
                {},
                enrich=spy_enrich,
                suppressed=frozenset({"dom:blocked.my"}),
                skip_suppressed_enrich=True,
            )

            reloaded = pipeline.LeadStore(root)
            self.assertEqual(enriched_ids, ["ok-1"])
            self.assertEqual(
                reloaded.leads["sup-1"]["draft"],
                {"status": "skipped", "reason": "suppressed"},
            )

    def test_csv_cell_escaping_and_frozen_csv_dedupe_hash(self) -> None:
        self.assertEqual(pipeline._format_csv_cell("+60123456789"), "+60123456789")
        self.assertTrue(pipeline._format_csv_cell("\ufeff=1+1").startswith("'"))
        self.assertTrue(pipeline._format_csv_cell("\u200b+1").startswith("'"))
        self.assertTrue(pipeline._format_csv_cell("\r+60123456789").startswith("'"))
        self.assertTrue(pipeline._format_csv_cell("x\n=1+1").startswith("'"))
        self.assertEqual(pipeline._format_csv_cell("plain\nline"), "plain\nline")

        dedupe_bytes = (_BUILD_DIR / "csv_dedupe.py").read_bytes().replace(b"\r\n", b"\n")
        digest = hashlib.sha256(dedupe_bytes).hexdigest()
        self.assertTrue(digest.startswith("047ffd88fa12eb68"), f"unexpected digest {digest}")

    def test_cli_live_suppression_privacy_url_and_seen_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stderr = io.StringIO()
            with mock.patch("sys.stderr", stderr):
                with self.assertRaises(SystemExit) as cm:
                    leads_run.main(
                        [
                            "--root",
                            str(root),
                            "--hiredly",
                            "--privacy-notice-url",
                            "https://kedaiweb.example/{company}",
                        ]
                    )
            self.assertEqual(cm.exception.code, 2)

            stdout = io.StringIO()
            with mock.patch("sys.stdout", stdout):
                code_missing = leads_run.main(["--root", str(root), "--hiredly"])
            self.assertEqual(code_missing, int(runner_core.ExitCode.FAILED))
            self.assertIn("suppression error", stdout.getvalue())

            (root / "suppression.txt").write_text("blocked.example\n", encoding="utf-8")
            raw_hiredly_lead = {
                "lead_id": "h1",
                "company": "Bintang Studio",
                "source": "hiredly",
                "source_url": "https://hiredly.example/job/1",
                "collected_at": "2026-11-14T00:00:00+00:00",
                "website": "http://bintang.my",
                "domain": "bintang.my",
                "phone": "+60129998877",
                "email": "hello@bintang.my",
                "email_source_url": "https://bintang.my/contact",
                "industry": "services",
                "signals": ["hiring: Web Designer", "no_https"],
                "score": 0,
                "reasons": [],
                "stage": "new",
                "errors": [],
                "draft": None,
                "schema_version": 1,
            }

            def _fake_collect(_fetch, now=None, ledger=None):
                items = [dict(raw_hiredly_lead)]
                if ledger is not None:
                    items = ledger.new_items(items, now or datetime.now().astimezone())
                return items, []

            with mock.patch.object(leads_run.hiredly_leads, "default_fetch", return_value=lambda url: ""):
                with mock.patch.object(leads_run.hiredly_leads, "collect", side_effect=_fake_collect):
                    code1 = leads_run.main(
                        [
                            "--root",
                            str(root),
                            "--hiredly",
                            "--date",
                            "2026-11-14",
                            "--privacy-notice-url",
                            "https://kedaiweb.example/privacy",
                        ]
                    )
            self.assertEqual(code1, int(runner_core.ExitCode.OK))
            self.assertTrue((root / "seen.json").exists())
            batch_json = json.loads(
                (root / "outbox" / "2026-11-14" / "batch.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(batch_json["items"]), 1)
            self.assertIn(
                "Privacy notice: https://kedaiweb.example/privacy",
                batch_json["items"][0]["body"],
            )

            out2 = io.StringIO()
            with mock.patch("sys.stdout", out2):
                with mock.patch.object(leads_run.hiredly_leads, "default_fetch", return_value=lambda url: ""):
                    with mock.patch.object(leads_run.hiredly_leads, "collect", side_effect=_fake_collect):
                        code2 = leads_run.main(
                            [
                                "--root",
                                str(root),
                                "--hiredly",
                                "--date",
                                "2026-11-14",
                            ]
                        )
            self.assertEqual(code2, int(runner_core.ExitCode.OK))
            self.assertIn("0 new", out2.getvalue())

            (root / "seen.json").write_text("{corrupt", encoding="utf-8")
            with mock.patch.object(leads_run.hiredly_leads, "default_fetch", return_value=lambda url: ""):
                with mock.patch.object(
                    leads_run.hiredly_leads,
                    "collect",
                    return_value=([], []),
                ):
                    code3 = leads_run.main(["--root", str(root), "--hiredly", "--date", "2026-11-14"])
            self.assertEqual(code3, int(runner_core.ExitCode.PARTIAL))

    def test_seen_ledger_handles_backward_clock_skew(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "seen.json"
            base_now = 1_800_000_000.0
            led = runner_core.SeenLedger(ledger_path, window_days=30)
            first = led.new_items(
                [{"source_url": "https://x.test/job-1", "company": "Acme Sdn Bhd", "title": "Admin Clerk"}],
                now=base_now,
            )
            self.assertEqual(len(first), 1)
            led.save()

            led2 = runner_core.SeenLedger(ledger_path, window_days=30)
            skewed = led2.new_items(
                [{"source_url": "https://x.test/job-2", "company": "Acme Sdn Bhd", "title": "Admin Clerk"}],
                now=base_now - 3600.0,
            )
            self.assertEqual(skewed, [])

            expired = led2.new_items(
                [{"source_url": "https://x.test/job-2", "company": "Acme Sdn Bhd", "title": "Admin Clerk"}],
                now=base_now + 31 * 86400,
            )
            self.assertEqual(len(expired), 1)

    def test_hiredly_day2_new_role_survives_day1_company_seen(self) -> None:
        day1_html = _hiredly_html(
            [
                {
                    "id": 101,
                    "title": "Admin Clerk",
                    "slug": "acme-admin-clerk",
                    "company": {"name": "Acme Sdn Bhd"},
                    "jobType": "Full Time",
                    "activeAt": "2026-11-14T00:00:00Z",
                }
            ]
        )
        day2_html = _hiredly_html(
            [
                {
                    "id": 101,
                    "title": "Admin Clerk",
                    "slug": "acme-admin-clerk",
                    "company": {"name": "Acme Sdn Bhd"},
                    "jobType": "Full Time",
                    "activeAt": "2026-11-14T00:00:00Z",
                },
                {
                    "id": 102,
                    "title": "Data Entry Clerk",
                    "slug": "acme-data-entry",
                    "company": {"name": "Acme Sdn Bhd"},
                    "jobType": "Full Time",
                    "activeAt": "2026-11-15T00:00:00Z",
                },
            ]
        )

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "hiredly"
            with mock.patch.object(hiredly_leads, "DEFAULT_SOURCES", ["https://my.hiredly.com/jobs-test"]):
                with mock.patch.object(hiredly_leads, "default_fetch", return_value=lambda _u: day1_html):
                    code1 = hiredly_leads.main(["--out", str(out)])
                with mock.patch.object(hiredly_leads, "default_fetch", return_value=lambda _u: day2_html):
                    code2 = hiredly_leads.main(["--out", str(out)])
            self.assertEqual((code1, code2), (0, 0))
            run_leads = [
                json.loads((p / "leads.json").read_text(encoding="utf-8"))
                for p in sorted((out / "runs").iterdir())
            ]
            self.assertEqual(len(run_leads), 2)
            self.assertEqual(run_leads[0][0]["source_url"], "https://my.hiredly.com/jobs/acme-admin-clerk")
            self.assertEqual(run_leads[0][0]["signals"], ["hiring: Admin Clerk"])
            self.assertEqual(len(run_leads[1]), 1)
            self.assertEqual(run_leads[1][0]["source_url"], "https://my.hiredly.com/jobs/acme-data-entry")
            self.assertEqual(run_leads[1][0]["signals"], ["hiring: Data Entry Clerk"])

    def test_scoring_drops_unverified_apollo_title_and_mx_provider(self) -> None:
        lead = _make_lead(
            "s1",
            domain="keysight.com",
            email="",
            phone="",
            stage="enriched",
        )
        lead["industry"] = "hardware"
        lead["signals"] = [
            "title: VP & General Manager",
            "mx_provider: Proofpoint Enterprise Protection",
            "mail: google workspace",
        ]
        score, reasons = scoring.score_lead(lead)
        self.assertEqual(score, 0)
        self.assertEqual(reasons, ["+0 no contact route found"])

    @unittest.skipUnless(sys.platform == "win32", "Windows PowerShell 5.1 test")
    def test_ps1_wrappers_resolve_pwd_and_morning_brief_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "rel-fix.json").write_text("[]", encoding="utf-8")
            (root / "rel-pages.json").write_text("{}", encoding="utf-8")

            harvest_res = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(_BIN_DIR / "scheduled_harvest.ps1"),
                    "-Root",
                    ".\\rel-data",
                    "-Fixture",
                    ".\\rel-fix.json",
                    "-Pages",
                    ".\\rel-pages.json",
                    "-MinBattery",
                    "0",
                    "-DryRun",
                ],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(harvest_res.returncode, 0, harvest_res.stderr)
            self.assertTrue((root / "rel-data" / "logs").is_dir())
            expected_fix = str((root / "rel-fix.json").resolve())
            expected_pages = str((root / "rel-pages.json").resolve())
            self.assertIn(expected_fix, harvest_res.stdout)
            self.assertIn(expected_pages, harvest_res.stdout)

            # morning_brief.ps1: ignore non-date zzz-backup folder, sync $Date on fallback, parse \| and \\ cells
            (root / "outbox" / "zzz-backup").mkdir(parents=True)
            lead = _make_lead(
                "l1",
                company="Alpha | Beta\\",
                domain="alphabeta.my",
                email="hi@alphabeta.my",
            )
            lead["reasons"] = ["site: no|pipe test"]
            batch = outreach.build_batch([lead], "2026-11-10", cap=5)
            outreach.write_batch(batch, root / "outbox")

            later = _make_lead("l2", company="Later Fixture Co", domain="later.example", email="hi@later.example")
            outreach.write_batch(outreach.build_batch([later], "2026-11-20", cap=5), root / "outbox")

            brief_res = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(_BIN_DIR / "morning_brief.ps1"),
                    "-Root",
                    ".",
                    "-Date",
                    "2026-11-15",
                ],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(brief_res.returncode, 0, brief_res.stderr)
            self.assertNotIn("Later Fixture Co", brief_res.stdout)
            self.assertIn("2026-11-10", brief_res.stdout)
            self.assertIn("Alpha | Beta\\", brief_res.stdout)
            self.assertIn("Summary: 1 drafts pending approval", brief_res.stdout)
            summary_txt = (root / "morning-summary.txt").read_text(encoding="utf-8")
            self.assertIn("KedaiWeb Morning Brief (2026-11-10)", summary_txt)
            self.assertNotIn("2026-11-15", summary_txt)


if __name__ == "__main__":
    unittest.main()
