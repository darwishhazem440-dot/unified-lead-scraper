"""Contract tests for Track 2 slice S (site reading), written before the build, 2026-11-17.

Modules under test:
- site_email: JSON-LD emails, junk mailboxes skipped, team/staff pages, up to 3 extra pages.
- site_signals (new): page_signals(html) -> ["site: no booking link", "site: no whatsapp link"] as they apply;
  fit_hits(html, words) -> the fit words printed in the page's visible text.
- robots (new): RobotsGuard(fetch_page) obeys robots.txt per host; guarded_fetch(fetch_page, guard, ...)
  refuses disallowed URLs (RobotsBlocked, an OSError) and keeps a minimum interval per host.
No test touches the network.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import robots  # noqa: E402
import site_email  # noqa: E402
import site_signals  # noqa: E402


def page(body, status=200, url=None):
    return {"status": status, "final_url": url, "body": body, "headers": {}, "seconds": 0.1}


def fetcher(pages):
    calls = []

    def fetch(url):
        calls.append(url)
        if url not in pages:
            raise OSError("not found")
        value = pages[url]
        if isinstance(value, dict):
            return {**value, "final_url": value.get("final_url") or url}
        return page(value, url=url)
    return fetch, calls


class SiteEmailUpgradeTests(unittest.TestCase):
    def test_json_ld_email_found_and_cited(self):
        ld = ('<script type="application/ld+json">{"@type":"Dentist","name":"Klinik A",'
              '"email":"mailto:hello@klinika.example"}</script><p>Welcome</p>')
        fetch, _ = fetcher({"https://klinika.example/": ld})
        found = site_email.find_published_email("https://klinika.example/", fetch)
        self.assertEqual(found["email"], "hello@klinika.example")
        self.assertEqual(found["email_source_url"], "https://klinika.example/")

    def test_junk_mailboxes_skipped(self):
        for junk in ("noreply", "no-reply", "donotreply", "careers", "jobs", "hr", "recruitment",
                     "privacy", "dpo", "webmaster", "postmaster", "billing", "abuse"):
            with self.subTest(junk=junk):
                fetch, _ = fetcher({"https://klinikb.example/": f"<p>Write to {junk}@klinikb.example</p>"})
                self.assertIsNone(site_email.find_published_email("https://klinikb.example/", fetch)["email"])

    def test_real_mailbox_chosen_over_junk_on_same_page(self):
        fetch, _ = fetcher({"https://klinikc.example/":
                            "<p>careers@klinikc.example</p><p>enquiry@klinikc.example</p>"})
        self.assertEqual(site_email.find_published_email("https://klinikc.example/", fetch)["email"],
                         "enquiry@klinikc.example")

    def test_team_page_followed_and_three_extra_pages_max(self):
        self.assertEqual(site_email.MAX_EXTRA_PAGES, 3)
        home = ("<a href='/our-team'>Our team</a><a href='/about'>About</a>"
                "<a href='/contact'>Contact</a><a href='/staff'>Staff</a><a href='/location'>Find us</a>")
        fetch, calls = fetcher({
            "https://firmd.example/": home,
            "https://firmd.example/contact": "<p>no address here</p>",
            "https://firmd.example/about": "<p>nothing</p>",
            "https://firmd.example/our-team": "<p>Reach us at office@firmd.example</p>",
        })
        found = site_email.find_published_email("https://firmd.example/", fetch)
        extra = [c for c in calls if c not in ("https://firmd.example/", "http://firmd.example/")]
        self.assertLessEqual(len(extra), 3)
        self.assertEqual(extra[0], "https://firmd.example/contact")  # contact still ranks first
        self.assertEqual(found["email"], "office@firmd.example")
        self.assertEqual(found["email_source_url"], "https://firmd.example/our-team")

    def test_existing_rules_still_hold(self):
        fetch, _ = fetcher({"https://klinike.example/":
                            "<p>Site by webstudio: hi@webstudio.example</p><p>dr.lim@gmail.com</p>"})
        found = site_email.find_published_email("https://klinike.example/", fetch)
        self.assertEqual(found["email"], "dr.lim@gmail.com")
        self.assertIn(site_email.FREE_MAIL_SIGNAL, found["signals"])


class PageSignalTests(unittest.TestCase):
    def test_no_booking_and_no_whatsapp(self):
        sigs = site_signals.page_signals("<a href='/about'>About</a><p>Call 03-1234 5678</p>")
        self.assertEqual(sigs, [site_signals.NO_BOOKING, site_signals.NO_WHATSAPP])
        self.assertEqual(site_signals.NO_BOOKING, "site: no booking link")
        self.assertEqual(site_signals.NO_WHATSAPP, "site: no whatsapp link")

    def test_booking_link_by_text_path_or_host(self):
        for html in ("<a href='/x'>Book an appointment</a>", "<a href='/temujanji'>Klik</a>",
                     "<a href='https://calendly.com/klinik'>Here</a>", "<a href='/reservations'>Tables</a>",
                     "<a href='https://www.fresha.com/a/klinik'>x</a>", "<a href='/tempahan'>Tempah</a>"):
            with self.subTest(html=html):
                self.assertNotIn(site_signals.NO_BOOKING, site_signals.page_signals(html))

    def test_whatsapp_link_forms(self):
        for href in ("https://wa.me/60123456789", "https://api.whatsapp.com/send?phone=6012",
                     "whatsapp://send?phone=6012"):
            with self.subTest(href=href):
                self.assertNotIn(site_signals.NO_WHATSAPP, site_signals.page_signals(f"<a href='{href}'>Chat</a>"))

    def test_words_inside_scripts_do_not_count_as_links(self):
        # Booking words in a script are not a booking link. A WhatsApp number in a script is a chat widget,
        # and claiming "no WhatsApp" to a business that has one is a false statement (2026-11-18 live sample).
        html = "<script>var x='https://wa.me/6012 book now';</script><p>Hello</p>"
        self.assertEqual(site_signals.page_signals(html), [site_signals.NO_BOOKING])

    def test_fit_hits_visible_text_only_in_given_order(self):
        html = ("<style>.personal-injury{}</style><h2>Our practice</h2><p>Running Down claims and "
                "Medical Negligence. Personal injury too.</p><script>'conveyancing'</script>")
        words = ("personal injury", "running down", "medical negligence", "conveyancing")
        self.assertEqual(site_signals.fit_hits(html, words), ["personal injury", "running down", "medical negligence"])
        self.assertEqual(site_signals.fit_hits("<p>Conveyancing only</p>", ("personal injury",)), [])
        self.assertEqual(site_signals.fit_hits("not html at all", ()), [])


class RobotsTests(unittest.TestCase):
    def test_disallowed_path_blocked_allowed_path_fetched(self):
        fetch, calls = fetcher({
            "https://site.example/robots.txt": "User-agent: *\nDisallow: /private\n",
            "https://site.example/contact": "<p>ok</p>",
        })
        guard = robots.RobotsGuard(fetch)
        self.assertTrue(guard.allowed("https://site.example/contact"))
        self.assertFalse(guard.allowed("https://site.example/private/page"))
        self.assertEqual(calls.count("https://site.example/robots.txt"), 1)  # cached per host

    def test_missing_robots_allows_but_server_error_or_network_blocks(self):
        fetch404, _ = fetcher({"https://a.example/robots.txt": page("nope", status=404)})
        self.assertTrue(robots.RobotsGuard(fetch404).allowed("https://a.example/x"))
        fetch500, _ = fetcher({"https://b.example/robots.txt": page("err", status=503)})
        self.assertFalse(robots.RobotsGuard(fetch500).allowed("https://b.example/x"))
        fetch_down, _ = fetcher({})  # OSError on robots.txt
        self.assertFalse(robots.RobotsGuard(fetch_down).allowed("https://c.example/x"))

    def test_our_user_agent_group_is_honoured(self):
        text = f"User-agent: {robots.USER_AGENT_TOKEN}\nDisallow: /\n\nUser-agent: *\nAllow: /\n"
        fetch, _ = fetcher({"https://d.example/robots.txt": text})
        self.assertFalse(robots.RobotsGuard(fetch).allowed("https://d.example/contact"))

    def test_guarded_fetch_refuses_and_paces_per_host(self):
        fetch, calls = fetcher({
            "https://e.example/robots.txt": "User-agent: *\nDisallow: /secret\n",
            "https://e.example/": "<p>home</p>", "https://e.example/contact": "<p>c</p>",
            "https://f.example/robots.txt": page("", status=404), "https://f.example/": "<p>f</p>",
        })
        clock = [100.0]
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        guarded = robots.guarded_fetch(fetch, robots.RobotsGuard(fetch), min_interval=1.0,
                                       clock=lambda: clock[0], sleep=sleep)
        with self.assertRaises(robots.RobotsBlocked):
            guarded("https://e.example/secret")
        self.assertTrue(issubclass(robots.RobotsBlocked, OSError))
        self.assertNotIn("https://e.example/secret", calls)
        guarded("https://e.example/")
        guarded("https://e.example/contact")  # same host straight after: waits
        guarded("https://f.example/")  # other host: no wait
        self.assertEqual(sleeps, [1.0])


if __name__ == "__main__":
    unittest.main()
