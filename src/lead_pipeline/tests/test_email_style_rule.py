"""Unit tests for the universal outbound email style rule in outreach.py."""

import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import outreach as ob  # noqa: E402


class EmailStyleRuleTests(unittest.TestCase):
    def test_valid_emails_pass_for_all_contexts(self):
        cases = [
            ("Internship question", "Hi Maya,\n\nSaw your post on backend latency.\n\nCan I share a quick 2-minute benchmark I built?\n\nBest,\nAlex"),
            ("Quick site note", "Hi Ali team,\n\nYour site has no WhatsApp button on mobile.\n\nCan I send a preview?\n\nBest,\nKedaiWeb"),
            ("Coffee chat?", "Hi Farah,\n\nLoved your talk on Malaysian fintech compliance.\n\nOpen to a 10-minute chat this week?\n\nBest,\nAlex"),
        ]
        for subject, body in cases:
            with self.subTest(subject=subject):
                self.assertEqual(ob.validate_email_style(subject, body), [])

    def test_rejects_long_subject_and_fake_prefix(self):
        self.assertIn("subject_too_long:30>=30", ob.validate_email_style("A" * 30, "Short body."))
        self.assertIn("subject_fake_prefix", ob.validate_email_style("Re: quick question", "Short body."))
        self.assertIn("subject_fake_prefix", ob.validate_email_style("Fwd: intro", "Short body."))

    def test_rejects_body_over_100_words_and_formatting_tells(self):
        long_body = " ".join(["word"] * 100)
        self.assertIn("body_too_long:100>=100", ob.validate_email_style("Quick note", long_body))
        self.assertIn("contains_dash", ob.validate_email_style("Quick note", "Hi team — quick note."))
        self.assertIn("contains_dash", ob.validate_email_style("Quick note", "Hi team - quick note."))
        self.assertIn("contains_exclamation", ob.validate_email_style("Quick note", "Hi team!"))
        self.assertIn("contains_list", ob.validate_email_style("Quick note", "Hi team,\n- point one\n- point two"))
        self.assertIn("too_many_questions:2", ob.validate_email_style("Quick note", "Can we talk? Or next week?"))

    def test_rejects_self_intro_openers(self):
        bad_openers = [
            "Hi Ali,\n\nMy name is Alex and I run KedaiWeb.",
            "Hi Ali,\n\nHope you're well. Wanted to share this.",
            "Hi Ali,\n\nJust wanted to introduce myself and our studio.",
        ]
        for body in bad_openers:
            with self.subTest(body=body):
                self.assertIn("self_intro_opener", ob.validate_email_style("Quick note", body))

    def test_render_draft_v2_passes_style_gate(self):
        lead = {
            "lead_id": "L1",
            "company": "Kedai Kopi Ali Sdn Bhd Malaysia",
            "email": "ali@kedaikopiali.example",
            "website": "http://kedaikopiali.example",
            "email_source_url": "https://directory.example/ali",
            "signals": ["site: no mobile viewport"],
        }
        draft = ob.render_draft_v2(lead, privacy_notice_url="https://kedaiweb.example/privacy")
        self.assertEqual(draft["template"], ob.TEMPLATE_V2_VERSION)
        self.assertLess(len(draft["subject"]), 30)
        self.assertLess(len(draft["body"].split()), 100)
        self.assertEqual(ob.validate_email_style(draft["subject"], draft["body"]), [])


if __name__ == "__main__":
    unittest.main()
