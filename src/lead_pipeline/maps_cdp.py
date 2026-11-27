"""Collect Google Maps listings from a dedicated local DevTools browser."""

import argparse
import csv
import json
import random
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote, quote_plus, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parent))
from apollo_cdp_leads import CDPClient

SOURCE = "maps-cdp"
CSV_HEADER = ["input_id", "link", "title", "category", "address", "website", "phone",
              "review_count", "review_rating", "place_id", "status", "emails", "source"]
MAX_QUERIES = 12
DEFAULT_PAUSE = (20, 40)

# This expression only reads the rendered page and scrolls the results feed.
EXTRACT_JS = r"""(async () => {
    const max = __MAX__;
    const snapshot = () => ({url: location.href, text: (document.body?.innerText || '').slice(0, 3000)});
    const blocked = s => /(^|\.)consent\.google\.com$/i.test(location.hostname) ||
        /\/sorry\//i.test(location.pathname) || /before you continue|unusual traffic|not a robot/i.test(s.text);
    const initial = snapshot();
    if (blocked(initial)) return {...initial, rows: []};
    const numbers = text => {
        const m = text.match(/(\d[.,]\d)\s*\(([\d,.\s]+)\)/);
        return m ? [Number(m[1].replace(',', '.')), Number(m[2].replace(/[,\.\s]/g, ''))] : [null, null];
    };
    const phone = text => (text.match(/(\+?\(?\d[\d\s().-]{7,}\d)/) || [,''])[1].trim();
    const feed = document.querySelector('div[role="feed"]');
    if (!feed) {
        if (!location.pathname.includes('/maps/place/')) return {...snapshot(), rows: []};
        const panel = document.querySelector('h1')?.closest('[role="main"]') || document;
        const text = panel.body ? panel.body.innerText : panel.innerText || '';
        const [rating, reviews] = numbers(text);
        const p = panel.querySelector('button[data-item-id^="phone"]');
        const a = panel.querySelector('button[data-item-id="address"]');
        const row = {name: panel.querySelector('h1')?.innerText?.trim() || '',
            maps_url: location.href.split('?')[0], rating, reviews, category: '',
            address: (a?.innerText || a?.getAttribute('aria-label') || '').replace(/^Address:\s*/i, '').trim(),
            website: panel.querySelector('a[data-item-id="authority"]')?.href || '',
            phone: (p?.innerText || p?.getAttribute('aria-label') || '').replace(/^Phone:\s*/i, '').trim(),
            sponsored: false};
        return {...snapshot(), rows: row.name ? [row] : []};
    }
    const links = () => [...feed.querySelectorAll('a[href*="/maps/place/"]')];
    let previous = links().length, unchanged = 0;
    for (let i = 0; i < 40; i++) {
        const count = links().length;
        if (count >= max || /end of the list/i.test(feed.innerText)) break;
        feed.scrollTop = feed.scrollHeight;
        await new Promise(resolve => setTimeout(resolve, 1500));
        if (blocked(snapshot())) return {...snapshot(), rows: []};
        const current = links().length;
        unchanged = current > previous ? 0 : unchanged + 1;
        if (unchanged >= 3) break;
        previous = current;
    }
    const rows = [];
    for (const link of links()) {
        const card = link.closest('div[role="feed"] > div');
        if (!card) continue;
        const text = card.innerText || '';
        const lines = text.split('\n').map(s => s.trim()).filter(Boolean);
        const ratingIndex = lines.findIndex(s => /(\d[.,]\d)\s*\(([\d,.\s]+)\)/.test(s));
        const [rating, reviews] = numbers(text);
        const parts = (ratingIndex >= 0 ? (lines[ratingIndex + 1] || '') : '').split(' · ').map(s => s.trim());
        const category = parts.shift() || '';
        const address = parts.find(s => s && !/^(open|closed|opens|closes|temporarily closed|24 hours|[$₹£€¥]|rm(?:\s|\d|$))/i.test(s)) || '';
        const site = card.querySelector('a[data-value="Website"], a[aria-label*="website" i]');
        rows.push({name: link.getAttribute('aria-label') || '', maps_url: link.href.split('?')[0],
            rating, reviews, category, address, website: site?.href || '', phone: phone(text),
            sponsored: /\bsponsored\b/i.test(text)});
        if (rows.length >= max) break;
    }
    return {...snapshot(), rows};
})()"""


