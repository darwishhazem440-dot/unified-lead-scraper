"""Find an email address printed on a business's own website (homepage plus up to three extra pages).

Rules: never guess or build an address; never follow links to another site; prefer an address on the
business's own domain; a free-mail address (for example gmail.com) printed on the business's own page is
accepted second, with a signal, because many Malaysian clinics publish only that; an address on any other
domain (web designer, directory) is ignored. The page the address was read from is returned as its source.
"""

import json
import re
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import csv_import
import lead_schema as ls
import pipeline

MAX_EXTRA_PAGES = 3
# in priority order: a contact page is fetched before an about page
CONTACT_HINTS = ("contact", "hubungi", "appointment", "temujanji", "booking", "about", "tentang",
                 "location", "lokasi", "find-us", "team", "staff", "doctors", "lawyers", "peguam")
FREE_MAIL = frozenset(csv_import.FREE_MAIL_DOMAINS)
FREE_MAIL_SIGNAL = "email: free-mail address printed on own site"
_JUNK = frozenset(("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster",
                   "webmaster", "abuse", "privacy", "dpo", "careers", "career", "jobs", "hr",
                   "recruitment", "recruit", "billing"))
# words just before an address that say it belongs to someone else (the web designer, host or agency)
_CREDIT_RE = re.compile(r"design|develop|powered by|site by|web by|built by|made by|hosted by|hosting|"
                        r"maintained by|seo|agency|webmaster", re.IGNORECASE)
_JSON_CREDIT_RE = re.compile(r"\b(?:web(?:site)?\s*(?:design\w*|develop\w*)|designer|developer|agency|"
                             r"webmaster|hosting)\b", re.IGNORECASE)


class _LinkParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            self._href = dict(attrs).get("href") or ""
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self._href is not None:
            self.links.append((self._href.strip(), " ".join(self._text)))
            self._href = None


def _on_site(url: str, domain: str) -> bool:
    host = ls.normalize_domain(urlsplit(url).hostname or "")
    return bool(host) and (host == domain or host.endswith("." + domain))


def _page_body(page) -> str | None:
    if not isinstance(page, dict):
        return None
    status = page.get("status")
    body = page.get("body")
    if not isinstance(body, str) or not isinstance(status, int) or status >= 400:
        return None
    return body


def _contact_links(html: str, base_url: str, domain: str) -> list[str]:
    parser = _LinkParser()
    parser.feed(html)
    parser.close()
    found: list[tuple[int, str]] = []
    for href, text in parser.links:
        if not href or href.lower().startswith(("mailto:", "tel:", "javascript:", "#", "data:")):
            continue
        parts = urlsplit(urljoin(base_url, href))
        if parts.scheme.lower() not in ("http", "https"):
            continue
        url = urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))
        if not _on_site(url, domain) or url == base_url or any(url == seen for _, seen in found):
            continue
        haystack = (parts.path + " " + text).lower()
        ranks = [rank for rank, hint in enumerate(CONTACT_HINTS) if hint in haystack]
        if ranks:
            # General location and people pages share priority, with document order as the tie-breaker.
            found.append((min(min(ranks), CONTACT_HINTS.index("location")), url))
    found.sort(key=lambda item: item[0])  # stable: document order within a rank
    return [url for _, url in found[:MAX_EXTRA_PAGES]]


class _JsonLdParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._chunks = None
        self.emails = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and (dict(attrs).get("type") or "").strip().lower() == "application/ld+json":
            self._chunks = []

    def handle_data(self, data):
        if self._chunks is not None:
            self._chunks.append(data)

    def handle_endtag(self, tag):
        if tag != "script" or self._chunks is None:
            return
        try:
            value = json.loads("".join(self._chunks))
        except (ValueError, RecursionError):
            self._chunks = None
            return
        self._chunks = None
        pending = [(value, False)]
        while pending:
            item, credit = pending.pop()
            if isinstance(item, dict):
                name = item.get("name")
                credit = credit or (isinstance(name, str) and bool(_JSON_CREDIT_RE.search(name)))
                for key, value in item.items():
                    if key.lower() == "email" and isinstance(value, str) and not credit:
                        raw = value.strip()
                        if raw.lower().startswith("mailto:"):
                            raw = raw[7:]
                        email = ls.normalize_email(raw)
                        if email:
                            self.emails.append(email)
                    elif isinstance(value, (dict, list)):
                        pending.append((value, credit or key.lower() in ("designer", "developer")))
            elif isinstance(item, list):
                pending.extend((value, credit) for value in reversed(item))


def _emails(body):
    parser = _JsonLdParser()
    parser.feed(body)
    parser.close()
    return parser.emails


