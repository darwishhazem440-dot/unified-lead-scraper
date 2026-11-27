"""Regression tests for the three medium findings of the Sol review 2026-11-10-s20-m2-mediums-r2-sol.

Coordinator-written before the fix. Rule for the parser: when hiding cannot be decided, treat the text as hidden.
"""
from pathlib import Path
import sys
import unittest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))

import csv_import as ci  # noqa: E402

SALE = "<p>This domain is for sale</p>"


def row(company, email):
    return {"category": "x", "name": "Fake Person", "title": "Owner", "company": company,
            "employees": "5", "industry": "retail", "primary_email": email}


class HiddenInsideSvg(unittest.TestCase):
    def test_self_closing_hidden_html_inside_foreign_object(self):
        html = "<svg><foreignObject><div hidden/>Roti Mawar</div></foreignObject></svg>" + SALE
        self.assertFalse(ci.match_company_page("Roti Mawar", html))

    def test_self_closing_hidden_element_inside_math(self):
        html = '<math><span style="display:none"/>Roti Mawar</span></math>' + SALE
        self.assertFalse(ci.match_company_page("Roti Mawar", html))

    def test_svg_named_element_inside_a_mathml_text_point_is_html(self):  # Sol cycle 2
        html = '<math><mtext><path style="display:none"/>Roti Mawar</path></mtext></math>' + SALE
        self.assertFalse(ci.match_company_page("Roti Mawar", html))

    def test_escaped_quote_in_a_css_string_does_not_unhide(self):  # Sol cycle 2
        html = '<div style="font-family:\'a\\\'/*\';display:/**/none">Roti Mawar</div>' + SALE
        self.assertFalse(ci.match_company_page("Roti Mawar", html))

    def test_plain_svg_icons_do_not_hide_the_page(self):
        html = '<svg><path d="M0 0"/><circle r="1"/></svg><p>Roti Mawar</p>'
        self.assertTrue(ci.match_company_page("Roti Mawar", html))


class CssStringsAndComments(unittest.TestCase):
    def test_comment_marker_inside_a_quoted_value_does_not_unhide(self):
        for style in ("font-family:'/*';display:none", 'font-family:"/*";visibility:hidden',
                      "content:'*/';display: none", "background:url('a/*b');display:none",
                      "font-family:'x;display:none"):
            with self.subTest(style=style):
                html = f'<div style="{style}">Roti Mawar</div>' + SALE if '"' not in style else \
                    f"<div style='{style}'>Roti Mawar</div>" + SALE
                self.assertFalse(ci.match_company_page("Roti Mawar", html))

    def test_real_comments_are_still_handled(self):
        for style in ("display:/**/none", "visibility: /* c */ hidden"):
            with self.subTest(style=style):
                self.assertFalse(ci.match_company_page("Roti Mawar", f'<div style="{style}">Roti Mawar</div>' + SALE))

    def test_ordinary_visible_styles_still_count(self):
        html = '<div style="font-family:\'Open Sans\';color:red">Roti Mawar</div>'
        self.assertTrue(ci.match_company_page("Roti Mawar", html))


class TrailingLegalSuffixOnly(unittest.TestCase):
    def names(self, *companies):
        raws, _ = ci.convert([row(c, f"p{i}.person@shared.example") for i, c in enumerate(companies)])
        return sorted(r["company"] for r in raws)

    def test_leading_or_internal_legal_words_keep_companies_apart(self):
        self.assertEqual(len(self.names("Limited Resources", "Resources")), 2)
        self.assertEqual(len(self.names("Global Co Solutions", "Global Solutions")), 2)

    def test_trailing_legal_suffix_still_merges(self):
        self.assertEqual(len(self.names("Global Solutions", "Global Solutions Sdn Bhd")), 1)
        self.assertEqual(len(self.names("Global Solutions", "Global Solutions Pte Ltd")), 1)


if __name__ == "__main__":
    unittest.main()
