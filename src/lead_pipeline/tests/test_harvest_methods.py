"""S20 Track A milestone 2: contract tests for the owner's harvester methods, minus the Apollo login.

Coordinator-written and frozen before the build. Sources (read by Flash, spot-checked by the coordinator):
Downloads/learning/tools/client-finder/check_sites.py (homepage health check: FITS), tools/harvester.py
query_mx_doh + classify_mail_provider (public DNS: FITS), .agents/skills/obscura/SKILL.md
(`obscura.exe fetch <url> --dump html` prints rendered HTML to stdout). Refused and not ported: the logged-in
Apollo CDP collectors, first.last@ email guessing, Google Maps scraping (maps-extract.js), Obscura's --stealth
anti-detection mode and its CDP/MCP servers. new_licenses.py only queries US Socrata portals, so it is not ported.
Changes from the owner's code on purpose: an honest User-Agent instead of a Chrome string, no fetch with
certificate checks turned off, homepage only, every URL and redirect checked by the caller's check_url.
Run: python -I build/tests/test_harvest_methods.py
"""
import contextlib
import io
import json
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
BUILD = TESTS.parent
sys.path.insert(0, str(BUILD))
import site_health as sh  # noqa: E402
import mail_dns as md  # noqa: E402
import obscura_fetch as of  # noqa: E402
import scoring  # noqa: E402
import lead_schema as ls  # noqa: E402
import leads_run  # noqa: E402

YEAR = 2026
NOW = datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc)
FILLER = "<p>" + "menu " * 500 + "</p>"  # > 2000 chars


def page(body="", status=200, final_url="https://kedai.example/", headers=None, seconds=0.4):
    return {"status": status, "final_url": final_url, "headers": dict(headers or {}), "body": body,
            "seconds": seconds}


GOOD = page('<meta name="viewport" content="width=device-width">' + FILLER + "<footer>© 2025</footer>")


def fake_fetch(table):
    calls = []

    def fetch(url):
        calls.append(url)
        result = table[url]
        if isinstance(result, BaseException):
            raise result
        return result

    return fetch, calls


def cert_error():
    return urllib.error.URLError(ssl.SSLCertVerificationError(
        "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: certificate has expired (_ssl.c:1006)"))


def dns_error():
    return urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed"))


def timeout_error():
    return urllib.error.URLError(socket.timeout("timed out"))