def _is_credit(email: str, body: str) -> bool:
    """True when every printing follows a designer, host or agency credit in its block."""
    text = unescape(unquote(body)).lower()
    starts = [match.start() for match in re.finditer(re.escape(email), text)]

    def lead_in(i: int) -> str:
        window = text[max(0, i - 160):i]
        boundaries = list(re.finditer(r"<\s*/?\s*(?:p|div|li|br|td|tr|footer|section|h[1-6])(?=[\s/>])[^>]*>", window))
        if not boundaries:
            return re.sub(r"<[^>]*(?:>|$)", "", window)
        active = []
        for index, boundary in enumerate(boundaries):
            tag = re.match(r"<\s*(/?)\s*([a-z0-9]+)", boundary.group())
            name = tag.group(2)
            if tag.group(1):
                for pos in range(len(active) - 1, -1, -1):
                    if active[pos][0] == name:
                        del active[pos:]
                        break
            elif name != "br" and not boundary.group().rstrip().endswith("/>"):
                active.append((name, index))
        outermost = active[0][1] if active else 0
        closed = {}
        saw_closing = False
        for index in range(len(boundaries) - 1, outermost - 1, -1):
            boundary = boundaries[index]
            end = boundaries[index + 1].start() if index + 1 < len(boundaries) else len(window)
            if not any(closed.values()):
                candidate = re.sub(r"<[^>]*(?:>|$)", "", window[boundary.end():end])
                if candidate.strip():
                    return candidate
            tag = re.match(r"<\s*(/?)\s*([a-z0-9]+)", boundary.group())
            name = tag.group(2)
            if tag.group(1):
                saw_closing = True
                closed[name] = closed.get(name, 0) + 1
            elif closed.get(name):
                closed[name] -= 1
        if outermost == 0 and not saw_closing:
            return re.sub(r"<[^>]*(?:>|$)", "", window[:boundaries[0].start()])
        return ""

    return bool(starts) and all(_CREDIT_RE.search(lead_in(i)) for i in starts)


def _fetch_on_site(fetch, url: str, domain: str):
    """Return (cited_url, body) for a readable page that is still on the business's site, else None."""
    try:
        page = fetch(url)
    except (OSError, ValueError, HTTPException):
        return None
    body = _page_body(page)
    if body is None:
        return None
    final = page.get("final_url") or url
    if not isinstance(final, str) or not _on_site(final, domain):
        return None  # redirected to another site: that content is not the business's own page
    return final, body


def _homepages(website: str) -> list[str]:
    parts = urlsplit(website if "://" in website else "https://" + website)
    host = (parts.hostname or "").lower()
    first = "http" if parts.scheme.lower() == "http" else "https"
    second = "https" if first == "http" else "http"
    return [f"{first}://{host}/", f"{second}://{host}/"]


def find_published_email(website, fetch, *, allow_free_mail: bool = True, year: int | None = None) -> dict:
    """Return {'email', 'email_source_url', 'signals'} for the business site; email is None if none printed."""
    result = {"email": None, "email_source_url": None, "signals": []}
    if not isinstance(website, str):
        return result
    website, domain = ls.normalize_website(website)
    if not domain or ls.is_shared_host(domain):
        return result
    year = datetime.now().year if year is None else year

    home = None
    for url in _homepages(website):
        home = _fetch_on_site(fetch, url, domain)
        if home is not None:
            break
    if home is None:
        return result
    home_url, home_body = home

    signals = pipeline.site_signals(home_body, home_url, year=year)
    result["signals"] = list(signals["signals"])
    candidates = [(email, home_url, home_body, False) for email in signals["emails"]]
    candidates.extend((email, home_url, home_body, True) for email in _emails(home_body))
    for link in _contact_links(home_body, home_url, domain):
        page = _fetch_on_site(fetch, link, domain)
        if page is not None:
            url, body = page
            candidates.extend((email, url, body, False)
                              for email in pipeline.site_signals(body, url, year=year)["emails"])
            candidates.extend((email, url, body, True) for email in _emails(body))

    own = free = None
    for email, url, body, json_ld in candidates:
        if email.split("@", 1)[0].lower() in _JUNK or (not json_ld and _is_credit(email, body)):
            continue
        if not json_ld and email not in unescape(unquote(body)).lower():
            continue  # must be printed on the cited page
        mail_domain = email.rsplit("@", 1)[-1]
        if own is None and (mail_domain == domain or mail_domain.endswith("." + domain)):
            own = (email, url)
        elif free is None and mail_domain in FREE_MAIL:
            free = (email, url)
    chosen = own or (free if allow_free_mail else None)
    if chosen is not None:
        result["email"], result["email_source_url"] = chosen
        if chosen is free:
            result["signals"].append(FREE_MAIL_SIGNAL)
    return result
