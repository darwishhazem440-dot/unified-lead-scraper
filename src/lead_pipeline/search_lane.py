"""Official Brave / Google searches for business websites and LinkedIn result snippets."""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import lane_import
import lead_schema as ls
import places_source

_API_HOSTS = frozenset({"api.search.brave.com", "www.googleapis.com", "api.github.com"})
_SKIP_HOSTS = frozenset({"facebook.com", "instagram.com", "linkedin.com", "yelp.com", "tripadvisor.com",
                         "foursquare.com", "google.com", "youtube.com", "tiktok.com", "x.com", "twitter.com",
                         "waze.com", "yellowpages.my", "github.com"})
_SECRET = re.compile(r"[A-Za-z0-9_.:-]{1,256}")


class Blocked(Exception):
    """A rate limit or access check stopped this lane for the day."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def live_transport(url, headers, timeout=20):
    """GET JSON only from the three official API hosts, without proxies or redirects."""
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.netloc not in _API_HOSTS or parsed.fragment
                or parsed.username or parsed.password):
            raise OSError("API endpoint refused")
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        request = Request(url, headers=headers)
        try:
            with opener.open(request, timeout=timeout) as response:
                return {"status": response.status, "json": json.loads(response.read(2_000_000)),
                        "headers": dict(response.headers)}
        except HTTPError as error:
            try:
                return {"status": error.code, "json": {}, "headers": dict(error.headers or {})}
            finally:
                error.close()
    except Exception:
        # URLError and JSON decoder errors may contain the Google key's full request URL.
        raise OSError("API request failed") from None


def _request(url, headers, transport):
    try:
        response = transport(url, headers)
        status = response["status"]
        if status in (403, 429):
            raise Blocked("API blocked (HTTP 403/429); stop for the day")
        if status != 200 or not isinstance(response.get("json"), dict):
            raise OSError("API response failed")
        return response["json"]
    except Blocked:
        raise Blocked("API blocked (HTTP 403/429); stop for the day") from None
    except Exception:
        raise OSError("API request failed") from None


def load_secret(env, name, target, cred_reader):
    """Environment first, then Windows Credential Manager; reject unsafe header values."""
    try:
        value = env.get(name) or cred_reader(target)
        value = value.strip() if isinstance(value, str) else ""
        return value if _SECRET.fullmatch(value) else None
    except Exception:
        return None  # A credential backend's exception may itself contain the secret.


def search(provider, query, *, transport, key, cx=None):
    """Return title, URL and snippet values from a single official search request."""
    if provider == "brave":
        url = "https://api.search.brave.com/res/v1/web/search?" + urlencode({"q": query})
        headers = {"Accept": "application/json", "X-Subscription-Token": key}
    elif provider == "google":
        url = "https://www.googleapis.com/customsearch/v1?" + urlencode({"key": key, "cx": cx, "q": query})
        headers = {"Accept": "application/json"}
    else:
        raise OSError("Unknown search provider")
    body = _request(url, headers, transport)
    try:
        items = (body.get("web") or {}).get("results", []) if provider == "brave" else body.get("items", [])
        return [{"title": item.get("title") or "", "url": item.get("url" if provider == "brave" else "link") or "",
                 "snippet": item.get("description" if provider == "brave" else "snippet") or ""}
                for item in items if isinstance(item, dict)]
    except (TypeError, AttributeError):
        raise OSError("Invalid search response") from None


def _host_is(host, suffix):
    return host == suffix or host.endswith("." + suffix)


def own_website(url):
    """Return a site's homepage, preserving HTTP/HTTPS, or None for shared/directory hosts."""
    if not ls.is_http_url(url):
        return None
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if (parsed.username or parsed.password or parsed.port not in (None, 80, 443)
                or not ls.normalize_domain(url, strict_port=True) or ls.is_shared_host(host)
                or any(_host_is(host, suffix) for suffix in _SKIP_HOSTS)):
            return None
        return f"{parsed.scheme}://{host}/"
    except ValueError:
        return None


def _company(title):
    return ls.clean_text(re.split(r" \| | - | \u2013 | \u00e2\u20ac\u201c ", str(title), maxsplit=1)[0])


def _row(company, website, source, source_url, query, now):
    return {"company": company, "website": website, "phone": "", "source": source,
            "source_url": source_url, "collected_at": now.isoformat(), "query": query}