# ------------------------------------------------------------------ site_health: error classifier
class ClassifyError(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(sh.classify_error(cert_error()), ("cert", "certificate has expired"))
        self.assertEqual(sh.classify_error(dns_error()), ("dns", "domain doesn't resolve"))
        self.assertEqual(sh.classify_error(timeout_error()), ("timeout", "timed out"))
        self.assertEqual(sh.classify_error(socket.timeout("timed out")), ("timeout", "timed out"))
        refused = urllib.error.URLError(ConnectionRefusedError(10061, "target machine actively refused it"))
        self.assertEqual(sh.classify_error(refused), ("refused", "connection refused"))
        self.assertEqual(sh.classify_error(ssl.SSLError("wrong version number")), ("ssl", "https handshake failed"))
        kind, msg = sh.classify_error(ValueError("x" * 500))
        self.assertEqual(kind, "other")
        self.assertLessEqual(len(msg), 120)


# ------------------------------------------------------------------ site_health: page assessment
class AssessPage(unittest.TestCase):
    def issues(self, pg):
        return sh.assess_page(pg, YEAR)["issues"]

    def test_good_page_has_no_issues(self):
        self.assertEqual(sh.assess_page(GOOD, YEAR), {"issues": [], "notes": []})

    def test_http_errors(self):
        result = sh.assess_page(page("oops", status=500), YEAR)
        self.assertEqual(result["issues"], ["ERROR"])
        self.assertIn("homepage returns HTTP 500 (server error)", result["notes"])
        self.assertIn("homepage returns HTTP 404", sh.assess_page(page("gone", status=404), YEAR)["notes"])

    def test_error_and_parked_signatures(self):
        wp = sh.assess_page(page("<b>There has been a critical error on this website.</b>"), YEAR)
        self.assertEqual(wp["issues"], ["ERROR"])
        self.assertIn("WordPress critical error", wp["notes"])
        parked = sh.assess_page(page("<h1>This domain is for sale</h1>"), YEAR)
        self.assertEqual(parked["issues"], ["PARKED"])
        self.assertIn("domain for sale", parked["notes"])
        suspended = sh.assess_page(page("Account Suspended"), YEAR)
        self.assertEqual(suspended["issues"], ["PARKED"])

    def test_bot_check_is_blocked_not_an_issue_to_pitch(self):
        self.assertEqual(self.issues(page("<title>Just a moment...</title>", status=403)), ["BLOCKED"])
        self.assertEqual(self.issues(page("Just a moment...", status=200)), [])
        self.assertEqual(self.issues(page("error", status=522)), ["CHECK"])

    def test_dated_rules(self):
        old = sh.assess_page(page('<meta name="viewport">' + FILLER + "Copyright © 2019 Kedai"), YEAR)
        self.assertEqual(old["issues"], ["DATED"])
        self.assertIn("footer still says © 2019", old["notes"])
        recent = sh.assess_page(page('<meta name="viewport">' + FILLER + "© 2023"), YEAR)
        self.assertEqual(recent["issues"], [])  # 2023 > 2026 - 4
        no_vp = sh.assess_page(page(FILLER), YEAR)
        self.assertIn("no mobile viewport tag: likely hard to use on a phone", no_vp["notes"])
        self.assertEqual(sh.assess_page(page("tiny page"), YEAR)["issues"], [])  # short body: no viewport claim
        wp = sh.assess_page(page('<meta name="viewport"><meta name="generator" content="WordPress 5.8.1">' + FILLER),
                            YEAR)
        self.assertIn("runs WordPress 5.8 (released 4+ years ago)", wp["notes"])
        flash = sh.assess_page(page('<meta name="viewport"><embed src="intro.swf">' + FILLER), YEAR)
        self.assertIn("uses Flash (browsers stopped supporting it in 2021)", flash["notes"])
        php = sh.assess_page(page('<meta name="viewport">' + FILLER, headers={"X-Powered-By": "PHP/7.4.3"}), YEAR)
        self.assertIn("server runs PHP 7.4 (no security updates since 2022 or earlier)", php["notes"])
        php8 = sh.assess_page(page('<meta name="viewport">' + FILLER, headers={"x-powered-by": "PHP/8.2.1"}), YEAR)
        self.assertEqual(php8["issues"], [])

    def test_slow(self):
        result = sh.assess_page(dict(GOOD, seconds=7.5), YEAR)
        self.assertEqual(result["issues"], ["SLOW"])
        self.assertIn("homepage took 7.5 s to load", result["notes"])


# ------------------------------------------------------------------ site_health: whole-site check
class CheckSite(unittest.TestCase):
    def test_healthy_site_checks_homepage_and_http_redirect_only(self):
        fetch, calls = fake_fetch({"https://kedai.example/": GOOD,
                                   "http://kedai.example/": dict(GOOD, final_url="https://kedai.example/")})
        result = sh.check_site("https://Kedai.example/menu?x=1", fetch, YEAR)
        self.assertEqual(calls, ["https://kedai.example/", "http://kedai.example/"])
        self.assertEqual((result["host"], result["issues"], result["severity"], result["https"]),
                         ("kedai.example", [], 0, True))

    def test_bad_certificate_uses_plain_http_page_and_never_disables_verification(self):
        plain = page('<meta name="viewport">' + FILLER, final_url="http://kedai.example/")
        fetch, calls = fake_fetch({"https://kedai.example/": cert_error(), "http://kedai.example/": plain})
        result = sh.check_site("kedai.example", fetch, YEAR)
        self.assertEqual(calls, ["https://kedai.example/", "http://kedai.example/"])
        self.assertIn("NOT SECURE", result["issues"])
        self.assertEqual(result["cert_error"], "certificate has expired")
        self.assertEqual(result["severity"], 80)

    def test_bad_certificate_and_no_http_needs_a_human(self):
        fetch, calls = fake_fetch({"https://kedai.example/": cert_error(), "http://kedai.example/": timeout_error()})
        result = sh.check_site("kedai.example", fetch, YEAR)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["issues"], ["NOT SECURE", "CHECK"])

    def test_dns_failure_is_down_after_one_request(self):
        fetch, calls = fake_fetch({"https://gone.example/": dns_error()})
        result = sh.check_site("http://gone.example/about", fetch, YEAR)
        self.assertEqual(calls, ["https://gone.example/"])
        self.assertEqual((result["issues"], result["severity"]), (["DOWN"], 100))

    def test_http_only_site_is_not_secure(self):
        plain = page('<meta name="viewport">' + FILLER, final_url="http://kedai.example/")
        fetch, _ = fake_fetch({"https://kedai.example/": timeout_error(), "http://kedai.example/": plain})
        result = sh.check_site("kedai.example", fetch, YEAR)
        self.assertEqual(result["issues"], ["NOT SECURE"])
        self.assertIn('site only works on http: browsers mark it "Not secure"', result["notes"])

    def test_nothing_loads(self):
        fetch, _ = fake_fetch({"https://kedai.example/": timeout_error(), "http://kedai.example/": timeout_error()})
        result = sh.check_site("kedai.example", fetch, YEAR)
        self.assertEqual((result["issues"], result["severity"]), (["CHECK"], 0))

    def test_parked_and_blocked(self):
        parked = page("This domain is for sale")
        fetch, _ = fake_fetch({"https://p.example/": parked, "http://p.example/": parked})
        self.assertEqual(sh.check_site("p.example", fetch, YEAR)["severity"], 95)
        blocked = page("<title>Attention Required! | Cloudflare</title>", status=403)
        fetch, _ = fake_fetch({"https://b.example/": blocked, "http://b.example/": blocked})
        result = sh.check_site("b.example", fetch, YEAR)
        self.assertEqual((result["issues"], result["severity"]), (["BLOCKED"], 0))

    def test_no_url(self):
        fetch, calls = fake_fetch({})
        self.assertEqual(sh.check_site("", fetch, YEAR)["issues"], ["NO URL"])
        self.assertEqual(sh.check_site(None, fetch, YEAR)["issues"], ["NO URL"])
        self.assertEqual(calls, [])