def search_url(query):
    return "https://www.google.com/maps/search/" + quote_plus(query) + "?hl=en"


def place_key(url):
    match = re.search(r"!19s(ChIJ[^!/?&#]+)", url)
    if not match:
        match = re.search(r"!1s(0x[0-9a-f]+:0x[0-9a-f]+)", url, re.I)
    return match.group(1) if match else None


def page_block(url, text):
    parsed = urlsplit(url or "")
    content = (text or "").lower()
    if (parsed.hostname or "").lower() == "consent.google.com" or "before you continue" in content:
        return "consent"
    if "/sorry/" in parsed.path.lower() or "unusual traffic" in content or "not a robot" in content:
        return "captcha"
    return None


def _http(url):
    try:
        parsed = urlsplit(url or "")
        return parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname)
    except (TypeError, ValueError):
        return False


def to_csv_rows(query, rows):
    output = []
    for row in rows:
        link, name = row.get("maps_url") or "", row.get("name") or ""
        if row.get("sponsored") or not str(name).strip() or not _http(link) or "/maps/place/" not in urlsplit(link).path:
            continue
        values = {"input_id": query, "link": link, "title": name, "category": row.get("category"),
                  "address": row.get("address"), "website": row.get("website") if _http(row.get("website")) else "",
                  "phone": row.get("phone"), "review_count": row.get("reviews"), "review_rating": row.get("rating"),
                  "place_id": place_key(link) or "", "status": "", "emails": "", "source": SOURCE}
        output.append({key: str(values[key]) if values[key] is not None else "" for key in CSV_HEADER})
    return output


def run_queries(queries, browser, *, sleep, pause=DEFAULT_PAUSE, rand=random.uniform, max_queries=MAX_QUERIES):
    queries = list(queries)
    selected = queries[:max_queries]
    result = {"rows": [], "problems": [], "blocked": None, "searched": 0}
    if len(selected) < len(queries):
        result["problems"].append(f"query cap {max_queries}: skipped {len(queries) - len(selected)} queries")
    seen = set()
    for index, query in enumerate(selected):
        result["searched"] += 1
        try:
            page = browser.search(search_url(query))
            block = page_block(page["url"], page["text"])
            if block:
                result["blocked"] = block
                result["problems"].append(f"{query}: {block}")
                break
            for row in to_csv_rows(query, page["rows"]):
                key = row["place_id"] or row["link"]
                if key not in seen:
                    seen.add(key)
                    result["rows"].append(row)
        except Exception as error:
            result["problems"].append(f"{query}: {error}")
        if index + 1 < len(selected):
            sleep(rand(*pause))
    return result


