"""S20 Track A milestone 2: regression tests for Codex Sol's final M1 review (8 medium findings).

Coordinator-written and frozen before the fix round. Evidence: Sol review r2, snapshot 3d2a39d,
listed in docs/m1-open-items.md. One class per finding (S1-S8).
Run: python -I build/tests/test_m2_sol_fixes.py
"""
import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BUILD = TESTS.parent
sys.path.insert(0, str(BUILD))
sys.path.insert(0, str(TESTS))
import lead_schema as ls  # noqa: E402
import pipeline as pl  # noqa: E402
import outreach as ob  # noqa: E402
import test_outreach_m1 as base  # noqa: E402

NOW = datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc)
DATE = "2026-11-10"
SENDER = "me@kedaiweb.example"


def raw(company, **extra):
    record = {"company": company, "source": "fixture", "source_url": "https://directory.example/x"}
    record.update(extra)
    return record


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="leads m2 sol "))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ------------------------------------------------------------------ S1 check_send current identifiers
class S1CheckSendCurrentItem(unittest.TestCase):
    def setUp(self):
        leads = [base.drafted("Kedai A", 60, "hello@kedaia.example"),
                 base.drafted("Kedai B", 50, "hello@kedaib.example")]
        self.batch = ob.build_batch(leads, DATE, cap=10)
        self.item = dict(self.batch["items"][0])
        self.assertIsNone(self.item.get("phone"))
        self.approval = ob.approve(self.batch, [self.item["lead_id"]], SENDER, NOW)

    def check(self, item, suppressed):
        return ob.check_send(self.approval, item, SENDER, set(suppressed), [], DATE)

    def test_phone_learned_after_approval_then_opted_out_blocks_send(self):
        item = dict(self.item, phone="+60123456789")
        self.assertEqual(self.check(item, {"tel:+60123456789"}), (False, "suppressed"))

    def test_domain_learned_after_approval_then_opted_out_blocks_send(self):
        item = dict(self.item, domain="kedaia-group.example")
        self.assertEqual(self.check(item, {"dom:kedaia-group.example"}), (False, "suppressed"))

    def test_unrelated_suppression_still_allows_send(self):
        item = dict(self.item, phone="+60123456789")
        self.assertEqual(self.check(item, {"tel:+60199999999"}), (True, "ok"))


# ------------------------------------------------------------------ S2 shared host aliases
class S2SharedHostAliases(Tmp):
    ALIASES = ("fb.com", "fb.me", "m.me", "maps.app.goo.gl", "maps.google.com.my", "google.com.my",
               "wa.link", "t.me", "bit.ly", "m.facebook.com", "web.facebook.com")

    def test_aliases_are_shared_hosts(self):
        for host in self.ALIASES:
            with self.subTest(host=host):
                self.assertTrue(ls.is_shared_host(host))

    def test_own_domains_are_not_shared(self):
        for host in ("kedai.example", "myfb.com.my", "notgoogle.com.my", "tme.example"):
            with self.subTest(host=host):
                self.assertFalse(ls.is_shared_host(host))

    def test_two_businesses_on_alias_hosts_never_merge(self):
        store = pl.LeadStore(self.tmp)
        pairs = (("https://fb.com/kedaiA", "https://fb.com/kedaiB"),
                 ("https://m.me/kedaiA", "https://m.me/kedaiB"),
                 ("https://maps.google.com.my/?cid=1", "https://maps.google.com.my/?cid=2"))
        for first, second in pairs:
            with self.subTest(host=first):
                new_a, _ = store.add([raw("A " + first, website=first)], NOW)
                new_b, _ = store.add([raw("B " + second, website=second)], NOW)
                self.assertEqual(len(new_a), 1)
                self.assertEqual(len(new_b), 1)
                self.assertNotEqual(new_a, new_b)

    def test_alias_host_cannot_be_suppressed_as_a_domain(self):
        with self.assertRaises(ValueError):
            ob.add_suppression(self.tmp / "suppression.txt", "fb.com")


