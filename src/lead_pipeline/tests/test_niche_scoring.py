"""Unit tests for FirmScope/Raya niche-client scoring signals in scoring.py."""

import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scoring  # noqa: E402


class NicheScoringTests(unittest.TestCase):
    def test_boutique_no_hr_and_social_intent_boost_score(self):
        base_lead = {
            "company": "Klinik Gigi Harmoni",
            "website": "https://harmonidental.example",
            "domain": "harmonidental.example",
            "industry": "dental",
            "email": "hello@harmonidental.example",
            "signals": ["site: no mobile viewport"],
        }
        base_score, _ = scoring.score_lead(base_lead)

        niche_lead = {
            **base_lead,
            "signals": [
                "site: no mobile viewport",
                "signal: boutique_no_hr",
                "social-intent: IG hiring clinic admin with printed email",
            ],
        }
        niche_score, reasons = scoring.score_lead(niche_lead)
        self.assertEqual(niche_score, base_score + 25)
        self.assertIn("+10 small boutique firm (no HR gatekeeper)", reasons)
        self.assertIn("+15 public social intent post: IG hiring clinic admin with printed email", reasons)

    def test_empty_social_intent_is_ignored(self):
        lead = {
            "company": "Studio Satu",
            "website": "https://studiosatu.example",
            "domain": "studiosatu.example",
            "signals": ["social-intent:   "],
        }
        score, reasons = scoring.score_lead(lead)
        self.assertEqual(score, 0)
        self.assertNotIn("+15 public social intent post:", " ".join(reasons))


if __name__ == "__main__":
    unittest.main()