class HealthSignals(unittest.TestCase):
    def result(self, issues, notes=(), cert=None):
        out = {"host": "k.example", "issues": list(issues), "notes": list(notes)}
        if cert:
            out["cert_error"] = cert
        return out

    def test_mapping(self):
        self.assertEqual(sh.health_signals(self.result([])), [])
        self.assertEqual(sh.health_signals(self.result(["DOWN"])), ["health: domain does not resolve"])
        self.assertEqual(sh.health_signals(self.result(["PARKED"])), ["health: parked or expired page"])
        self.assertEqual(sh.health_signals(self.result(["ERROR"])), ["health: homepage shows an error"])
        self.assertEqual(sh.health_signals(self.result(["NOT SECURE"], cert="expired")),
                         ["health: invalid https certificate"])
        self.assertEqual(sh.health_signals(self.result(["NOT SECURE"])), ["health: not secure in browsers"])
        self.assertEqual(sh.health_signals(self.result(["SLOW"])), ["health: slow homepage"])
        for issue in ("BLOCKED", "CHECK", "NO URL"):
            self.assertEqual(sh.health_signals(self.result([issue])), ["health: check by hand"])

    def test_dated_only_for_software_not_for_footer_or_viewport(self):
        footer = self.result(["DATED"], ["footer still says © 2019", "no mobile viewport tag: likely hard to use"])
        self.assertEqual(sh.health_signals(footer), [])  # site_signals already covers these
        software = self.result(["DATED", "SLOW"], ["runs WordPress 5.8 (released 4+ years ago)",
                                                   "homepage took 7.5 s to load"])
        self.assertEqual(sh.health_signals(software), ["health: outdated site software", "health: slow homepage"])


