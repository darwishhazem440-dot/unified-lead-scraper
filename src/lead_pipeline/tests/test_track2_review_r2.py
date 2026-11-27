"""Frozen regression for Codex Sol review trackb-leads-r2: DoH HTTPException fail-open (2026-11-18).

Write-free tests (no tempfile writes) verifying that HTTP transport exceptions such as
http.client.IncompleteRead and BadStatusLine raised while querying DoH MX records are caught cleanly
and retain the verified own-site email instead of aborting local_finder.find_daily.
"""

import http.client
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path

BUILD = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BUILD))
import local_finder  # noqa: E402
import places_source as ps  # noqa: E402

NOW = datetime(2026, 11, 18, 10, 0, tzinfo=UTC)
CHERAS = ps.Area("Cheras", 3.0790, 101.7330, 6000)


class MxHttpExceptionFailOpenTests(unittest.TestCase):
    def test_live_check_mx_normalizes_http_exception_to_oserror(self):
        for exc in (http.client.IncompleteRead(b'{"Status":0', 10), http.client.BadStatusLine("HTTP/")):
            with self.subTest(exc=type(exc).__name__):
                with self.assertRaises(OSError):
                    local_finder.live_check_mx("clinic.example", get_json=lambda _u: (_ for _ in ()).throw(exc))

    def test_find_daily_retains_email_when_mx_raises_http_exception(self):
        pages = {
            "https://clinic.example/": '<meta name="viewport"><p>hello@clinic.example</p>',
        }

        def fetch(url):
            if url in pages:
                return {"status": 200, "final_url": url, "body": pages[url], "headers": {}, "seconds": 0.1}
            raise OSError(f"missing: {url}")

        raw = {
            "company": "Klinik Gigi Tested",
            "source": "maps-cdp",
            "source_url": "https://maps.google.com/?cid=901",
            "website": "https://clinic.example/",
            "phone": "03-9100 9090",
            "rating": 3.8,
            "review_count": 15,
            "place_id": "ChIJhttp01",
        }
        report = local_finder.find_daily(
            niches=["dental"],
            areas=[CHERAS],
            search=None,
            fetch_page=fetch,
            ledger_path=Path("nonexistent-offered.json"),
            now=NOW,
            suppressed=set(),
            raw_sources={"dental": [raw]},
            commit=False,
            check_mx=lambda _dom: (_ for _ in ()).throw(http.client.IncompleteRead(b"{", 5)),
        )
        top = report["niches"]["dental"]["top"]
        self.assertEqual([item["company"] for item in top], ["Klinik Gigi Tested"])
        self.assertEqual(top[0]["email"], "hello@clinic.example")
        self.assertNotIn("mail: no mx records (cannot receive email)", top[0]["signals"])


if __name__ == "__main__":
    unittest.main()
