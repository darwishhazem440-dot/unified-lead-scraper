"""Importer for harvester CSV exports keeping only company-level facts."""

import csv
from html.parser import HTMLParser
from pathlib import Path
import re

from lead_schema import clean_text, is_shared_host, normalize_domain

PERSONAL_COLUMNS = (
    "name",
    "title",
    "linkedin_url",
    "primary_email",
    "email_status",
    "confidence_score",
    "mail_provider",
    "primary_mx",
    "outreach_channel",
)

FREE_MAIL_DOMAINS = (
    "gmail.com",
    "googlemail.com",
    "yahoo.com",
    "yahoo.com.my",
    "ymail.com",
    "hotmail.com",
    "outlook.com",
    "live.com",
    "icloud.com",
    "me.com",
    "aol.com",
    "proton.me",
    "protonmail.com",
)

DEFAULT_MAX_EMPLOYEES: int | None = None
DEFAULT_SOURCE = "csv-import"
DEFAULT_SOURCE_URL = "https://app.apollo.io/"
GENERIC_WORDS = frozenset({
    "the", "and", "of", "sdn", "bhd", "berhad", "plc", "pte", "ltd", "limited",
    "inc", "llc", "co", "company", "corp", "corporation", "group", "holdings",
    "holding", "solutions", "solution", "technologies", "technology", "systems",
    "services", "consulting", "international", "global", "asia", "malaysia",
    "enterprise", "enterprises", "industries", "resources", "management", "partners",
    "associates", "trading", "kedai", "kafe", "klinik", "bengkel", "restoran",
    "syarikat", "perniagaan", "http", "https", "www", "com",
})

_PERSONAL_SET = frozenset(PERSONAL_COLUMNS)
_FREE_MAIL_SET = frozenset(FREE_MAIL_DOMAINS)
_STRIP_NUM_RE = re.compile(r"[\s,]+")
_CSS_COMMENT_RE = re.compile(r"/\*.*?(?:\*/|\Z)", re.S)
LEGAL_SUFFIXES = frozenset({
    "sdn", "bhd", "berhad", "plc", "pte", "ltd", "limited",
    "inc", "llc", "co", "corp", "corporation", "llp",
})
_VOID_ELEMENTS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
# Inside these SVG/MathML elements the content is parsed as HTML again.
_HTML_INTEGRATION_POINTS = frozenset({
    "foreignobject", "annotation-xml", "desc", "title", "mtext", "mi", "mo", "mn", "ms",
})
_SVG_EMPTY_ELEMENTS = frozenset({
    "path", "circle", "rect", "line", "ellipse", "polygon", "polyline", "use", "stop", "image",
    "animate", "animatetransform", "animatemotion", "set", "mpath",
})


def _is_hidden_element(attrs) -> bool:
    for name, val in attrs:
        name_lower = name.lower() if isinstance(name, str) else ""
        if name_lower in ("hidden", "inert"):
            return True
        if name_lower == "aria-hidden":
            if isinstance(val, str) and val.strip().lower() == "true":
                return True
        if name_lower == "style" and isinstance(val, str):
            # Quoted CSS strings can contain comment markers and comments can split a declaration, so
            # the style is read three ways; a hit in any reading counts as hidden (fail closed).
            raw = val.lower()
            # A style with a quote, a backslash or a comment marker cannot be read reliably without a
            # real CSS parser: if it mentions the hiding words at all, treat it as hidden.
            if any(mark in raw for mark in ("'", '"', "\\", "/*")) and (
                    ("display" in raw and "none" in raw) or ("visibility" in raw and "hidden" in raw)):
                return True
            no_strings = re.sub(r"'[^']*'|\"[^\"]*\"", "", raw)
            for reading in (raw, _CSS_COMMENT_RE.sub("", raw), _CSS_COMMENT_RE.sub("", no_strings)):
                style_no_ws = "".join(reading.split())
                if "display:none" in style_no_ws or "visibility:hidden" in style_no_ws:
                    return True
    return False


def parse_employees(value) -> int | None:
    """Parse an employee count or range upper bound, or return None."""
    if not isinstance(value, str):
        return None
    cleaned = _STRIP_NUM_RE.sub("", value)
    if cleaned.endswith("+"):
        cleaned = cleaned[:-1]
    if not cleaned:
        return None
    if "-" in cleaned:
        parts = cleaned.split("-")
        if len(parts) == 2 and all(p.isdigit() and p.isascii() for p in parts):
            return int(parts[1])
        return None
    if cleaned.isdigit() and cleaned.isascii():
        return int(cleaned)
    return None