# ------------------------------------------------------------------ S3 website learned late -> enrich again
class S3WebsiteLearnedLate(Tmp):
    def finished_lead(self, stage):
        lead = ls.make_lead(raw("Kedai", phone="0123456789"), now=NOW)
        lead.update(stage=stage, score=40, reasons=["+40 test"],
                    draft={"status": "skipped", "reason": "no email printed on company site"})
        return lead

    def test_apply_updates_sends_lead_back_to_collected(self):
        for stage in ("enriched", "scored", "drafted"):
            with self.subTest(stage=stage):
                lead = pl.apply_updates(self.finished_lead(stage), {"website": "https://kedai.example"})
                self.assertEqual(lead["website"], "https://kedai.example")
                self.assertEqual(lead["stage"], "collected")
                self.assertIsNone(lead["draft"])

    def test_non_website_update_still_goes_to_enriched(self):
        lead = pl.apply_updates(self.finished_lead("drafted"), {"signals": ["hiring: admin"]})
        self.assertEqual(lead["stage"], "enriched")
        self.assertIsNone(lead["draft"])

    def test_next_run_fetches_the_new_website(self):
        fetched = []

        def fetch(url):
            fetched.append(url)
            return '<a href="mailto:hi@kedai.example">mail</a>'

        enrich = pl.make_site_enricher(fetch, year=2026)
        first = {"one": lambda: [raw("Kedai", phone="0123456789")]}
        result = pl.run_pipeline(self.tmp, first, enrich=enrich, draft=lambda lead: {"status": "skipped"}, now=NOW)
        self.assertEqual((result["new"], fetched), (1, []))
        second = {"one": lambda: [raw("Kedai", phone="012-345 6789", website="kedai.example")]}
        pl.run_pipeline(self.tmp, second, enrich=enrich, draft=lambda lead: {"status": "skipped"}, now=NOW)
        self.assertEqual(fetched, ["https://kedai.example"])
        stored = pl.LeadStore(self.tmp).leads["tel:+60123456789"]
        self.assertEqual(stored["email"], "hi@kedai.example")
        self.assertEqual(stored["stage"], "drafted")


# ------------------------------------------------------------------ S4 extra identity keys kept after merge
class S4ExtraIdentityKeys(Tmp):
    def seed(self):
        store = pl.LeadStore(self.tmp)
        store.add([raw("Kedai A", website="a.example", phone="0123456789")], NOW)
        new, _ = store.add([raw("Kedai A branch", website="a.example", phone="0198765432",
                                email="boss@a.example", email_source_url="https://a.example")], NOW)
        self.assertEqual(new, [])
        return store

    def test_second_phone_merges_in_same_run(self):
        store = self.seed()
        new, _ = store.add([raw("Kedai A (phone only)", phone="019-876 5432", signals=["sig later"])], NOW)
        self.assertEqual(new, [])
        self.assertEqual(len(store.leads), 1)
        self.assertIn("sig later", store.leads["dom:a.example"]["signals"])

    def test_second_phone_merges_after_restart(self):
        self.seed().save()
        again = pl.LeadStore(self.tmp)
        self.assertIsNone(again.problem)
        new, _ = again.add([raw("Kedai A (phone only)", phone="+60198765432")], NOW)
        self.assertEqual(new, [])
        self.assertEqual(list(again.leads), ["dom:a.example"])

    def test_learned_key_never_steals_another_leads_key(self):
        store = pl.LeadStore(self.tmp)
        store.add([raw("A", website="a.example"), raw("B", phone="0123456789")], NOW)
        store.add([raw("C", website="a.example", phone="0123456789")], NOW)
        store.save()
        again = pl.LeadStore(self.tmp)
        again.add([raw("D", phone="012-345 6789", signals=["sig D"])], NOW)
        self.assertEqual(again.leads["tel:+60123456789"]["signals"], ["sig D"])
        self.assertNotIn("sig D", again.leads["dom:a.example"]["signals"])

    def test_old_store_without_extra_keys_still_loads(self):
        lead = ls.make_lead(raw("Old", website="old.example"), now=NOW)
        (self.tmp / "leads.json").write_text(json.dumps({"schema_version": 1, "leads": {lead["lead_id"]: lead}}),
                                             encoding="utf-8")
        store = pl.LeadStore(self.tmp)
        self.assertIsNone(store.problem)
        self.assertEqual(list(store.leads), ["dom:old.example"])


# ------------------------------------------------------------------ S5 industry change invalidates
class S5IndustryInvalidates(unittest.TestCase):
    def test_industry_learned_after_scoring_resets_score_stage_and_draft(self):
        for stage in ("scored", "drafted"):
            with self.subTest(stage=stage):
                lead = ls.make_lead(raw("Kedai", website="kedai.example"), now=NOW)
                lead.update(stage=stage, score=20, reasons=["+20 test"], draft={"status": "drafted"})
                pl.apply_updates(lead, {"industry": "Cafe"})
                self.assertEqual(lead["industry"], "cafe")
                self.assertEqual(lead["stage"], "enriched")
                self.assertIsNone(lead["draft"])

    def test_same_industry_changes_nothing(self):
        lead = ls.make_lead(raw("Kedai", website="kedai.example", industry="cafe"), now=NOW)
        lead.update(stage="drafted", score=20, draft={"status": "drafted"})
        pl.apply_updates(lead, {"industry": "cafe"})
        self.assertEqual(lead["stage"], "drafted")
        self.assertEqual(lead["draft"], {"status": "drafted"})


