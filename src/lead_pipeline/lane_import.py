"""CSV interchange for official search and GitHub source lanes."""

import csv
import os
import tempfile
from datetime import datetime
from pathlib import Path

import lead_schema as ls
import leads_workbook

HEADER = ("company", "website", "phone", "source", "source_url", "collected_at", "query")
TRUSTED_SOURCES = {"brave-search", "google-cse", "linkedin-search", "github-api"}


def write_lane_csv(path, rows):
    """Atomically write the lane's complete results, including an empty header-only run."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="", dir=path.parent,
                                         prefix="." + path.name + ".", suffix=".tmp", delete=False) as handle:
            temp = Path(handle.name)
            writer = csv.DictWriter(handle, fieldnames=HEADER, extrasaction="ignore")
            writer.writeheader()
            writer.writerows({col: leads_workbook._csv_cell(row.get(col)) for col in HEADER} for row in rows)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def read_lane_csv(path, niche):
    """Return trusted, dated raw leads without inventing Google rating evidence."""
    leads = []
    with open(path, encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            row = {col: leads_workbook._stored_cell(row.get(col) or "") for col in HEADER}
            company = ls.clean_text(row.get("company") or "")
            source_url = (row.get("source_url") or "").strip()
            collected_at = (row.get("collected_at") or "").strip()
            website, domain = ls.normalize_website(row.get("website"))
            if not company or row.get("source") not in TRUSTED_SOURCES or not website or not domain:
                continue
            if not ls.is_http_url(source_url):
                continue
            try:
                datetime.fromisoformat(collected_at)
            except ValueError:
                continue
            leads.append({"company": company, "website": website, "phone": row.get("phone") or None,
                          "source": row["source"], "source_url": source_url, "collected_at": collected_at,
                          "industry": niche, "rating": None, "review_count": None, "signals": []})
    return leads