# ------------------------------------------------------------------ site_health: live fetch plumbing
class LiveFetch(unittest.TestCase):
    def test_honest_user_agent(self):
        self.assertTrue(sh.USER_AGENT.startswith("KedaiWebSiteCheck/"))
        self.assertNotIn("Mozilla", sh.USER_AGENT)
        request = sh.make_request("https://kedai.example/")
        self.assertEqual(request.get_header("User-agent"), sh.USER_AGENT)

    def test_every_redirect_target_is_checked(self):
        seen = []

        def check_url(url):
            seen.append(url)
            if "127.0.0.1" in url:
                raise ValueError("non-global address")

        handler = sh.SafeRedirectHandler(check_url)
        self.assertLessEqual(handler.max_redirections, 5)
        req = sh.make_request("http://kedai.example/")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1/admin")
        self.assertEqual(seen, ["http://127.0.0.1/admin"])

    def test_fetch_page_maps_response_and_http_errors(self):
        class Resp:
            status = 200
            headers = {"X-Powered-By": "PHP/8.3"}

            def geturl(self):
                return "https://kedai.example/"

            def read(self, n):
                self.n = n
                return "<p>hi ©</p>".encode("utf-8")

        class Opener:
            def __init__(self, result):
                self.result = result
                self.requests = []

            def open(self, request, timeout=None):
                self.requests.append((request.full_url, timeout))
                if isinstance(self.result, BaseException):
                    raise self.result
                return self.result

        checked = []
        opener = Opener(Resp())
        got = sh.fetch_page("https://kedai.example/", opener=opener, check_url=checked.append)
        self.assertEqual(checked, ["https://kedai.example/"])
        self.assertEqual((got["status"], got["final_url"], got["body"]), (200, "https://kedai.example/", "<p>hi ©</p>"))
        self.assertEqual(got["headers"]["X-Powered-By"], "PHP/8.3")
        self.assertGreaterEqual(got["seconds"], 0)
        self.assertEqual(opener.requests[0][1], 15)
        err = urllib.error.HTTPError("https://kedai.example/", 503, "Service Unavailable", {}, io.BytesIO(b"down"))
        got = sh.fetch_page("https://kedai.example/", opener=Opener(err), check_url=lambda u: None)
        self.assertEqual((got["status"], got["body"]), (503, "down"))

        def refuse(url):
            raise ValueError("private")

        blocked = Opener(Resp())
        with self.assertRaises(ValueError):
            sh.fetch_page("https://kedai.example/", opener=blocked, check_url=refuse)
        self.assertEqual(blocked.requests, [])