def write_csv(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_HEADER)
        writer.writeheader()
        writer.writerows(rows)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class MapsBrowser:
    def __init__(self, port, max_results):
        self.port, self.max_results = port, max_results
        self.tabs = set()
        self.opener = build_opener(ProxyHandler({}), _NoRedirect())
        try:
            self.version = self._request("/json/version")
        except (OSError, ValueError) as error:
            raise ConnectionError(f"Cannot reach DevTools on port {port}: {error}") from error

    def _request(self, path, method="GET"):
        request = Request(f"http://127.0.0.1:{self.port}{path}", method=method)
        with self.opener.open(request, timeout=2.5) as response:
            data = response.read()
        return json.loads(data) if path.startswith(("/json/version", "/json/new")) else None

    def _checked_ws(self, url):
        try:
            parsed = urlsplit(url)
            if parsed.scheme != "ws" or parsed.hostname not in ("127.0.0.1", "localhost") or parsed.port != self.port or parsed.username or parsed.password:
                raise ValueError("non-local DevTools WebSocket")
        except (ValueError, TypeError) as error:
            raise ConnectionError("Refusing non-local DevTools WebSocket") from error
        return url

    def _close_tab(self, tab_id):
        self._request("/json/close/" + quote(tab_id, safe=""))
        self.tabs.discard(tab_id)

    def search(self, url):
        tab = self._request("/json/new?about:blank", "PUT")
        tab_id = tab["id"]
        self.tabs.add(tab_id)
        client = None
        last = {"url": url, "text": "", "rows": []}
        try:
            client = CDPClient(self._checked_ws(tab.get("webSocketDebuggerUrl", "")))
            client.send("Page.navigate", {"url": url})
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                state = client.evaluate("""(() => ({href: location.href, text: (document.body?.innerText || '').slice(0, 3000),
                    ready: !!document.querySelector('div[role="feed"]') ||
                        (location.pathname.includes('/maps/place/') && !!document.querySelector('h1'))}))()""")
                if isinstance(state, dict):
                    last = {"url": state.get("href") or "", "text": state.get("text") or "", "rows": []}
                    if page_block(last["url"], last["text"]):
                        return last
                    if state.get("ready"):
                        mid = client.send("Runtime.evaluate", {"expression": EXTRACT_JS.replace("__MAX__", str(self.max_results)),
                                                               "returnByValue": True, "awaitPromise": True})
                        response = client.recv(target_id=mid, timeout=120)
                        value = (response or {}).get("result", {}).get("result", {}).get("value")
                        return value if isinstance(value, dict) else last
                time.sleep(1)
            return last
        finally:
            if client is not None:
                client.close()
            self._close_tab(tab_id)

    def close(self):
        for tab_id in list(self.tabs):
            self._close_tab(tab_id)

    def close_browser(self):
        client = CDPClient(self._checked_ws(self.version.get("webSocketDebuggerUrl", "")))
        try:
            client.send("Browser.close")
        finally:
            client.close()


def main(argv=None, *, browser_factory=None, sleep=time.sleep):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries", required=True, type=Path)
    parser.add_argument("--csv", required=True, type=Path)
    parser.add_argument("--port", type=int, default=9222)
    parser.add_argument("--max-results", type=int, default=20)
    parser.add_argument("--max-queries", type=int, default=MAX_QUERIES)
    parser.add_argument("--close-browser", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as error:
        return error.code
    if not 1024 <= args.port <= 65535 or not 1 <= args.max_results <= 60 or args.max_queries < 1:
        print("Maps: port must be 1024..65535, max-results 1..60 and max-queries positive")
        return 2
    try:
        queries = [line.strip() for line in args.queries.read_text(encoding="utf-8-sig").splitlines()
                   if line.strip() and not line.lstrip().startswith("#")]
    except (OSError, UnicodeError) as error:
        print(f"Maps: cannot read queries: {error}")
        return 2
    if not queries:
        print("Maps: queries file is empty")
        return 2
    try:
        browser = (browser_factory or MapsBrowser)(args.port, args.max_results)
    except (ConnectionError, OSError) as error:
        print(f"Maps: cannot connect to port {args.port}: {error}; start the scrape browser as described in docs/brave-scrape-profile.md")
        return 8
    try:
        result = run_queries(queries, browser, sleep=sleep, max_queries=args.max_queries)
    finally:
        try:
            if args.close_browser and hasattr(browser, "close_browser"):
                browser.close_browser()
        finally:
            browser.close()
    write_csv(args.csv, result["rows"])
    print(f"Maps: {len(result['rows'])} businesses from {result['searched']} searches -> {args.csv}")
    for problem in result["problems"]:
        print(f"Maps: {problem}")
    return 7 if result["blocked"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
