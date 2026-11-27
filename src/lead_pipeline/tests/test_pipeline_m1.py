"""S20 Track A milestone 1, A1 contract tests (coordinator-written before the build, frozen).

Builds three modules in build/:
  lead_schema.py  one shared lead record: normalisers, make_lead, dedupe keys, safe file names
  scoring.py      rule-based score where every point carries a written reason
  pipeline.py     LeadStore + run_pipeline (collect -> enrich -> score -> draft) with resume after partial
                  failure, site_signals / make_site_enricher, export_csv (formula-escaped via csv_dedupe)
Reuses runner_core.py (lock, atomic JSON, quarantine, run folder, isolated sources, exit codes) and
csv_dedupe.escape_cell. No test touches the network: every fetch is injected.
Run: python -I build/tests/test_pipeline_m1.py
"""
import csv
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import runner_core as rc  # noqa: E402
import lead_schema as ls  # noqa: E402
import scoring  # noqa: E402
import pipeline as pl  # noqa: E402

NOW = datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc)


def raw(company, **extra):
    base = {"company": company, "source": "fixture", "source_url": "https://directory.example/" +
            company.lower().replace(" ", "-")}
    base.update(extra)
    return base


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="leads m1 "))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ------------------------------------------------------------------ lead_schema
class Normalisers(unittest.TestCase):
    def test_domain(self):
        cases = {
            "Example.com": "example.com",
            "https://www.Example.com/path?x=1#f": "example.com",
            "http://kedai.example:8080/": "kedai.example",
            "www.kedai-kopi.my.": "kedai-kopi.my",
            "  shop.example  ": "shop.example",
            "mysite.wixsite.com/abc": "mysite.wixsite.com",
            "": None, None: None, "yes": None, "localhost": None, "../etc/passwd": None,
            "a..b.com": None, "javascript:alert(1)": None, "ftp://files.example": None,
            "mailto:info@shop.example": None, "two words.com": None, "-bad.example": None,
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(ls.normalize_domain(value), expected)

    def test_phone_malaysia_only(self):
        cases = {
            "012-345 6789": "+60123456789", "+60 12-345 6789": "+60123456789",
            "60123456789": "+60123456789", "(03) 2345 6789": "+60323456789",
            "0123456789": "+60123456789", "011-2345 6789": "+601123456789",
            "+6012.345.6789": "+60123456789",
            "12345": None, "+65 6123 4567": None, "call us": None, "": None, None: None,
            "0123456789012345": None,
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(ls.normalize_phone(value), expected)

    def test_email(self):
        cases = {
            " Info@Kedai.Example ": "info@kedai.example", "a.b+c@shop.example.my": "a.b+c@shop.example.my",
            "logo@2x.png": None, "no-at.example": None, "a@b": None, "a b@c.example": None,
            "": None, None: None, "x@" + "a" * 250 + ".example": None,
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(ls.normalize_email(value), expected)


class MakeLead(unittest.TestCase):
    def test_minimal_record_has_every_schema_field(self):
        lead = ls.make_lead(raw("Kedai Ali"), now=NOW)
        self.assertEqual(set(lead), set(ls.FIELDS))
        self.assertEqual(lead["stage"], "collected")
        self.assertEqual(lead["schema_version"], ls.SCHEMA_VERSION)
        self.assertEqual((lead["signals"], lead["reasons"], lead["errors"]), ([], [], []))
        self.assertIsNone(lead["score"])
        self.assertIsNone(lead["draft"])
        self.assertEqual(lead["collected_at"], NOW.isoformat())
        self.assertEqual(lead["lead_id"], ls.dedupe_keys(lead)[0])

    def test_unknown_and_personal_fields_are_dropped(self):
        lead = ls.make_lead(raw("Kedai Ali", ic_number="900101-14-5555", home_address="12 Jalan X",
                                owner_personal_mobile="0191234567", owner_birthday="1990-01-01"), now=NOW)
        for key in ("ic_number", "home_address", "owner_personal_mobile", "owner_birthday"):
            self.assertNotIn(key, lead)

    def test_required_fields(self):
        for bad in ({}, {"company": "  ", "source": "s", "source_url": "https://a.example"},
                    {"company": "A", "source": "", "source_url": "https://a.example"},
                    {"company": "A", "source": "s"},
                    {"company": "A", "source": "s", "source_url": "javascript:alert(1)"},
                    {"company": "A", "source": "s", "source_url": "ftp://a.example/x"},
                    {"company": 5, "source": "s", "source_url": "https://a.example"}, "not a dict"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ls.make_lead(bad, now=NOW)

    def test_text_is_cleaned(self):
        lead = ls.make_lead(raw("Kedai\x00  Ali\r\n Sdn\tBhd", industry="  Cafe ",
                                source_url="https://directory.example/kedai-ali"), now=NOW)
        self.assertEqual(lead["company"], "Kedai Ali Sdn Bhd")
        self.assertEqual(lead["industry"], "cafe")

    def test_email_kept_only_with_its_source_page(self):
        no_src = ls.make_lead(raw("A", email="info@a.example"), now=NOW)
        self.assertIsNone(no_src["email"])
        self.assertIsNone(no_src["email_source_url"])
        bad_src = ls.make_lead(raw("A", email="info@a.example", email_source_url="file:///c:/x"), now=NOW)
        self.assertIsNone(bad_src["email"])
        ok = ls.make_lead(raw("A", email="Info@A.example", email_source_url="https://a.example/contact"), now=NOW)
        self.assertEqual((ok["email"], ok["email_source_url"]), ("info@a.example", "https://a.example/contact"))

    def test_website_domain_phone_signals(self):
        lead = ls.make_lead(raw("A", website="https://www.A.example/home", phone="012-345 6789",
                                signals=["hiring: Admin", "hiring: Admin", 7, "site: http only"]), now=NOW)
        self.assertEqual(lead["domain"], "a.example")
        self.assertEqual(lead["phone"], "+60123456789")
        self.assertEqual(lead["signals"], ["hiring: Admin", "site: http only"])
        junk = ls.make_lead(raw("B", website="yes", phone="n/a"), now=NOW)
        self.assertEqual((junk["website"], junk["domain"], junk["phone"]), (None, None, None))

    def test_keeps_given_collected_at(self):
        lead = ls.make_lead(raw("A", collected_at="2026-11-01T00:00:00+00:00"), now=NOW)
        self.assertEqual(lead["collected_at"], "2026-11-01T00:00:00+00:00")


class DedupeKeys(unittest.TestCase):
    def test_keys_in_order(self):
        lead = ls.make_lead(raw("A", website="a.example", phone="0123456789", email="x@a.example",
                                email_source_url="https://a.example"), now=NOW)
        self.assertEqual(ls.dedupe_keys(lead), ["dom:a.example", "tel:+60123456789", "mail:x@a.example"])

    def test_name_key_only_without_other_keys(self):
        lead = ls.make_lead(raw("  Kedai   ALI "), now=NOW)
        self.assertEqual(ls.dedupe_keys(lead), ["name:kedai ali"])

    def test_shared_hosts_are_not_identity(self):
        for site in ("https://www.facebook.com/kedaiali", "m.facebook.com/x", "instagram.com/kedai",
                     "wa.me/60123456789", "linktr.ee/kedai", "maps.google.com/?q=x", "business.site"):
            with self.subTest(site=site):
                lead = ls.make_lead(raw("Kedai Ali", website=site), now=NOW)
                self.assertEqual(ls.dedupe_keys(lead), ["name:kedai ali"])


class SafeName(unittest.TestCase):
    def test_safe_and_distinct(self):
        ids = ["dom:a.example", "tel:+60123456789", "name:kedai ali", "name:../../etc", "dom:a-example",
               "name:con", "name:" + "x" * 300]
        names = [ls.safe_name(i) for i in ids]
        self.assertEqual(len(set(names)), len(names))
        for name in names:
            self.assertRegex(name, r"^[a-z0-9._-]{1,100}$")
            self.assertNotIn("..", name)
            self.assertFalse(name.startswith("."))
        self.assertEqual(ls.safe_name("dom:a.example"), ls.safe_name("dom:a.example"))


# ------------------------------------------------------------------ store
class Store(Tmp):
    def test_dedupe_by_domain_merges_across_sources(self):
        store = pl.LeadStore(self.tmp)
        new, problems = store.add([raw("Kedai Ali", website="http://kedaiali.example", signals=["hiring: Clerk"])], NOW)
        self.assertEqual((len(new), problems), (1, []))
        second = raw("KEDAI ALI SDN BHD", website="https://www.KedaiAli.example/menu", phone="012-345 6789",
                     signals=["site: http only"], source="maps")
        new2, _ = store.add([second], NOW)
        self.assertEqual(new2, [])
        self.assertEqual(len(store.leads), 1)
        lead = store.leads[new[0]]
        self.assertEqual(lead["company"], "Kedai Ali")  # first seen wins for set fields
        self.assertEqual(lead["phone"], "+60123456789")  # empty field filled
        self.assertEqual(lead["signals"], ["hiring: Clerk", "site: http only"])

    def test_dedupe_by_phone_in_any_format(self):
        store = pl.LeadStore(self.tmp)
        new, _ = store.add([raw("Bengkel Jaya", phone="012-345 6789"),
                            raw("Bengkel Jaya Auto", phone="+60 12 345 6789"),
                            raw("Bengkel Jaya", phone="60123456789")], NOW)
        self.assertEqual(len(new), 1)
        self.assertEqual(len(store.leads), 1)

    def test_merge_can_link_a_later_key(self):
        store = pl.LeadStore(self.tmp)
        store.add([raw("A", phone="0123456789")], NOW)
        store.add([raw("A2", phone="0123456789", website="a.example")], NOW)  # merged, gains domain
        new, _ = store.add([raw("A3", website="https://a.example")], NOW)   # matches the merged domain
        self.assertEqual(new, [])
        self.assertEqual(len(store.leads), 1)

    def test_social_pages_do_not_merge_different_businesses(self):
        store = pl.LeadStore(self.tmp)
        new, _ = store.add([raw("Kedai Ali", website="facebook.com/kedaiali"),
                            raw("Salon Mawar", website="facebook.com/salonmawar")], NOW)
        self.assertEqual(len(new), 2)

    def test_invalid_rows_become_problems(self):
        store = pl.LeadStore(self.tmp)
        new, problems = store.add([raw("Good"), {"company": "no url", "source": "x"}, "junk", raw("Good 2")], NOW)
        self.assertEqual(len(new), 2)
        self.assertEqual(len(problems), 2)

    def test_persists_and_quarantines_corrupt_file(self):
        store = pl.LeadStore(self.tmp)
        store.add([raw("A", website="a.example")], NOW)
        store.save()
        again = pl.LeadStore(self.tmp)
        self.assertIn("dom:a.example", again.leads)
        self.assertIsNone(again.problem)
        (self.tmp / "leads.json").write_text("{broken", encoding="utf-8")
        broken = pl.LeadStore(self.tmp)
        self.assertEqual(broken.leads, {})
        self.assertIn("quarantined", broken.problem)
        self.assertTrue(list(self.tmp.glob("leads.json.corrupt-*")))


# ------------------------------------------------------------------ pipeline
class Recorder:
    """Callable stage double that records every lead id it sees."""

    def __init__(self, result=None, fail_on=(), exc=RuntimeError):
        self.calls, self.result, self.fail_on, self.exc = [], result, set(fail_on), exc

    def __call__(self, lead):
        self.calls.append(lead["lead_id"])
        if lead["lead_id"] in self.fail_on:
            raise self.exc("boom " + lead["lead_id"])
        return self.result(lead) if callable(self.result) else (self.result if self.result is not None else {})


def five():
    return [raw("A", website="a.example"), raw("B", website="b.example"), raw("C", website="c.example"),
            raw("D", phone="0123456789"), raw("E")]


def fake_draft(lead):
    return {"status": "drafted", "to": "x@" + (lead["domain"] or "none.example")}


class Pipeline(Tmp):
    def run_pl(self, collectors, enrich=None, score=None, draft=fake_draft):
        return pl.run_pipeline(self.tmp, collectors, enrich=enrich, score=score or scoring.score_lead,
                               draft=draft, now=NOW)

    def stages(self):
        return {k: v["stage"] for k, v in pl.LeadStore(self.tmp).leads.items()}

    def test_full_run_then_rerun_gives_zero_new_and_no_repeat_work(self):
        enrich = Recorder({"signals": ["site: no whatsapp link"]})
        first = self.run_pl({"fixture": five}, enrich=enrich)
        self.assertEqual((first["new"], first["enriched"], first["scored"], first["drafted"]), (5, 5, 5, 5))
        self.assertEqual(first["exit_code"], rc.ExitCode.OK)
        self.assertEqual(first["problems"], [])
        self.assertTrue((Path(first["run_dir"]) / "receipt.json").exists())
        self.assertEqual(set(self.stages().values()), {"drafted"})
        lead = pl.LeadStore(self.tmp).leads["dom:a.example"]
        self.assertEqual(lead["draft"], {"status": "drafted", "to": "x@a.example"})
        self.assertIsInstance(lead["score"], int)
        self.assertTrue(lead["reasons"])
        enrich2 = Recorder({})
        second = self.run_pl({"fixture": five}, enrich=enrich2)
        self.assertEqual((second["new"], second["enriched"], second["scored"], second["drafted"]), (0, 0, 0, 0))
        self.assertEqual(enrich2.calls, [])

    def test_partial_failure_resumes_without_redoing_finished_leads(self):
        bad = Recorder({}, fail_on={"dom:b.example"})
        first = self.run_pl({"fixture": five}, enrich=bad)
        self.assertEqual(first["exit_code"], rc.ExitCode.PARTIAL)
        self.assertEqual(first["drafted"], 4)
        self.assertEqual(len(first["problems"]), 1)
        self.assertEqual(self.stages()["dom:b.example"], "collected")
        self.assertTrue(pl.LeadStore(self.tmp).leads["dom:b.example"]["errors"][0].startswith("enrich:"))
        good = Recorder({})
        second = self.run_pl({"fixture": five}, enrich=good)
        self.assertEqual(good.calls, ["dom:b.example"])
        self.assertEqual((second["new"], second["drafted"], second["exit_code"]), (0, 1, rc.ExitCode.OK))
        self.assertEqual(set(self.stages().values()), {"drafted"})

    def test_crash_mid_run_keeps_progress_and_releases_lock(self):
        crash = Recorder({}, fail_on={"dom:c.example"}, exc=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.run_pl({"fixture": five}, enrich=crash)
        stages = self.stages()
        self.assertEqual(len(stages), 5)
        self.assertNotEqual(stages["dom:a.example"], "collected")
        self.assertNotEqual(stages["dom:b.example"], "collected")
        self.assertEqual(stages["dom:c.example"], "collected")
        good = Recorder({})
        result = self.run_pl({"fixture": five}, enrich=good)  # lock was released
        self.assertNotIn("dom:a.example", good.calls)
        self.assertNotIn("dom:b.example", good.calls)
        self.assertIn("dom:c.example", good.calls)
        self.assertEqual(result["new"], 0)
        self.assertEqual(set(self.stages().values()), {"drafted"})

    def test_score_failure_resumes_at_scoring(self):
        enrich = Recorder({})
        bad_score = Recorder(fail_on={"dom:a.example"})
        bad_score.result = lambda lead: (10, ["+10 test"])
        self.run_pl({"fixture": five}, enrich=enrich, score=bad_score)
        self.assertEqual(self.stages()["dom:a.example"], "enriched")
        enrich2 = Recorder({})
        self.run_pl({"fixture": five}, enrich=enrich2, score=lambda lead: (10, ["+10 test"]))
        self.assertEqual(enrich2.calls, [])
        self.assertEqual(self.stages()["dom:a.example"], "drafted")

    def test_enrich_gives_up_after_three_attempts(self):
        always = Recorder({}, fail_on={"dom:a.example"})
        for _ in range(3):
            self.run_pl({"fixture": five}, enrich=always)
        lead = pl.LeadStore(self.tmp).leads["dom:a.example"]
        self.assertEqual(always.calls.count("dom:a.example"), 3)
        self.assertEqual(lead["stage"], "drafted")
        self.assertIn("site: could not load", lead["signals"])
        self.assertEqual(len([e for e in lead["errors"] if e.startswith("enrich:")]), 3)
        self.run_pl({"fixture": five}, enrich=always)
        self.assertEqual(always.calls.count("dom:a.example"), 3)

    def test_no_draft_stage_stops_at_scored(self):
        result = self.run_pl({"fixture": five}, draft=None)
        self.assertEqual(result["drafted"], 0)
        self.assertEqual(set(self.stages().values()), {"scored"})

    def test_enrich_updates_are_filtered_and_normalised(self):
        def enrich(lead):
            if lead["lead_id"] == "dom:a.example":
                return {"email": "Owner@A.example", "email_source_url": "https://a.example/contact",
                        "phone": "03-2345 6789", "ic_number": "900101-14-5555", "score": 99,
                        "stage": "drafted", "signals": ["site: http only"]}
            if lead["lead_id"] == "dom:b.example":
                return {"email": "x@b.example"}  # no source page: must not be stored
            return {}
        self.run_pl({"fixture": five}, enrich=enrich, draft=None)
        leads = pl.LeadStore(self.tmp).leads
        a = leads["dom:a.example"]
        self.assertEqual((a["email"], a["email_source_url"]), ("owner@a.example", "https://a.example/contact"))
        self.assertEqual(a["phone"], "+60323456789")
        self.assertNotIn("ic_number", a)
        self.assertEqual(a["signals"], ["site: http only"])
        self.assertEqual(a["stage"], "scored")
        self.assertNotEqual(a["score"], 99)
        self.assertIsNone(leads["dom:b.example"]["email"])

    def test_collector_isolation_and_exit_codes(self):
        def broken():
            raise OSError("site down")
        partial = self.run_pl({"fixture": five, "broken": broken})
        self.assertEqual((partial["new"], partial["exit_code"]), (5, rc.ExitCode.PARTIAL))
        self.assertTrue(any(p.startswith("broken:") for p in partial["problems"]))
        failed = pl.run_pipeline(self.tmp / "other", {"broken": broken}, now=NOW)
        self.assertEqual(failed["exit_code"], rc.ExitCode.FAILED)

    def test_lock_busy(self):
        self.tmp.mkdir(exist_ok=True)
        with rc.RunnerLock(self.tmp / ".lock"):
            result = self.run_pl({"fixture": five})
        self.assertEqual(result["exit_code"], rc.ExitCode.BUSY)
        self.assertEqual(result["new"], 0)
        self.assertFalse((self.tmp / "leads.json").exists())


# ------------------------------------------------------------------ scoring
class Scoring(unittest.TestCase):
    def lead(self, **extra):
        return ls.make_lead(raw("A", **extra), now=NOW)

    def check(self, lead, score, reasons):
        got_score, got_reasons = scoring.score_lead(lead)
        self.assertEqual((got_score, got_reasons), (score, reasons))
        self.assertEqual(sum(int(r.split()[0]) for r in got_reasons), got_score)

    def test_no_website_hiring_phone(self):
        self.check(self.lead(phone="0123456789", industry="workshop", signals=["hiring: Admin Clerk", "hiring: Clerk"]),
                   65, ["+30 no website on record", "+15 hiring for manual work: Admin Clerk",
                        "+15 target industry: workshop", "+5 phone number listed"])

    def test_dated_site_with_email(self):
        self.check(self.lead(website="a.example", email="x@a.example", email_source_url="https://a.example",
                             industry="dental",
                             signals=["site: http only", "site: no mobile viewport", "site: no whatsapp link",
                                      "site: old copyright"]),
                   80, ["+15 site does not use https", "+20 site not set up for phones",
                        "+10 no WhatsApp chat link on site", "+10 site looks out of date (old copyright year)",
                        "+15 target industry: dental", "+10 email printed on own site"])

    def test_modern_site_no_contact(self):
        self.check(self.lead(website="a.example", industry="bank"), 0, ["+0 no contact route found"])

    def test_could_not_load_scores_nothing_for_the_site(self):
        self.check(self.lead(website="a.example", signals=["site: could not load"]), 0,
                   ["+0 no contact route found"])

    def test_target_industries_and_clamp(self):
        for industry in scoring.TARGET_INDUSTRIES:
            self.assertEqual(industry, industry.strip().lower())
        self.assertTrue({"clinic", "dental", "cafe", "tuition", "workshop"} <= set(scoring.TARGET_INDUSTRIES))
        lead = self.lead(website="a.example", email="x@a.example", email_source_url="https://a.example",
                         industry="cafe", signals=["site: http only", "site: no mobile viewport",
                                                   "site: no whatsapp link", "site: old copyright",
                                                   "hiring: Clerk"])
        score, _ = scoring.score_lead(lead)
        self.assertEqual(score, 95)
        lead2 = dict(lead, website=None, domain=None)
        self.assertLessEqual(scoring.score_lead(lead2)[0], 100)


# ------------------------------------------------------------------ enrichment
PAGE_OLD = """<html><head><title>Kedai</title></head><body>
<p>Email: <a href="mailto:Info@Kedai.example?subject=hi">write</a> or sales@kedai.example</p>
<img src="logo@2x.png"> &copy; 2019 Kedai</body></html>"""
PAGE_NEW = """<!doctype html><html><head><META content="width=device-width" NAME="viewport"></head>
<body><a href="https://wa.me/60123456789">WhatsApp</a> Copyright 2020 - 2026 Klinik</body></html>"""


class Enrichment(unittest.TestCase):
    def test_old_page(self):
        result = pl.site_signals(PAGE_OLD, "http://kedai.example", year=2026)
        self.assertEqual(result["signals"], ["site: http only", "site: no mobile viewport",
                                             "site: no whatsapp link", "site: old copyright"])
        self.assertEqual(result["emails"], ["info@kedai.example", "sales@kedai.example"])

    def test_modern_page(self):
        result = pl.site_signals(PAGE_NEW, "https://klinik.example", year=2026)
        self.assertEqual(result, {"signals": [], "emails": []})

    def test_other_whatsapp_forms_and_recent_copyright(self):
        page = '<meta name="viewport"><a href="https://api.whatsapp.com/send?phone=60">x</a> (c) 2024'
        self.assertEqual(pl.site_signals(page, "https://x.example", year=2026)["signals"], [])

    def test_enricher_uses_fetch_only_with_a_website(self):
        calls = []

        def fetch(url):
            calls.append(url)
            return PAGE_OLD

        enrich = pl.make_site_enricher(fetch, year=2026)
        self.assertEqual(enrich(ls.make_lead(raw("No Site"), now=NOW)), {})
        self.assertEqual(calls, [])
        updates = enrich(ls.make_lead(raw("Kedai", website="kedai.example"), now=NOW))
        self.assertEqual(calls, ["https://kedai.example"])
        self.assertEqual(updates["email"], "info@kedai.example")
        self.assertEqual(updates["email_source_url"], "https://kedai.example")
        self.assertIn("site: no mobile viewport", updates["signals"])
        self.assertNotIn("site: http only", updates["signals"])  # fetched over https
        enrich(ls.make_lead(raw("Kedai2", website="http://kedai2.example/home"), now=NOW))
        self.assertEqual(calls[-1], "http://kedai2.example")  # M2 Sol S7: homepage only

    def test_enricher_prefers_email_on_own_domain(self):
        page = '<a href="mailto:someone@gmail.example">x</a> contact@kedai.example'
        enrich = pl.make_site_enricher(lambda url: page, year=2026)
        updates = enrich(ls.make_lead(raw("Kedai", website="www.kedai.example"), now=NOW))
        self.assertEqual(updates["email"], "contact@kedai.example")


# ------------------------------------------------------------------ csv export
class ExportCsv(Tmp):
    def test_formula_escaping_and_columns(self):
        leads = [ls.make_lead(raw(name, phone="0123456789"), now=NOW) for name in
                 ("=HYPERLINK(\"http://evil\")", " =1+1", "\uff1d1+1", "@SUM(A1)", "-2+3", "Kedai Ali")]
        leads[-1]["reasons"] = ["+5 phone number listed", "+15 target industry: cafe"]
        out = self.tmp / "leads.csv"
        pl.export_csv(leads, out)
        with out.open(encoding="utf-8-sig", newline="") as handle:  # review 1: BOM for Excel
            rows = list(csv.reader(handle))
        self.assertEqual(rows[0], list(pl.CSV_COLUMNS))
        self.assertEqual(rows[0][:3], ["lead_id", "company", "score"])
        col = rows[0].index("company")
        companies = [r[col] for r in rows[1:]]
        for value in companies[:5]:
            self.assertTrue(value.startswith("'"), value)
        self.assertEqual(companies[5], "Kedai Ali")
        phone_col = rows[0].index("phone")
        self.assertEqual(rows[1][phone_col], "+60123456789")
        reasons_col = rows[0].index("reasons")
        # one escaping rule for every cell: a joined reasons cell starts with "+", so it gets the quote too
        self.assertEqual(rows[6][reasons_col], "'+5 phone number listed; +15 target industry: cafe")
        signals_col = rows[0].index("signals")
        self.assertEqual(rows[6][signals_col], "")

    def test_vendored_csv_dedupe_is_the_reviewed_copy(self):
        import hashlib
        # review 1 (python M6): hash with line endings normalised, so a CRLF checkout passes too
        digest = hashlib.sha256((BUILD / "csv_dedupe.py").read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        # prefix only: a full 64-hex literal trips the review tool's secret scan (Worker Lessons L64)
        self.assertTrue(digest.startswith("047ffd88fa12eb68"), digest)


if __name__ == "__main__":
    unittest.main()
