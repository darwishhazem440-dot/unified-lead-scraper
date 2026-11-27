"""S20 Track A milestone 1, A3 contract tests (coordinator-written before the build, frozen).

Builds two modules in build/:
  outreach.py   suppression list, draft rendering from the KedaiWeb offer (work/s19/demos/6-business,
                offer-master + follow-up-master), daily batch with cap, approval bound to sender + exact
                recipients + content hash, send-time check, morning list. It never sends anything.
  leads_run.py  CLI entry point: collectors -> pipeline (enrich, score, draft) -> batch -> outbox + leads.csv
Depends on the A1 modules (lead_schema, scoring, pipeline). No test touches the network.
Run: python -I build/tests/test_outreach_m1.py
"""
import ast
import contextlib
import hashlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

BUILD = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(BUILD))
import lead_schema as ls  # noqa: E402
import outreach as ob  # noqa: E402
import leads_run  # noqa: E402

NOW = datetime(2026, 11, 10, 1, 0, tzinfo=timezone.utc)
DATE = "2026-11-10"
OPT_OUT = "Reply 'no thanks' and I won't contact you again."


def lead(company="Kedai Kopi Ali", score=50, signals=(), website="http://kedaikopiali.example",
         email="kopiali@kedaikopiali.example", phone=None, reasons=None, draft=None, stage="scored"):
    raw = {"company": company, "source": "fixture", "source_url": "https://directory.example/x",
           "website": website, "phone": phone, "signals": list(signals)}
    if email:
        raw.update(email=email, email_source_url=(website if website and website.startswith("http")
                                                  else "https://directory.example/x"))
    record = ls.make_lead(raw, now=NOW)
    record.update(score=score, reasons=reasons or [f"+{score} test"], stage=stage)
    if draft is not None:
        record.update(draft=draft, stage="drafted")
    return record


def drafted(company, score, email, **kw):
    record = lead(company=company, score=score, email=email, website="https://" + email.split("@")[1], **kw)
    record["draft"] = ob.make_draft(record, set())
    record["stage"] = "drafted"
    return record


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="leads m1 outreach "))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ------------------------------------------------------------------ suppression
class Suppression(Tmp):
    def test_load_normalises_every_kind(self):
        path = self.tmp / "suppression.txt"
        path.write_text("# opted out\n\nInfo@Kedai.Example\nhttps://www.Salon.example/home\n"
                        "012-345 6789\n", encoding="utf-8")  # review 1: junk lines now raise
        self.assertEqual(ob.load_suppression(path),
                         {"mail:info@kedai.example", "dom:salon.example", "tel:+60123456789"})
        self.assertEqual(ob.load_suppression(self.tmp / "missing.txt"), set())

    def test_add_appends_and_rejects_junk(self):
        path = self.tmp / "sub" / "suppression.txt"
        self.assertEqual(ob.add_suppression(path, " Boss@Shop.example "), "mail:boss@shop.example")
        self.assertEqual(ob.add_suppression(path, "www.other.example"), "dom:other.example")
        self.assertEqual(ob.load_suppression(path), {"mail:boss@shop.example", "dom:other.example"})
        with self.assertRaises(ValueError):
            ob.add_suppression(path, "hello world")

    def test_is_suppressed_by_email_domain_or_phone(self):
        record = lead(email="kopiali@kedaikopiali.example", phone="0123456789")
        self.assertFalse(ob.is_suppressed(record, set()))
        for key in ("mail:kopiali@kedaikopiali.example", "dom:kedaikopiali.example", "tel:+60123456789"):
            self.assertTrue(ob.is_suppressed(record, {key}), key)
        other_site = lead(website="https://another.example", email="x@kedaikopiali.example")
        self.assertTrue(ob.is_suppressed(other_site, {"dom:kedaikopiali.example"}))  # email's domain counts


# ------------------------------------------------------------------ drafts
EXPECTED_BODY = (
    "Hi Kedai Kopi Ali team,\n"
    "\n"
    "A quick check of your website showed it is not set up for phone screens.\n"
    "\n"
    "I run KedaiWeb, a small web studio in Malaysia that helps local businesses with mobile-friendly "
    "websites, WhatsApp chat buttons and Google Maps links.\n"
    "\n"
    "I work on a fixed quote with no hidden charges. You pay 50% upfront and the remaining 50% only "
    "after you approve the finished site, with 30 days of free fixes.\n"
    "\n"
    "Would you be open to a quick 15-minute call this week?\n"
    "\n"
    "Best regards,\n"
    "KedaiWeb\n"
    "\n"
    "I found your contact details on http://kedaikopiali.example.\n"
    "Reply 'no thanks' and I won't contact you again."
)


