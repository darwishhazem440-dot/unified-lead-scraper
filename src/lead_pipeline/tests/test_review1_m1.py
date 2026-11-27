"""S20 Track A milestone 1, review 1 regression tests (coordinator-written, frozen before the fix round).

Findings from ecc:python-reviewer (H1-H3, M1-M6, lows), ecc:security-reviewer (1-12) and Astra (7 findings),
all against f692e2e. Each test names the finding(s) it pins. Run: python -I build/tests/test_review1_m1.py
"""
import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
BUILD = TESTS.parent
FIXTURES = TESTS / "fixtures"
sys.path.insert(0, str(BUILD))
sys.path.insert(0, str(TESTS))
import lead_schema as ls  # noqa: E402
import scoring  # noqa: E402
import pipeline as pl  # noqa: E402
import outreach as ob  # noqa: E402
import leads_run  # noqa: E402
import test_outreach_m1 as base  # noqa: E402

NOW = datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc)
DATE = "2026-11-10"
SENDER = "me@kedaiweb.example"


def raw(company, **extra):
    base_raw = {"company": company, "source": "fixture", "source_url": "https://directory.example/x"}
    base_raw.update(extra)
    return base_raw


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="leads m1 r1 "))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ------------------------------------------------------------------ store (python H2, Astra high 2)
class StoreShape(Tmp):
    def check_quarantined(self, payload):
        path = self.tmp / "leads.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        store = pl.LeadStore(self.tmp)
        self.assertEqual(store.leads, {})
        self.assertIn("quarantined", store.problem or "")
        kept = list(self.tmp.glob("leads.json.corrupt-*"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(json.loads(kept[0].read_text(encoding="utf-8")), payload)
        kept[0].unlink()

    def test_wrong_shapes_are_quarantined_not_overwritten(self):
        self.check_quarantined({"schema_version": 1, "leads": [{"company": "A"}]})
        self.check_quarantined({"schema_version": 2, "leads": {}})
        self.check_quarantined({"schema_version": 1, "leads": {"dom:a.example": "not a dict"}})


# ------------------------------------------------------------------ merge (python M3, Astra medium 1)
class MergeIndex(Tmp):
    def test_bridge_record_does_not_steal_another_leads_key(self):
        store = pl.LeadStore(self.tmp)
        store.add([raw("A", website="a.example"), raw("B", phone="0123456789")], NOW)
        new, _ = store.add([raw("C", website="a.example", phone="0123456789")], NOW)
        self.assertEqual(new, [])
        self.assertIsNone(store.leads["dom:a.example"]["phone"])
        store.add([raw("D", phone="012-345 6789", signals=["sig D"])], NOW)
        self.assertEqual(store.leads["tel:+60123456789"]["signals"], ["sig D"])
        store.save()
        again = pl.LeadStore(self.tmp)
        again.add([raw("E", phone="+60123456789", signals=["sig E"])], NOW)
        self.assertEqual(again.leads["tel:+60123456789"]["signals"], ["sig D", "sig E"])
        self.assertEqual(len(again.leads), 2)


# ------------------------------------------------------------------ stale derived state (python M2, Astra medium 2)
class StaleDrafts(Tmp):
    def test_new_contact_details_redo_score_and_draft_only_when_changed(self):
        calls = []

        def draft(lead):
            calls.append(lead["lead_id"])
            if not lead["email"]:
                return {"status": "skipped", "reason": "no email printed on company site"}
            return {"status": "drafted", "to": lead["email"]}

        first = [raw("A", website="a.example")]
        second = [raw("A", website="a.example", email="x@a.example", email_source_url="https://a.example")]
        pl.run_pipeline(self.tmp, {"c": lambda: first}, draft=draft, now=NOW)
        pl.run_pipeline(self.tmp, {"c": lambda: second}, draft=draft, now=NOW)
        lead = pl.LeadStore(self.tmp).leads["dom:a.example"]
        self.assertEqual(lead["draft"], {"status": "drafted", "to": "x@a.example"})
        self.assertIn("+10 email printed on own site", lead["reasons"])
        self.assertEqual(calls, ["dom:a.example", "dom:a.example"])
        pl.run_pipeline(self.tmp, {"c": lambda: second}, draft=draft, now=NOW)
        self.assertEqual(len(calls), 2)


# ------------------------------------------------------------------ enrichment safety (python M1, security 1/6/7, Astra)
class EnrichmentSafety(unittest.TestCase):
    def test_off_domain_email_is_not_taken(self):
        page = 'Site by <a href="mailto:hello@webdesigner.example">WebDesigner</a>'
        enrich = pl.make_site_enricher(lambda url: page, year=2026)
        updates = enrich(ls.make_lead(raw("Kedai", website="kedai.example"), now=NOW))
        self.assertNotIn("email", updates)
        sub = pl.make_site_enricher(lambda url: "write to info@mail.kedai.example", year=2026)
        self.assertEqual(sub(ls.make_lead(raw("Kedai", website="kedai.example"), now=NOW))["email"],
                         "info@mail.kedai.example")

    def test_shared_hosts_are_not_fetched_and_score_as_no_website(self):
        calls = []
        enrich = pl.make_site_enricher(lambda url: calls.append(url) or "", year=2026)
        lead = ls.make_lead(raw("Kedai", website="https://www.facebook.com/kedaiali"), now=NOW)
        self.assertEqual(enrich(lead), {})
        self.assertEqual(calls, [])
        self.assertEqual(scoring.score_lead(lead)[1][0], "+30 no website on record")

    def test_ip_literals_ports_and_userinfo(self):
        for value in ("127.0.0.1", "http://127.0.0.1:9222/json", "192.168.1.1", "169.254.169.254/latest",
                      "127.1", "0177.0.0.1", "http://[::1]/", "http://evil.example@127.0.0.1:9222/json/close/x",
                      "http://a.example:6379/"):
            with self.subTest(value=value):
                lead = ls.make_lead(raw("A", website=value), now=NOW)
                self.assertIsNone(lead["website"])
                self.assertIsNone(lead["domain"])
        cleaned = ls.make_lead(raw("A", website="http://user:pw@Acme.example/?token=abc#x"), now=NOW)
        self.assertEqual((cleaned["website"], cleaned["domain"]), ("http://acme.example/", "acme.example"))
        default_port = ls.make_lead(raw("A", website="https://a.example:443/x"), now=NOW)
        self.assertEqual(default_port["website"], "https://a.example/x")
        self.assertEqual(ls.make_lead(raw("A", website="kedai.example"), now=NOW)["website"], "kedai.example")

    def test_script_and_style_text_is_not_printed_text(self):
        page = ("<script>var owner='private@a.example';</script><style>/* x@b.example */</style>"
                "<p>info@a.example</p>")
        self.assertEqual(pl.site_signals(page, "https://a.example", year=2026)["emails"], ["info@a.example"])

    def test_hostile_pages_finish_quickly(self):
        for page in ("<p>" + "©" * 20000, "a" * 40000, "a@" * 20000, "<p>" + "Copyright " * 5000):
            start = time.perf_counter()
            pl.site_signals(page, "https://a.example", year=2026)
            self.assertLess(time.perf_counter() - start, 2.0)


# ------------------------------------------------------------------ text cleaning (python low, security 8/9)
class TextCleaning(Tmp):
    def test_surrogates_and_format_characters_are_dropped(self):
        self.assertEqual(ls.clean_text("Bad \ud800 Co‮​"), "Bad Co")
        self.assertEqual(ls.clean_text("Kedai\x00  Ali\r\n Sdn\tBhd"), "Kedai Ali Sdn Bhd")
        store = pl.LeadStore(self.tmp)
        new, problems = store.add([raw("Bad \ud800 Co"), raw("Fine")], NOW)
        self.assertEqual(len(new), 2)
        store.save()

    def test_length_caps(self):
        lead = ls.make_lead(raw("x" * 1000), now=NOW)
        self.assertLessEqual(len(lead["company"]), 200)
        record = base.lead(signals=["hiring: " + "T" * 500])
        self.assertLessEqual(len(ob.observation(record)), 200)


class CsvBom(Tmp):
    def test_csv_starts_with_utf8_bom(self):
        out = self.tmp / "leads.csv"
        pl.export_csv([ls.make_lead(raw("Kedai Ali"), now=NOW)], out)
        self.assertTrue(out.read_bytes().startswith(b"\xef\xbb\xbf"))


# ------------------------------------------------------------------ suppression (python H3, security 4, lows)
class SuppressionStrict(Tmp):
    def test_bom_inline_comments_and_junk(self):
        path = self.tmp / "s.txt"
        path.write_text("﻿012-345 6789\nx@acme.example  # asked 2026-11-01\n# comment\n\n", encoding="utf-8")
        self.assertEqual(ob.load_suppression(path), {"tel:+60123456789", "mail:x@acme.example"})
        path.write_text("ok@a.example\nnot valid\n", encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            ob.load_suppression(path)
        self.assertIn("line 2", str(caught.exception))

    def test_missing_file(self):
        self.assertEqual(ob.load_suppression(self.tmp / "none.txt"), set())
        with self.assertRaises(FileNotFoundError):
            ob.load_suppression(self.tmp / "none.txt", required=True)

    def test_add_without_trailing_newline_and_shared_hosts(self):
        path = self.tmp / "s.txt"
        path.write_text("a@x.example", encoding="utf-8")
        ob.add_suppression(path, "b@y.example")
        self.assertEqual(ob.load_suppression(path), {"mail:a@x.example", "mail:b@y.example"})
        for value in ("https://facebook.com/x", "wa.me", "instagram.com"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ob.add_suppression(path, value)

    def test_parent_domains_and_plus_addresses(self):
        sub = base.lead(website="https://sub.acme.example", email="c@mail.acme.example")
        self.assertTrue(ob.is_suppressed(sub, {"dom:acme.example"}))
        plus = base.lead(website="https://b.example", email="a+promo@b.example")
        self.assertTrue(ob.is_suppressed(plus, {"mail:a@b.example"}))
        self.assertFalse(ob.is_suppressed(plus, {"dom:other.example"}))


# ------------------------------------------------------------------ send gate (Astra high 1, security 2)
class SendGate(unittest.TestCase):
    def setUp(self):
        record = base.lead(company="Shop", website="https://shop.example", email="sales@mailhost.example",
                           phone="0123456789")
        record["draft"] = ob.make_draft(record, set())
        record["stage"] = "drafted"
        self.batch = ob.build_batch([record], DATE)
        self.item = self.batch["items"][0]
        self.approval = ob.approve(self.batch, [self.item["lead_id"]], SENDER, NOW)

    def test_approval_binds_domain_and_phone(self):
        approved = self.approval["items"][0]
        self.assertEqual((approved["domain"], approved["phone"]), ("shop.example", "+60123456789"))

    def test_send_check_ignores_editable_item_fields(self):
        stripped = dict(self.item, domain=None, phone=None)
        self.assertEqual(ob.check_send(self.approval, stripped, SENDER, {"dom:shop.example"}, [], DATE),
                         (False, "suppressed"))
        self.assertEqual(ob.check_send(self.approval, stripped, SENDER, {"tel:+60123456789"}, [], DATE),
                         (False, "suppressed"))
        decoy = dict(self.item, email="x@other.example")
        self.assertEqual(ob.check_send(self.approval, decoy, SENDER, {"mail:sales@mailhost.example"}, [], DATE),
                         (False, "suppressed"))
        self.assertEqual(ob.check_send(self.approval, dict(self.item), SENDER, set(), [], DATE), (True, "ok"))

    def test_invalid_recipient_or_subject_is_never_batched(self):
        record = base.drafted("Bad", 50, "bad@bad.example")
        record["draft"]["to"] = "bad@bad.example\r\nBcc: victim@evil.example"
        other = base.drafted("Bad2", 40, "b2@b2.example")
        other["draft"]["subject"] = "Hi\nBcc: victim@evil.example"
        batch = ob.build_batch([record, other], DATE)
        self.assertEqual(batch["items"], [])
        self.assertEqual({s["reason"] for s in batch["skipped"]}, {"invalid draft"})


# ------------------------------------------------------------------ files (python lows, security 10)
class FilesAndMarkdown(Tmp):
    def test_lf_line_endings_and_markdown_escapes(self):
        record = base.drafted("Esc", 50, "esc@esc.example")
        record["company"] = "a\\|b $x$ #tag"
        paths = ob.write_batch(ob.build_batch([record], DATE), self.tmp / "out")
        for p in paths["drafts"] + [paths["morning_list"]]:
            self.assertNotIn(b"\r\n", Path(p).read_bytes())
        md = Path(paths["morning_list"]).read_text(encoding="utf-8")
        row = [line for line in md.splitlines() if line.startswith("| 1 |")][0]
        self.assertEqual(row.count(" | "), 6)
        self.assertNotIn("#tag", md)
        self.assertNotIn("$x$", md)


# ------------------------------------------------------------------ CLI (python H1/M4, security 5/6, Astra medium 5)
class Cli(Tmp):
    def run_cli(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch("urllib.request.urlopen", side_effect=AssertionError("network used")):
            code = leads_run.main(["--root", str(self.tmp / "data"), "--date", DATE,
                                   "--fixture", str(FIXTURES / "fake-leads-5.json"),
                                   "--pages", str(FIXTURES / "fake-pages.json"), *extra])
        return code, out.getvalue()

    def day(self):
        return self.tmp / "data" / "outbox" / DATE

    def test_corrupt_or_wrong_sent_log_stops_the_batch(self):
        for content in ('{"oops": 1}', "[1, 2]", "{broken"):
            with self.subTest(content=content):
                shutil.rmtree(self.tmp / "data", ignore_errors=True)
                (self.tmp / "data").mkdir()
                (self.tmp / "data" / "sent-log.json").write_text(content, encoding="utf-8")
                code, out = self.run_cli()
                self.assertEqual(code, 2, out)
                self.assertIn("sent-log", out)
                self.assertFalse((self.day() / "batch.json").exists())

    def test_bad_or_missing_suppression_stops_the_batch(self):
        (self.tmp / "data").mkdir()
        code, out = self.run_cli("--suppression", str(self.tmp / "missing.txt"))
        self.assertEqual(code, 2, out)
        self.assertFalse((self.day() / "batch.json").exists())
        bad = self.tmp / "bad.txt"
        bad.write_text("not valid\n", encoding="utf-8")
        code, out = self.run_cli("--suppression", str(bad))
        self.assertEqual(code, 2, out)
        self.assertIn("suppression", out)

    def test_locked_csv_is_a_partial_run_not_a_crash(self):
        with mock.patch("pipeline.export_csv", side_effect=PermissionError("file is open in Excel")):
            code, out = self.run_cli()
        self.assertEqual(code, 1, out)
        self.assertIn("Excel", out)
        self.assertTrue((self.day() / "morning-list.md").exists())

    def test_runs_as_a_script_under_isolated_mode(self):
        result = subprocess.run([sys.executable, "-I", str(BUILD / "leads_run.py"), "--help"],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_public_url_check(self):
        public = lambda host, port: ["93.184.216.34"]  # noqa: E731
        self.assertIsNone(leads_run.check_public_url("https://kedai.example/", resolve=public))
        for url, resolver in (("https://kedai.example/", lambda h, p: ["127.0.0.1"]),
                              ("https://kedai.example/", lambda h, p: ["93.184.216.34", "10.0.0.5"]),
                              ("https://kedai.example/", lambda h, p: ["169.254.169.254"]),
                              ("http://kedai.example:6379/", public), ("http://u@kedai.example/", public),
                              ("ftp://kedai.example/", public), ("https://127.0.0.1/", public)):
            with self.subTest(url=url), self.assertRaises(ValueError):
                leads_run.check_public_url(url, resolve=resolver)


if __name__ == "__main__":
    unittest.main()