# ------------------------------------------------------------------ mail_dns
class MailDns(unittest.TestCase):
    def test_parse_doh_payload(self):
        payload = {"Status": 0, "Answer": [
            {"name": "kedai.example.", "type": 15, "data": "20 alt1.aspmx.l.google.com."},
            {"name": "kedai.example.", "type": 15, "data": "10 ASPMX.L.GOOGLE.COM."},
            {"name": "kedai.example.", "type": 5, "data": "other.example."},
            {"name": "kedai.example.", "type": 15, "data": "garbage"},
        ]}
        self.assertEqual(md.parse_doh_mx(payload), ["aspmx.l.google.com", "alt1.aspmx.l.google.com"])
        self.assertEqual(md.parse_doh_mx({"Status": 3}), [])
        self.assertEqual(md.parse_doh_mx({"Status": 0, "Answer": [{"type": 15, "data": "0 ."}]}), [])
        self.assertEqual(md.parse_doh_mx("not a dict"), [])

    def test_classify(self):
        self.assertEqual(md.classify_mx([]), "none")
        self.assertEqual(md.classify_mx(["aspmx.l.google.com"]), "google workspace")
        self.assertEqual(md.classify_mx(["kedai-example.mail.protection.outlook.com"]), "microsoft 365")
        self.assertEqual(md.classify_mx(["mx.zoho.com"]), "zoho")
        self.assertEqual(md.classify_mx(["mx0a-001.pphosted.com"]), "proofpoint")
        self.assertEqual(md.classify_mx(["eu-smtp-inbound-1.mimecast.com"]), "mimecast")
        self.assertEqual(md.classify_mx(["mail.notgoogle.com.example"]), "other")
        self.assertEqual(md.classify_mx(["mail.kedai.example"]), "other")

    def test_signal(self):
        self.assertEqual(md.mx_signal([]), "mail: no mx records (cannot receive email)")
        self.assertEqual(md.mx_signal(["aspmx.l.google.com"]), "mail: google workspace")
        self.assertEqual(md.mx_signal(["mail.kedai.example"]), "mail: own or other mail server")

    def test_lookup_builds_a_safe_query(self):
        urls = []

        def get_json(url):
            urls.append(url)
            return {"Status": 0, "Answer": [{"type": 15, "data": "10 mx.zoho.com."}]}

        self.assertEqual(md.lookup_mx("WWW.Kedai.example", get_json), ["mx.zoho.com"])
        self.assertEqual(urls, ["https://dns.google/resolve?name=kedai.example&type=MX"])
        for bad in ("", "facebook.com", "kedai.example&type=TXT", "http://127.0.0.1", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                md.lookup_mx(bad, get_json)
        self.assertEqual(len(urls), 1)


# ------------------------------------------------------------------ obscura adapter
class Obscura(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="leads m2 obscura "))
        self.exe = self.tmp / "obscura.exe"
        self.exe.write_bytes(b"MZ fake")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def runner(self, returncode=0, stdout=b"", stderr=b"", exc=None):
        calls = []

        def run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if exc is not None:
                raise exc
            return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

        return run, calls

    def test_command_is_fetch_dump_html_without_stealth(self):
        cmd = of.build_command(self.exe, "https://kedai.example")
        self.assertEqual(cmd, [str(self.exe), "fetch", "https://kedai.example", "--dump", "html"])
        self.assertNotIn("--stealth", cmd)
        for bad in ("file:///C:/x", "-e alert(1)", "javascript:alert(1)", "kedai.example", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                of.build_command(self.exe, bad)

    def test_fetch_runs_without_shell_and_returns_html(self):
        run, calls = self.runner(stdout=b"[info] starting\n<html><a href='mailto:hi@kedai.example'>x</a></html>")
        checked = []
        fetch = of.make_obscura_fetch(self.exe, check_url=checked.append, run=run, timeout=30)
        html = fetch("https://kedai.example")
        self.assertEqual(html, "<html><a href='mailto:hi@kedai.example'>x</a></html>")
        self.assertEqual(checked, ["https://kedai.example"])
        cmd, kwargs = calls[0]
        self.assertEqual(cmd, [str(self.exe), "fetch", "https://kedai.example", "--dump", "html"])
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(kwargs.get("timeout"), 30)
        self.assertIs(kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertTrue(kwargs.get("capture_output"))

    def test_failures_become_oserror(self):
        cases = ((dict(returncode=3, stderr=b"boom " * 200), "obscura exited 3"),
                 (dict(exc=subprocess.TimeoutExpired("obscura", 30)), "obscura timed out"),
                 (dict(stdout=b"   \n"), "obscura returned no html"))
        for kwargs, message in cases:
            with self.subTest(message=message):
                run, _ = self.runner(**kwargs)
                with self.assertRaises(OSError) as caught:
                    of.make_obscura_fetch(self.exe, run=run)("https://kedai.example")
                self.assertIn(message, str(caught.exception))
                self.assertLess(len(str(caught.exception)), 400)

    def test_blocked_url_never_runs_the_exe(self):
        run, calls = self.runner(stdout=b"<html></html>")

        def check_url(url):
            raise ValueError("non-global address")

        with self.assertRaises(ValueError):
            of.make_obscura_fetch(self.exe, check_url=check_url, run=run)("https://kedai.example")
        self.assertEqual(calls, [])

    def test_output_is_capped_and_decoded_safely(self):
        run, _ = self.runner(stdout=b"<p>" + b"\xff" * 10 + b"x" * 400_000)
        html = of.make_obscura_fetch(self.exe, run=run, max_chars=1000)("https://kedai.example")
        self.assertEqual(len(html), 1000)
        self.assertTrue(html.startswith("<p>"))

    def test_missing_exe_is_rejected_at_setup(self):
        with self.assertRaises(FileNotFoundError):
            of.make_obscura_fetch(self.tmp / "nope.exe")


# ------------------------------------------------------------------ scoring rules for the new signals
class HealthScoring(unittest.TestCase):
    def lead(self, *signals):
        return ls.make_lead({"company": "Kedai", "source": "fixture", "source_url": "https://d.example/x",
                             "website": "https://kedai.example", "signals": list(signals)}, now=NOW)

    def test_points_and_reasons(self):
        expected = {
            "health: domain does not resolve": "+20 website domain does not load (expired or misconfigured)",
            "health: parked or expired page": "+20 website shows a parked or expired page",
            "health: homepage shows an error": "+25 homepage shows an error to visitors",
            "health: invalid https certificate": "+15 browsers show a security warning (bad https certificate)",
            "health: outdated site software": "+10 site runs outdated software",
            "health: slow homepage": "+10 homepage is slow to load",
        }
        base_score, _ = scoring.score_lead(self.lead())
        for signal, reason in expected.items():
            with self.subTest(signal=signal):
                score, reasons = scoring.score_lead(self.lead(signal))
                self.assertIn(reason, reasons)
                self.assertEqual(score - base_score, int(reason.split()[0]))

    def test_check_by_hand_and_mail_signals_score_nothing(self):
        base = scoring.score_lead(self.lead())
        self.assertEqual(scoring.score_lead(self.lead("health: check by hand", "mail: google workspace",
                                                      "mail: no mx records (cannot receive email)")), base)


# ------------------------------------------------------------------ leads_run wiring
class LeadsRunWiring(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="leads m2 wiring "))
        self.fixture = self.tmp / "leads.json"
        self.fixture.write_text(json.dumps([{"company": "Kedai Parked", "source": "fixture",
                                             "source_url": "https://directory.example/x",
                                             "website": "https://kedai.example"}]), encoding="utf-8")
        self.exe = self.tmp / "obscura.exe"
        self.exe.write_bytes(b"MZ fake")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = leads_run.main(["--root", str(self.tmp / "root"), "--fixture", str(self.fixture),
                                   "--date", "2026-11-10", *args])
        return code, out.getvalue()

    def stored(self):
        return json.loads((self.tmp / "root" / "leads.json").read_text(encoding="utf-8"))["leads"]["dom:kedai.example"]

    def test_obscura_enrichment(self):
        html = '<meta name="viewport"><a href="mailto:hi@kedai.example">x</a>'
        seen = {}

        def fake_make(exe, check_url=None, **kwargs):
            seen["exe"], seen["check_url"] = Path(exe), check_url
            return lambda url: html

        # Amended 2026-11-10 (Sol final review, high): --obscura is refused until the renderer can
        # SSRF-check redirects and subresources; the adapter module itself stays tested above.
        with mock.patch.object(of, "make_obscura_fetch", side_effect=fake_make), \
                self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.main("--obscura", str(self.exe))
        self.assertEqual(seen, {})

    def test_obscura_conflicts_with_other_enrichment_modes(self):
        for extra in (["--live-enrich"], ["--pages", str(self.fixture)]):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.main("--obscura", str(self.exe), *extra)

    def test_health_adds_site_and_mail_signals(self):
        parked = page("This domain is for sale")
        fetch, calls = fake_fetch({"https://kedai.example/": parked, "http://kedai.example/": parked})

        def fake_live_fetch(check_url):
            self.assertIs(check_url, leads_run.check_public_url)
            return fetch

        def get_json(url):
            return {"Status": 0, "Answer": [{"type": 15, "data": "1 aspmx.l.google.com."}]}

        with mock.patch.object(sh, "make_live_fetch", side_effect=fake_live_fetch), \
                mock.patch.object(md, "default_get_json", side_effect=get_json), \
                mock.patch.object(leads_run.hiredly_leads, "default_fetch", return_value=lambda url: parked["body"]), \
                mock.patch.object(leads_run, "check_public_url", return_value=None):
            code, out = self.main("--live-enrich", "--health")
        self.assertEqual(code, 0, out)
        signals = self.stored()["signals"]
        self.assertIn("health: parked or expired page", signals)
        self.assertIn("mail: google workspace", signals)
        self.assertIn("+20 website shows a parked or expired page", self.stored()["reasons"])
        self.assertEqual(calls, ["https://kedai.example/", "http://kedai.example/"])

    def test_health_needs_a_live_mode(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.main("--health")


if __name__ == "__main__":
    unittest.main()