class Drafts(unittest.TestCase):
    def test_exact_render(self):
        record = lead(signals=["site: http only", "site: no mobile viewport", "site: no whatsapp link"])
        draft = ob.render_draft(record)
        self.assertEqual(draft["to"], "kopiali@kedaikopiali.example")
        self.assertEqual(draft["subject"], "Quick question about Kedai Kopi Ali's website")
        self.assertEqual(draft["body"], EXPECTED_BODY)
        self.assertEqual(draft["template"], ob.TEMPLATE_VERSION)
        self.assertEqual(ob.OPT_OUT_LINE, OPT_OUT)

    def test_observation_priority_and_texts(self):
        cases = [
            (["site: no whatsapp link", "site: no mobile viewport"],
             "A quick check of your website showed it is not set up for phone screens."),
            (["site: no whatsapp link", "site: http only"],
             "A quick check of your website showed it does not use a secure (https) connection."),
            (["site: old copyright", "site: no whatsapp link"],
             "A quick check of your website showed it has no WhatsApp chat button."),
            (["hiring: Admin Clerk", "site: old copyright"],
             "A quick check of your website showed the copyright year has not been updated for a few years."),
            (["hiring: Admin Clerk", "hiring: Clerk"], "I saw that Kedai Kopi Ali is hiring: Admin Clerk."),
            (["site: could not load"], None),
            ([], None),
        ]
        for signals, expected in cases:
            with self.subTest(signals=signals):
                self.assertEqual(ob.observation(lead(signals=signals)), expected)

    def test_no_observation_and_no_website(self):
        record = lead(website=None, email="owner@kedai.example", signals=[])
        draft = ob.render_draft(record)
        self.assertEqual(draft["subject"], "A website for Kedai Kopi Ali")
        self.assertNotIn("\n\n\n", draft["body"])
        self.assertTrue(draft["body"].startswith("Hi Kedai Kopi Ali team,\n\nI run KedaiWeb"))
        self.assertIn("I found your contact details on https://directory.example/x.", draft["body"])
        self.assertTrue(draft["body"].endswith(OPT_OUT))

    def test_header_injection_and_placeholders(self):
        record = lead(signals=["hiring: Clerk\r\nBcc: victim@evil.example"])
        record["company"] = "Ali\r\nBcc: victim@evil.example"
        draft = ob.render_draft(record, sign_off="Alex\n, KedaiWeb")
        for field in ("subject", "to"):
            self.assertNotIn("\r", draft[field])
            self.assertNotIn("\n", draft[field])
        self.assertNotRegex(draft["body"], r"[\[\]{}]")
        self.assertIn("Alex , KedaiWeb", draft["body"])

    def test_render_needs_an_email(self):
        with self.assertRaises(ValueError):
            ob.render_draft(lead(email=None))

    def test_make_draft_statuses(self):
        self.assertEqual(ob.make_draft(lead(email=None), set()),
                         {"status": "skipped", "reason": "no email printed on company site"})
        self.assertEqual(ob.make_draft(lead(), {"dom:kedaikopiali.example"}),
                         {"status": "skipped", "reason": "suppressed"})
        made = ob.make_draft(lead(), set())
        self.assertEqual(made["status"], "drafted")
        self.assertEqual(made["content_sha256"], ob.content_sha256(made["to"], made["subject"], made["body"]))
        self.assertTrue(made["body"].endswith(OPT_OUT))

    def test_content_hash_formula(self):
        expected = hashlib.sha256(json.dumps(["a@b.example", "S", "B"], ensure_ascii=False,
                                             separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(ob.content_sha256("a@b.example", "S", "B"), expected)


# ------------------------------------------------------------------ batch
class Batch(unittest.TestCase):
    def leads(self):
        return [drafted("Low", 10, "low@low.example"), drafted("High", 90, "hi@high.example"),
                drafted("Mid", 50, "mid@mid.example"), drafted("Mid Twin", 40, "mid@mid.example"),
                lead(company="NoMail", email=None, draft={"status": "skipped",
                                                          "reason": "no email printed on company site"}),
                lead(company="Not drafted yet")]

    def test_order_cap_duplicates_and_skips(self):
        batch = ob.build_batch(self.leads(), DATE, cap=2)
        self.assertEqual([i["company"] for i in batch["items"]], ["High", "Mid"])
        skipped = {s["company"]: s["reason"] for s in batch["skipped"]}
        self.assertEqual(skipped, {"Mid Twin": "duplicate recipient", "Low": "over daily cap",
                                   "NoMail": "no email printed on company site"})
        self.assertEqual((batch["date"], batch["cap"], batch["template"]), (DATE, 2, ob.TEMPLATE_VERSION))
        item = batch["items"][0]
        for key in ("lead_id", "company", "to", "subject", "body", "content_sha256", "score", "reasons",
                    "domain", "phone"):
            self.assertIn(key, item)

    def test_suppression_and_sent_log_rechecked(self):
        log = [{"lead_id": "dom:other.example", "to": "hi@high.example", "date": "2026-11-01",
                "content_sha256": "x"},
               {"lead_id": "dom:sent-today.example", "to": "t@sent-today.example", "date": DATE,
                "content_sha256": "y"}]
        batch = ob.build_batch(self.leads(), DATE, cap=2, sent_log=log, suppressed={"dom:mid.example"})
        skipped = {s["company"]: s["reason"] for s in batch["skipped"]}
        self.assertEqual(skipped["High"], "already sent")
        self.assertEqual(skipped["Mid"], "suppressed")
        self.assertEqual(skipped["Mid Twin"], "suppressed")
        self.assertEqual([i["company"] for i in batch["items"]], ["Low"])  # cap 2 minus 1 sent today

    def test_hash_is_stable_and_tracks_edits(self):
        leads = self.leads()
        first = ob.build_batch(leads, DATE)
        self.assertEqual(first["batch_sha256"], ob.build_batch(leads, DATE)["batch_sha256"])
        leads[1]["draft"]["body"] += " edited"
        second = ob.build_batch(leads, DATE)
        self.assertNotEqual(first["batch_sha256"], second["batch_sha256"])
        high = [i for i in second["items"] if i["company"] == "High"][0]
        self.assertEqual(high["content_sha256"], ob.content_sha256(high["to"], high["subject"], high["body"]))


# ------------------------------------------------------------------ approval and send check
class Approval(unittest.TestCase):
    def setUp(self):
        self.batch = ob.build_batch(Batch().leads(), DATE, cap=10)
        self.ids = [i["lead_id"] for i in self.batch["items"]]
        self.approval = ob.approve(self.batch, self.ids[:2], "Me@KedaiWeb.example", NOW)
        self.item = dict(self.batch["items"][0])

    def check(self, item=None, sender="me@kedaiweb.example", suppressed=frozenset(), log=(), today=DATE,
              approval=None, cap=20):
        return ob.check_send(approval or self.approval, item or self.item, sender, set(suppressed), list(log),
                             today, cap=cap)

    def test_approval_record(self):
        a = self.approval
        self.assertEqual((a["date"], a["sender"], a["batch_sha256"]), (DATE, "me@kedaiweb.example",
                                                                       self.batch["batch_sha256"]))
        self.assertEqual([i["lead_id"] for i in a["items"]], self.ids[:2])
        self.assertEqual(set(a["items"][0]), {"lead_id", "to", "content_sha256", "domain", "phone"})  # review 1
        self.assertEqual(a["approved_at"], NOW.isoformat())
        self.assertRegex(a["approval_sha256"], r"^[0-9a-f]{64}$")

    def test_approve_rejects_bad_input(self):
        for ids, sender in ((["dom:not-in-batch.example"], "me@kedaiweb.example"), ([], "me@kedaiweb.example"),
                            (self.ids[:1] * 2, "me@kedaiweb.example"), (self.ids[:1], "not an email")):
            with self.subTest(ids=ids, sender=sender), self.assertRaises(ValueError):
                ob.approve(self.batch, ids, sender, NOW)
        changed = json.loads(json.dumps(self.batch))
        changed["items"][0]["body"] += " edited after review"
        changed["items"][0]["content_sha256"] = ob.content_sha256(
            changed["items"][0]["to"], changed["items"][0]["subject"], changed["items"][0]["body"])
        with self.assertRaises(ValueError):
            ob.approve(changed, self.ids[:1], "me@kedaiweb.example", NOW)

    def test_send_check_matrix(self):
        self.assertEqual(self.check(), (True, "ok"))
        edited = dict(self.item, body=self.item["body"] + " P.S.")
        self.assertEqual(self.check(item=edited), (False, "content changed"))
        self.assertEqual(self.check(item=dict(self.item, to="other@high.example")), (False, "recipient changed"))
        self.assertEqual(self.check(sender="someone@else.example"), (False, "sender changed"))
        self.assertEqual(self.check(suppressed={"mail:" + self.item["to"]}), (False, "suppressed"))
        self.assertEqual(self.check(suppressed={"dom:" + self.item["to"].split("@")[1]}), (False, "suppressed"))
        sent = [{"lead_id": self.item["lead_id"], "to": self.item["to"], "date": DATE,
                 "content_sha256": self.item["content_sha256"]}]
        self.assertEqual(self.check(log=sent), (False, "already sent"))
        self.assertEqual(self.check(today="2026-11-11"), (False, "approval expired"))
        not_approved = dict(self.batch["items"][2])
        self.assertEqual(self.check(item=not_approved), (False, "not approved"))
        tampered = json.loads(json.dumps(self.approval))
        tampered["items"].append({"lead_id": not_approved["lead_id"], "to": not_approved["to"],
                                  "content_sha256": not_approved["content_sha256"]})
        self.assertEqual(self.check(item=not_approved, approval=tampered), (False, "approval tampered"))
        others = [{"lead_id": f"dom:x{n}.example", "to": f"a@x{n}.example", "date": DATE,
                   "content_sha256": "z"} for n in range(3)]
        self.assertEqual(self.check(log=others, cap=3), (False, "daily cap reached"))


# ------------------------------------------------------------------ outbox files
class Outbox(Tmp):
    def test_files_and_morning_list(self):
        leads = Batch().leads()
        evil = drafted("<img src=x onerror=alert(1)> | [link](javascript:x)", 70, "evil@evil.example")
        evil["company"] = "<img src=x onerror=alert(1)> | [link](javascript:x)\nrow"
        evil["draft"] = ob.make_draft(evil, set())
        batch = ob.build_batch(leads + [evil], DATE, cap=10)
        paths = ob.write_batch(batch, self.tmp / "outbox")
        day = (self.tmp / "outbox" / DATE).resolve()
        self.assertEqual(Path(paths["morning_list"]).resolve(), day / "morning-list.md")
        self.assertEqual(Path(paths["batch"]).resolve(), day / "batch.json")
        self.assertEqual(json.loads(Path(paths["batch"]).read_text(encoding="utf-8"))["batch_sha256"],
                         batch["batch_sha256"])
        self.assertEqual(len(paths["drafts"]), len(batch["items"]))
        for p in paths["drafts"]:
            p = Path(p).resolve()
            self.assertEqual(p.parent, day / "drafts")
            self.assertRegex(p.name, r"^[a-z0-9._-]+\.txt$")
            text = p.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("To: "))
            self.assertIn("\nSubject: ", text)
            self.assertIn(OPT_OUT, text)
        md = Path(paths["morning_list"]).read_text(encoding="utf-8")
        self.assertIn("# Morning list " + DATE, md)
        self.assertIn("Nothing has been sent. Sender: not chosen yet.", md)
        self.assertIn(batch["batch_sha256"][:12], md)
        self.assertIn("30 days of free fixes", md)  # owner must confirm the offer terms
        self.assertNotIn("<img", md)
        self.assertNotIn("](javascript", md)
        rows = [line for line in md.splitlines() if line.startswith("| ") and line[2:3].isdigit()]
        self.assertEqual(len(rows), len(batch["items"]))
        evil_row = [r for r in rows if "onerror" in r][0]
        self.assertEqual(evil_row.count(" | "), 6)  # 7 columns, the company's own pipe is escaped
        self.assertIn("## Skipped", md)
        self.assertIn("duplicate recipient", md)

    def test_bad_date_is_refused(self):
        batch = ob.build_batch([], DATE)
        for bad in ("../../x", "2026-11-1", "2026/11/10", "x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ob.write_batch(dict(batch, date=bad), self.tmp / "outbox")
        self.assertFalse((self.tmp / "x").exists())

    def test_rewrite_removes_stale_drafts(self):
        leads = Batch().leads()
        ob.write_batch(ob.build_batch(leads, DATE, cap=10), self.tmp / "outbox")
        paths = ob.write_batch(ob.build_batch(leads, DATE, cap=1), self.tmp / "outbox")
        drafts = list((self.tmp / "outbox" / DATE / "drafts").glob("*.txt"))
        self.assertEqual(len(drafts), 1)
        self.assertEqual(len(paths["drafts"]), 1)


class NeverSends(unittest.TestCase):
    def test_outreach_has_no_network_or_mail_imports(self):
        tree = ast.parse((BUILD / "outreach.py").read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add(node.module or "")
        banned = {"smtplib", "socket", "ssl", "http.client", "urllib.request", "requests", "imaplib",
                  "poplib", "subprocess", "webbrowser"}
        self.assertFalse({n for n in names if n in banned or n.split(".")[0] in {"requests", "smtplib"}}, names)
        for attr in ("send", "send_batch", "send_email"):
            self.assertFalse(hasattr(ob, attr), attr)


# ------------------------------------------------------------------ end to end
class EndToEnd(Tmp):
    def run_cli(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch("urllib.request.urlopen", side_effect=AssertionError("network used")), \
                mock.patch("hiredly_leads.default_fetch", side_effect=AssertionError("network used")):
            code = leads_run.main(["--root", str(self.tmp / "data"), "--date", DATE,
                                   "--fixture", str(FIXTURES / "fake-leads-5.json"),
                                   "--pages", str(FIXTURES / "fake-pages.json"), *extra])
        return code, out.getvalue()

    def test_dry_run_on_five_fake_leads_then_rerun(self):
        (self.tmp / "data").mkdir()
        (self.tmp / "data" / "suppression.txt").write_text("pusattuisyen.example\n", encoding="utf-8")
        code, out = self.run_cli()
        self.assertEqual(code, 0, out)
        self.assertIn("5 new", out)
        data = self.tmp / "data"
        store = json.loads((data / "leads.json").read_text(encoding="utf-8"))["leads"]
        self.assertEqual(len(store), 5)
        scores = {v["company"]: v["score"] for v in store.values()}
        self.assertEqual(scores, {"Kedai Kopi Ali": 80, "Klinik Gigi Sentosa": 25, "Bengkel Auto Jaya": 65,
                                  "Pusat Tuisyen Cemerlang": 35, "Salon Mawar": 55})
        for record in store.values():
            self.assertEqual(record["stage"], "drafted")
            self.assertEqual(sum(int(r.split()[0]) for r in record["reasons"]), record["score"])
        batch = json.loads((data / "outbox" / DATE / "batch.json").read_text(encoding="utf-8"))
        self.assertEqual([i["company"] for i in batch["items"]],
                         ["Kedai Kopi Ali", "Salon Mawar", "Klinik Gigi Sentosa"])
        self.assertEqual({s["company"]: s["reason"] for s in batch["skipped"]},
                         {"Bengkel Auto Jaya": "no email printed on company site",
                          "Pusat Tuisyen Cemerlang": "suppressed"})
        kopi = batch["items"][0]
        self.assertEqual(kopi["to"], "kopiali@kedaikopiali.example")
        self.assertIn("A quick check of your website showed it is not set up for phone screens.", kopi["body"])
        self.assertIn("I found your contact details on http://kedaikopiali.example.", kopi["body"])
        self.assertTrue((data / "outbox" / DATE / "morning-list.md").exists())
        self.assertEqual(len(list((data / "outbox" / DATE / "drafts").glob("*.txt"))), 3)
        csv_text = (data / "leads.csv").read_text(encoding="utf-8")
        self.assertEqual(len(csv_text.strip().splitlines()), 6)
        code2, out2 = self.run_cli()
        self.assertEqual(code2, 0, out2)
        self.assertIn("0 new", out2)
        batch2 = json.loads((data / "outbox" / DATE / "batch.json").read_text(encoding="utf-8"))
        self.assertEqual(batch2["batch_sha256"], batch["batch_sha256"])

    def test_sent_log_and_cap_flags(self):
        (self.tmp / "data").mkdir()
        (self.tmp / "data" / "sent-log.json").write_text(json.dumps(
            [{"lead_id": "dom:kedaikopiali.example", "to": "kopiali@kedaikopiali.example",
              "date": "2026-11-05", "content_sha256": "old"}]), encoding="utf-8")
        code, out = self.run_cli("--cap", "1", "--sign-off", "Alex, KedaiWeb")
        self.assertEqual(code, 0, out)
        batch = json.loads((self.tmp / "data" / "outbox" / DATE / "batch.json").read_text(encoding="utf-8"))
        self.assertEqual([i["company"] for i in batch["items"]], ["Salon Mawar"])
        self.assertTrue(batch["items"][0]["body"].count("Alex, KedaiWeb") == 1)
        skipped = {s["company"]: s["reason"] for s in batch["skipped"]}
        self.assertEqual(skipped["Kedai Kopi Ali"], "already sent")
        self.assertEqual(skipped["Klinik Gigi Sentosa"], "over daily cap")


if __name__ == "__main__":
    unittest.main()
