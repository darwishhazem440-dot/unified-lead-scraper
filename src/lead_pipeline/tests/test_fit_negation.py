"""Law fit words must not count when the site says it does NOT do that work.

Found in the 2026-11-18 live sample: lpplaw.my lists "Personal injury claims" under an
<h3>What We Don’t Do</h3> heading, and the finder offered it medical chronologies.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import site_signals  # noqa: E402

WORDS = ("personal injury", "medical negligence", "tuntutan kecederaan")


def hits(html):
    return site_signals.fit_hits(html, WORDS)


class NegatedSectionTests(unittest.TestCase):
    def test_dont_do_heading_list_is_ignored(self):
        html = ("<h3>What We Do</h3><ul><li>Corporate structuring</li></ul>"
                "<h3>What We Don’t Do</h3><ul><li><span>Personal injury claims</span></li>"
                "<li>Family law</li></ul>")
        self.assertEqual(hits(html), [])

    def test_section_ends_at_next_heading_of_same_level(self):
        html = ("<h3>What we don't do</h3><ul><li>Conveyancing</li></ul>"
                "<h3>Litigation</h3><p>Personal injury claims for road users.</p>")
        self.assertEqual(hits(html), ["personal injury"])

    def test_deeper_heading_inside_negated_section_stays_negated(self):
        html = ("<h2>Areas we do not handle</h2><h4>Injury</h4><p>Personal injury</p>"
                "<h2>Our practice</h2><p>Medical negligence</p>")
        self.assertEqual(hits(html), ["medical negligence"])

    def test_word_in_both_a_negated_and_a_positive_section_counts(self):
        html = ("<h3>What we don't do</h3><p>Personal injury for insurers</p>"
                "<h3>What we do</h3><p>Personal injury for victims</p>")
        self.assertEqual(hits(html), ["personal injury"])


class NegatedSentenceTests(unittest.TestCase):
    def test_we_do_not_handle_sentence_is_ignored(self):
        self.assertEqual(hits("<p>We do not handle personal injury claims.</p>"), [])
        self.assertEqual(hits("<p>Please note we no longer take medical negligence cases.</p>"), [])
        self.assertEqual(hits("<p>Kami tidak mengendalikan tuntutan kecederaan.</p>"), [])

    def test_negation_in_another_sentence_or_block_does_not_spread(self):
        self.assertEqual(hits("<p>We do not do conveyancing. We handle personal injury claims.</p>"),
                         ["personal injury"])
        self.assertEqual(hits("<p>We don't charge upfront fees</p><li>Personal injury</li>"),
                         ["personal injury"])

    def test_plain_positive_page_unchanged(self):
        self.assertEqual(hits("<h2>Practice</h2><p>Personal injury and medical negligence.</p>"),
                         ["personal injury", "medical negligence"])


if __name__ == "__main__":
    unittest.main()