# ------------------------------------------------------------------ S6 per-record validation on load
class S6RecordValidation(Tmp):
    def good(self, name="Good", site="good.example"):
        return ls.make_lead(raw(name, website=site), now=NOW)

    def check_quarantined(self, bad):
        good = self.good()
        payload = {"schema_version": 1, "leads": {good["lead_id"]: good, "dom:bad.example": bad}}
        path = self.tmp / "leads.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        store = pl.LeadStore(self.tmp)
        self.assertEqual(store.leads, {})
        self.assertIn("quarantined", store.problem or "")
        kept = list(self.tmp.glob("leads.json.corrupt-*"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(json.loads(kept[0].read_text(encoding="utf-8")), payload)
        kept[0].unlink()

    def test_malformed_records_quarantine_the_store(self):
        bad_base = self.good("Bad", "bad.example")
        cases = {
            "invalid stage": dict(bad_base, stage="sent"),
            "missing company": {k: v for k, v in bad_base.items() if k != "company"},
            "empty company": dict(bad_base, company="  "),
            "missing stage": {k: v for k, v in bad_base.items() if k != "stage"},
            "signals not a list": dict(bad_base, signals="site: http only"),
            "errors not a list": dict(bad_base, errors=None),
            "score not int": dict(bad_base, score="90"),
            "bad source_url": dict(bad_base, source_url="javascript:alert(1)"),
        }
        for label, bad in cases.items():
            with self.subTest(case=label):
                self.check_quarantined(bad)

    def test_valid_records_at_every_stage_load(self):
        leads = {}
        for i, stage in enumerate(ls.STAGES):
            lead = self.good(f"Kedai {i}", f"kedai{i}.example")
            lead["stage"] = stage
            if stage in ("scored", "drafted"):
                lead.update(score=30, reasons=["+30 test"])
            leads[lead["lead_id"]] = lead
        (self.tmp / "leads.json").write_text(json.dumps({"schema_version": 1, "leads": leads}), encoding="utf-8")
        store = pl.LeadStore(self.tmp)
        self.assertIsNone(store.problem)
        self.assertEqual(len(store.leads), 4)


# ------------------------------------------------------------------ S7 enricher fetches the homepage only
class S7HomepageOnly(unittest.TestCase):
    def test_path_query_and_fragment_are_dropped(self):
        calls = []

        def fetch(url):
            calls.append(url)
            return '<a href="mailto:info@kedai.example">x</a>'

        enrich = pl.make_site_enricher(fetch, year=2026)
        cases = (("http://kedai.example/home", "http://kedai.example"),
                 ("https://www.Kedai.example/a/b/c", "https://www.kedai.example"),
                 ("kedai.example/menu", "https://kedai.example"),
                 ("https://kedai.example/../../admin", "https://kedai.example"))
        for website, expected in cases:
            with self.subTest(website=website):
                lead = ls.make_lead(raw("Kedai", website=website), now=NOW)
                updates = enrich(lead)
                self.assertEqual(calls[-1], expected)
                self.assertEqual(updates["email_source_url"], expected)


# ------------------------------------------------------------------ S8 +tag aliases on the suppression side
class S8PlusTagSuppression(Tmp):
    def leads(self):
        return [base.lead(email=e, website="https://x.example") for e in
                ("boss@x.example", "boss+new@x.example", "boss+old@x.example")]

    def test_loaded_plus_tag_opt_out_covers_base_and_other_tags(self):
        path = self.tmp / "suppression.txt"
        ob.add_suppression(path, "Boss+Old@X.example")
        suppressed = ob.load_suppression(path)
        for lead in self.leads():
            with self.subTest(email=lead["email"]):
                self.assertTrue(ob.is_suppressed({"to": lead["email"]}, suppressed))

    def test_hand_built_set_with_plus_tag_key_also_covers_base(self):
        suppressed = {"mail:boss+old@x.example"}
        for email in ("boss@x.example", "boss+new@x.example"):
            with self.subTest(email=email):
                self.assertTrue(ob.is_suppressed({"to": email}, suppressed))

    def test_plus_tag_opt_out_blocks_check_send(self):
        lead = base.drafted("Kedai Boss", 60, "boss@bossco.example")
        batch = ob.build_batch([lead], DATE, cap=10)
        approval = ob.approve(batch, [batch["items"][0]["lead_id"]], SENDER, NOW)
        got = ob.check_send(approval, dict(batch["items"][0]), SENDER, {"mail:boss+old@bossco.example"}, [], DATE)
        self.assertEqual(got, (False, "suppressed"))

    def test_other_local_parts_are_not_covered(self):
        suppressed = {"mail:boss+old@x.example"}
        self.assertFalse(ob.is_suppressed({"to": "bossy@x.example"}, suppressed))
        self.assertFalse(ob.is_suppressed({"to": "boss@y.example"}, suppressed))


if __name__ == "__main__":
    unittest.main()
