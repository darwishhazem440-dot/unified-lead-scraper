"""Import a CSV produced by gosom/google-maps-scraper or the user's maps_cdp collector.

gosom drives a headless browser over the public Google Maps site, which Google's terms restrict; the
user runs it themselves, at low concurrency and without proxies (blueprint amendment, 2026-11-16).
Its `emails` column is dropped on purpose: gosom does not record which page an address came from, so
the finder re-reads the business's own site and keeps only addresses it can cite.
"""

import csv
import math
from pathlib import Path

import lead_schema as ls

SOURCE = "gosom-maps-csv"
TRUSTED_SOURCES = {"maps-cdp"}


def _number(text, kind):
    cleaned = ls.clean_text(text or "").replace(",", "")
    if not cleaned:
        return None
    try:
        value = kind(cleaned)
        return value if isinstance(value, int) or math.isfinite(value) else None
    except ValueError:
        return None


def read_gosom_csv(path, niche: str) -> list[dict]:
    """Return raw leads (make_lead input) for open businesses with a Maps link."""
    rows: list[dict] = []
    with open(Path(path), newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            link = (row.get("link") or "").strip()
            title = ls.clean_text(row.get("title") or "")
            if not title or not ls.is_http_url(link):
                continue
            if "closed" in (row.get("status") or "").lower():
                continue
            rating = _number(row.get("review_rating"), float)
            reviews = _number(row.get("review_count"), int)
            if (rating is None and (row.get("review_rating") or "").strip()) or \
                    (reviews is None and (row.get("review_count") or "").strip()):
                continue  # unreadable numbers would look like "no reviews" and make a false lead
            rows.append({
                "company": title,
                "source": row.get("source") if row.get("source") in TRUSTED_SOURCES else SOURCE,
                "source_url": link,
                "website": row.get("website") or None,
                "phone": row.get("phone") or None,
                "industry": niche,
                "rating": rating,
                "review_count": reviews,
                "place_id": row.get("place_id") or None,
                "signals": [],
            })
    return rows