def read_rows(path) -> list[dict]:
    """Read CSV rows with stripped lowercased headers and stripped string values."""
    file_path = Path(path)
    with open(file_path, "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"{file_path.name}: missing required 'company' column")
        headers = [
            h.strip().lower() if isinstance(h, str) else ""
            for h in reader.fieldnames
        ]
        if "company" not in headers:
            raise ValueError(f"{file_path.name}: missing required 'company' column")

        rows: list[dict] = []
        for raw_row in reader:
            row: dict[str, str] = {}
            for key, val in raw_row.items():
                if not isinstance(key, str):
                    continue
                norm_key = key.strip().lower()
                if not norm_key:
                    continue
                row[norm_key] = val.strip() if isinstance(val, str) else ""
            rows.append(row)
    return rows


def _extract_company_domain(raw_email: str) -> str | None:
    if not raw_email or "@" not in raw_email:
        return None
    after_at = raw_email.rsplit("@", 1)[-1]
    domain = normalize_domain(after_at)
    if domain is None or is_shared_host(domain) or domain in _FREE_MAIL_SET:
        return None
    return domain


def convert(
    rows,
    *,
    source: str = DEFAULT_SOURCE,
    source_url: str = DEFAULT_SOURCE_URL,
    max_employees: int | None = DEFAULT_MAX_EMPLOYEES,
) -> tuple[list[dict], dict]:
    """Convert raw CSV rows into deduplicated company-level raw leads and an audit report."""
    total_rows = 0
    skipped: dict[str, int] = {}
    merged_rows = 0
    guessed_emails_dropped = 0
    claimed_verified_ignored = 0
    personal_fields_seen: set[str] = set()
    groups: dict[str, dict] = {}

    for row in rows:
        if not isinstance(row, dict):
            continue
        total_rows += 1

        for key in row.keys():
            if isinstance(key, str):
                norm_key = key.strip().lower()
                if norm_key in _PERSONAL_SET:
                    personal_fields_seen.add(norm_key)

        raw_email = clean_text(row.get("primary_email") or row.get("email") or "")
        if raw_email:
            guessed_emails_dropped += 1

        email_status = str(row.get("email_status") or "")
        if "verified" in email_status.lower():
            claimed_verified_ignored += 1

        company = clean_text(row.get("company") or "")[:200].rstrip()
        if not company:
            skipped["no company"] = skipped.get("no company", 0) + 1
            continue

        raw_employees = row.get("employees") or ""
        size = parse_employees(raw_employees)
        if max_employees is not None and size is not None and size > max_employees:
            skipped["over max employees"] = skipped.get("over max employees", 0) + 1
            continue

        domain = _extract_company_domain(raw_email)
        if domain is not None:
            # Same domain + same name after dropping generic words (Sdn Bhd, Kedai, ...) is one company;
            # if all words are generic, still drop legal suffixes so "Global Solutions" merges with "Global Solutions Sdn Bhd".
            words = "".join(ch if ch.isalnum() else " " for ch in company.lower()).split()
            core_words = [w for w in words if w not in GENERIC_WORDS]
            if not core_words:
                # Only trailing legal suffixes are dropped: "Limited Resources" is not "Resources".
                core_words = list(words)
                while core_words and core_words[-1] in LEGAL_SUFFIXES:
                    core_words.pop()
            if not core_words:
                core_words = words
            core = " ".join(core_words)
            group_key = f"dom:{domain}:{core}"
        else:
            group_key = f"name:{company.casefold()}"
        category = clean_text(row.get("category") or "")

        if group_key not in groups:
            industry_clean = clean_text(row.get("industry") or "")
            industry = industry_clean if industry_clean else None
            employees_clean = clean_text(raw_employees)
            location_clean = clean_text(row.get("location") or "")
            categories = [category] if category else []
            groups[group_key] = {
                "company": company,
                "domain": domain,
                "industry": industry,
                "employees": employees_clean,
                "location": location_clean,
                "contacts": 1,
                "categories": categories,
            }
        else:
            merged_rows += 1
            group = groups[group_key]
            group["contacts"] += 1
            if category and category not in group["categories"] and len(group["categories"]) < 3:
                group["categories"].append(category)

    raws: list[dict] = []
    no_domain = 0
    unverified_domains = 0
    for group in groups.values():
        if group["domain"] is None:
            no_domain += 1
        else:
            unverified_domains += 1
        signals: list[str] = []
        if group["employees"]:
            signals.append(f"employees: {group['employees']}")
        if group["location"]:
            signals.append(f"location: {group['location']}")
        if group["domain"]:
            signals.append(f"import domain (unverified): {group['domain']}")
        signals.append(f"import contacts: {group['contacts']}")
        for cat in group["categories"]:
            signals.append(f"import category: {cat}")

        raws.append({
            "company": group["company"],
            "source": source,
            "source_url": source_url,
            "website": None,
            "industry": group["industry"],
            "signals": signals,
        })

    report = {
        "rows": total_rows,
        "leads": len(raws),
        "skipped": skipped,
        "merged_rows": merged_rows,
        "no_domain": no_domain,
        "unverified_domains": unverified_domains,
        "guessed_emails_dropped": guessed_emails_dropped,
        "claimed_verified_ignored": claimed_verified_ignored,
        "personal_fields_dropped": sorted(personal_fields_seen),
    }
    return raws, report


def distinctive_tokens(company) -> list[str]:
    """Return up to two meaningful alphanumeric words from a company name."""
    if not isinstance(company, str):
        return []
    words = "".join(ch if ch.isalnum() else " " for ch in company.lower()).split()
    return [word for word in words if len(word) >= 3 and not word.isdigit()
            and word not in GENERIC_WORDS][:2]


class _VisibleTextParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self._stack: list[tuple[str, bool]] = []
        self._fail_closed = False
        self.chunks = []

    def handle_starttag(self, tag, attrs):
        tag_lower = tag.lower()
        if tag_lower in _VOID_ELEMENTS:
            return
        parent_hidden = self._stack[-1][1] if self._stack else False
        is_hidden = parent_hidden or (tag_lower in ("script", "style")) or _is_hidden_element(attrs)
        self._stack.append((tag_lower, is_hidden))

    def handle_endtag(self, tag):
        tag_lower = tag.lower()
        if tag_lower in _VOID_ELEMENTS:
            return
        match_idx = None
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == tag_lower:
                match_idx = idx
                break
        if match_idx is None:
            return
        if any(hidden for _, hidden in self._stack[match_idx + 1:]) and not self._stack[match_idx][1]:
            self._fail_closed = True
        del self._stack[match_idx:]

    def handle_startendtag(self, tag, attrs):
        tag_lower = tag.lower()
        if tag_lower in _VOID_ELEMENTS:
            return
        names = [t for t, _ in self._stack]
        in_foreign = any(t in ("svg", "math") for t in names)
        in_html_island = any(t in _HTML_INTEGRATION_POINTS for t in names)
        if tag_lower not in ("svg", "math") and in_foreign and not in_html_island and (
                tag_lower in _SVG_EMPTY_ELEMENTS or not _is_hidden_element(attrs)):
            # A self-closing SVG/MathML element (path, circle, ...) really is empty. Inside foreignObject,
            # or for a hidden non-SVG name such as div or span, the element is HTML and "/>" does not
            # close it, so it falls through and is treated as an open tag.
            return
        self.handle_starttag(tag, attrs)

    def handle_data(self, data):
        if self._fail_closed:
            return
        if self._stack and self._stack[-1][1]:
            return
        in_title = any(t == "title" for t, _ in self._stack)
        in_head = any(t == "head" for t, _ in self._stack)
        if in_title or not in_head:
            self.chunks.append(data)


def match_company_page(company, html) -> bool:
    """Check whether the visible page text contains every distinctive company token."""
    tokens = distinctive_tokens(company)
    if not isinstance(html, str) or not tokens:
        return False
    parser = _VisibleTextParser()
    parser.feed(html[:300_000])
    parser.close()
    raw_text = " ".join(parser.chunks).lower()
    words = "".join(ch if ch.isalnum() else " " for ch in raw_text).split()
    word_set = set(words)
    joined = "".join(tokens)
    return all(token in word_set or joined in word_set for token in tokens)


def make_domain_check_enricher(fetch, year, site_enricher):
    """Verify an imported domain against its homepage before enriching it."""
    import pipeline

    def enrich(lead):
        if lead.get("website"):
            return site_enricher(lead)
        prefix = "import domain (unverified): "
        signal = next((s for s in lead.get("signals", [])
                       if isinstance(s, str) and s.startswith(prefix)), None)
        domain = normalize_domain(signal[len(prefix):]) if signal is not None else None
        if not domain or is_shared_host(domain):
            return {}
        url = "https://" + domain
        html = fetch(url)
        if not match_company_page(lead.get("company"), html):
            return {"signals": [f"import domain not confirmed: {domain}"]}
        confirmed = dict(lead, website=url, domain=domain)
        updates = pipeline.make_site_enricher(lambda _url: html, year)(confirmed)
        updates["website"] = url
        updates["signals"] = [f"import domain confirmed on homepage: {domain}"] + updates.get("signals", [])
        return updates

    return enrich


def import_files(paths, **kwargs) -> tuple[list[dict], dict]:
    """Read multiple CSV files in order and convert all rows together."""
    file_list = list(paths)
    all_rows: list[dict] = []
    for path in file_list:
        all_rows.extend(read_rows(path))
    raws, report = convert(all_rows, **kwargs)
    report["files"] = [Path(p).name for p in file_list]
    return raws, report
