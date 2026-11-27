"""The "no WhatsApp link" evidence must never be claimed for a site that has WhatsApp.

Found in the 2026-11-18 live sample: pipeline.site_signals reads only the first 300,000 characters, so
large WordPress homepages with the WhatsApp button in the footer were reported as "no whatsapp link"
even though site_signals.page_signals (whole page) saw the link. Widgets that only carry the number in
a script must also count as having WhatsApp.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import local_finder  # noqa: E402
import site_signals  # noqa: E402

PAD = "<p>" + "Our clinic team cares for you. " * 12000 + "</p>"  # about 370,000 characters


def enrich(pages, website="https://klinik.example/"):
    tmp = Path(tempfile.mkdtemp())
    path = tmp / "pages.json"
    path.write_text(json.dumps(pages), encoding="utf-8")
    lead = {"company": "Klinik", "website": website, "domain": "klinik.example", "signals": []}
    local_finder._enrich(lead, local_finder.offline_page_fetch(path), 2026, "dental")
    return lead["signals"]


class PageSignalWhatsAppTests(unittest.TestCase):
    def test_link_far_down_a_large_page_counts(self):
        html = f"<html><body>{PAD}<a href='https://wa.me/60123456789'>Chat</a></body></html>"
        self.assertNotIn(site_signals.NO_WHATSAPP, site_signals.page_signals(html))

    def test_widget_number_in_a_script_counts(self):
        html = "<p>Hi</p><script>window.joinchat_obj={settings:{telephone:'60123456789',whatsapp_web:true}};</script>"
        self.assertNotIn(site_signals.NO_WHATSAPP, site_signals.page_signals(html))

    def test_plain_page_still_reports_no_whatsapp(self):
        self.assertIn(site_signals.NO_WHATSAPP, site_signals.page_signals("<a href='/about'>About</a>"))


class EnrichWhatsAppTests(unittest.TestCase):
    def test_footer_link_past_300k_is_not_reported_missing(self):
        home = ("<html><head><meta name='viewport' content='width=device-width'></head><body>"
                f"<p>hello@klinik.example</p>{PAD}<a href='https://wa.me/60123456789'>WhatsApp</a></body></html>")
        self.assertNotIn(site_signals.NO_WHATSAPP, enrich({"https://klinik.example/": home}))

    def test_missing_whatsapp_reported_once(self):
        home = "<html><body><p>hello@klinik.example</p><a href='/book'>Book now</a></body></html>"
        self.assertEqual(enrich({"https://klinik.example/": home}).count(site_signals.NO_WHATSAPP), 1)

    def test_no_claim_when_homepage_cannot_be_read(self):
        self.assertNotIn(site_signals.NO_WHATSAPP,
                         enrich({"https://klinik.example/": {"status": 503, "body": "<p>down</p>"}}))


if __name__ == "__main__":
    unittest.main()