def web_rows(results, *, source, query, now):
    """Keep one row per own business host; result pages themselves are never fetched."""
    rows, seen = [], set()
    for result in results:
        website = own_website(result.get("url"))
        company = _company(result.get("title") or "")
        domain = ls.normalize_domain(website) if website else None
        if website and company and domain not in seen:
            seen.add(domain)
            rows.append(_row(company, website, source, result["url"], query, now))
    return rows


def linkedin_rows(results, *, query, now, find_website, seen=None):
    """Use only LinkedIn company search results and an independently searched own website."""
    rows = []
    if seen is None:
        seen = set()
    for result in results:
        url = result.get("url") or ""
        if not ls.is_http_url(url):
            continue
        parsed = urlsplit(url)
        if not _host_is((parsed.hostname or "").lower().rstrip("."), "linkedin.com"):
            continue
        if not re.match(r"^/company/[^/]+", parsed.path) or parsed.username or parsed.password:
            continue
        company = _company(result.get("title") or "")
        if not company or company.casefold() in seen:
            continue
        seen.add(company.casefold())
        website = own_website(find_website(company))
        if website:
            rows.append(_row(company, website, "linkedin-search", url, query, now))
    return rows


def main(argv=None, *, transport=live_transport, sleep=time.sleep, env=None,
         cred_reader=places_source.read_windows_credential):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("brave", "google"), required=True)
    parser.add_argument("--mode", choices=("web", "linkedin"), default="web")
    parser.add_argument("--queries", type=Path, required=True)
    parser.add_argument("--csv", type=Path, required=True)
    parser.add_argument("--max-queries", type=int, default=20)
    try:
        args = parser.parse_args(argv)
    except SystemExit as error:
        return error.code
    if args.max_queries < 1:
        print("Search: max-queries must be positive")
        return 2
    try:
        queries = [line.strip() for line in args.queries.read_text(encoding="utf-8-sig").splitlines()
                   if line.strip() and not line.lstrip().startswith("#")]
    except (OSError, UnicodeError):
        print("Search: cannot read queries")
        return 2
    if not queries:
        print("Search: queries file is empty")
        return 2
    env = os.environ if env is None else env
    if args.provider == "brave":
        key = load_secret(env, "BRAVE_SEARCH_API_KEY", "leads/brave-search-api-key", cred_reader)
        cx = None
    else:
        key = load_secret(env, "GOOGLE_CSE_API_KEY", "leads/google-cse-api-key", cred_reader)
        cx = load_secret(env, "GOOGLE_CSE_CX", "leads/google-cse-cx", cred_reader)
    if not key or (args.provider == "google" and not cx):
        print("Search: no usable API key or Google search engine ID; owner must create and store it")
        return 10

    attempts = successes = 0
    rows = []
    seen = set()
    now = datetime.now(timezone.utc)

    def run_search(query):
        nonlocal attempts, successes
        if attempts >= args.max_queries:
            return []
        if attempts:
            sleep(1.1)
        attempts += 1
        try:
            results = search(args.provider, query, transport=transport, key=key, cx=cx)
        except OSError:
            print("Search: a search failed")
            return []
        successes += 1
        return results

    def find_website(company):
        # Strip search operators even when a result title contains one.
        query = re.sub(r"site:\S+", "", company, flags=re.I).strip() + " official website"
        found = web_rows(run_search(query), source=source, query=query, now=now)
        return found[0]["website"] if found else None

    source = "brave-search" if args.provider == "brave" else "google-cse"
    code = 0
    try:
        for query in queries:
            if attempts >= args.max_queries:
                break
            results = run_search("site:linkedin.com/company " + query if args.mode == "linkedin" else query)
            if args.mode == "web":
                rows.extend(web_rows(results, source=source, query=query, now=now))
            else:
                # Append each discovered row immediately, preserving earlier rows if a lookup blocks.
                for result in results:
                    if attempts >= args.max_queries:
                        break
                    rows.extend(linkedin_rows([result], query=query, now=now, find_website=find_website, seen=seen))
    except Blocked:
        print("Search: API blocked; stop for the day")
        code = 7
    try:
        lane_import.write_lane_csv(args.csv, rows)
    except OSError:
        print("Search: cannot write lane CSV")
        return code or 8
    print(f"Search: {len(rows)} businesses from {attempts} searches -> {args.csv}")
    return code or (0 if successes else 8)


if __name__ == "__main__":
    sys.exit(main())
