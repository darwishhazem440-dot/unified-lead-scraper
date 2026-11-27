"""Homepage health checker ported from _ref_check_sites.py with safe redirect and TLS rules."""

import re
import socket
import ssl
import time
import urllib.error
from urllib.parse import urlsplit
import urllib.request

USER_AGENT = "KedaiWebSiteCheck/1.0 (homepage check only)"
TIMEOUT = 15
MAX_BYTES = 400_000

ERROR_SIGNS = [
    ("Error establishing a database connection", "database connection error"),
    ("There has been a critical error on this website", "WordPress critical error"),
    ("Fatal error</b>:", "PHP fatal error"),
    ("Fatal error: ", "PHP fatal error"),
    ("Parse error</b>:", "PHP parse error"),
    ("Warning</b>:", "PHP warning shown on the page"),
    ("Deprecated</b>:", "PHP deprecation notice shown on the page"),
    ("Notice</b>:  Undefined", "PHP notice shown on the page"),
    ("<title>Index of /", "raw file listing instead of a homepage"),
    ("Apache2 Ubuntu Default Page", "server default page, no site installed"),
    ("<title>Welcome to nginx!</title>", "server default page, no site installed"),
]

PARKED_SIGNS = [
    ("This domain is for sale", "domain for sale"),
    ("domain may be for sale", "domain for sale"),
    ("Buy this domain", "domain for sale"),
    ("is for sale!", "domain for sale"),
    ("Future home of something quite cool", "parked domain (no site)"),
    ("parkingcrew", "parked domain (no site)"),
    ("sedoparking", "parked domain (no site)"),
    ("This Account has been suspended", "hosting account suspended"),
    ("Account Suspended", "hosting account suspended"),
    ("Website Expired", "website/hosting expired"),
    ("This site has expired", "website/hosting expired"),
    ("domain has expired", "domain expired"),
    ("This domain isn't connected to a site", "domain not connected to any site (Wix)"),
    ("Reconnect Your Domain", "domain not connected to any site"),
]

BLOCK_SIGNS = [
    "Just a moment...",
    "cf-chl",
    "Attention Required! | Cloudflare",
    "captcha",
    "Access denied",
]

SEVERITY = {
    "DOWN": 100,
    "PARKED": 95,
    "ERROR": 90,
    "NOT SECURE": 80,
    "DATED": 50,
    "SLOW": 30,
    "BLOCKED": 0,
    "CHECK": 0,
    "NO URL": 0,
}

_SOFTWARE_NOTE_PREFIXES = (
    "runs WordPress",
    "built with",
    "uses Flash",
    "server runs PHP",
)


def classify_error(exc) -> tuple[str, str]:
    """Classify a fetch exception into (kind, message)."""
    reason = getattr(exc, "reason", None)
    text = str(reason if reason is not None else exc)
    gai = reason if isinstance(reason, socket.gaierror) else exc if isinstance(exc, socket.gaierror) else None
    if gai is not None:
        no_data = getattr(socket, "EAI_NODATA", None)
        if gai.errno in {socket.EAI_NONAME, 11001, 11004} or (no_data is not None and gai.errno == no_data):
            return "dns", "domain doesn't resolve"
        return "network", "temporary name lookup failure"
    if (
        isinstance(reason, ssl.SSLCertVerificationError)
        or isinstance(exc, ssl.SSLCertVerificationError)
        or "CERTIFICATE_VERIFY_FAILED" in text
    ):
        m = re.search(r"certificate verify failed: ([^(]+)", text)
        return "cert", (m.group(1).strip() if m else "invalid certificate")
    if (
        "Name or service not known" in text
        or "nodename nor servname" in text
        or "getaddrinfo" in text
    ):
        return "dns", "domain doesn't resolve"
    if (
        "timed out" in text
        or isinstance(exc, (socket.timeout, TimeoutError))
        or isinstance(reason, (socket.timeout, TimeoutError))
    ):
        return "timeout", "timed out"
    if "refused" in text:
        return "refused", "connection refused"
    if isinstance(exc, ssl.SSLError) or isinstance(reason, ssl.SSLError) or "SSL" in text:
        return "ssl", "https handshake failed"
    return "other", text[:120]


def make_request(url: str) -> urllib.request.Request:
    """Build a homepage HTTP request with an honest User-Agent header."""
    return urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html",
        },
    )


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that validates every redirect target with check_url."""

    max_redirections = 5

    def __init__(self, check_url):
        super().__init__()
        self.check_url = check_url

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_page(
    url: str,
    *,
    opener,
    check_url,
    timeout: int | float = TIMEOUT,
    max_bytes: int = MAX_BYTES,
) -> dict:
    """Validate url, fetch up to max_bytes, and return page metadata and body."""
    check_url(url)
    req = make_request(url)
    t0 = time.monotonic()
    try:
        resp = opener.open(req, timeout=timeout)
        status = resp.status
    except urllib.error.HTTPError as e:
        resp, status = e, e.code
    body = resp.read(max_bytes).decode("utf-8", "replace")
    headers = dict(resp.headers or {})
    seconds = round(time.monotonic() - t0, 1)
    return {
        "status": status,
        "final_url": resp.geturl(),
        "headers": headers,
        "body": body,
        "seconds": seconds,
    }


def make_live_fetch(check_url):
    """Build a live homepage fetcher guarded by check_url on initial and redirect URLs."""
    opener = urllib.request.build_opener(SafeRedirectHandler(check_url))
    return lambda url: fetch_page(url, opener=opener, check_url=check_url)


def assess_page(page: dict, year: int) -> dict:
    """Inspect a loaded homepage dict and return {'issues': [...], 'notes': [...]}."""
    issues: list[str] = []
    notes: list[str] = []
    body, status = page["body"], page["status"]
    headers = page.get("headers") or {}
    low = body.lower()

    if status in (401, 403, 429, 503) and any(s.lower() in low for s in BLOCK_SIGNS):
        issues.append("BLOCKED")
        notes.append("a bot check blocked the test: open it in a browser before saying anything")
        return {"issues": issues, "notes": notes}
    if 520 <= status <= 530:
        issues.append("CHECK")
        notes.append("Cloudflare returned %d to the script: open it in a browser" % status)
        return {"issues": issues, "notes": notes}
    if status >= 500:
        issues.append("ERROR")
        notes.append("homepage returns HTTP %d (server error)" % status)
    elif status >= 400:
        issues.append("ERROR")
        notes.append("homepage returns HTTP %d" % status)
    for needle, label in ERROR_SIGNS:
        if needle.lower() in low:
            if "ERROR" not in issues:
                issues.append("ERROR")
            notes.append(label)
            break
    for needle, label in PARKED_SIGNS:
        if needle.lower() in low:
            issues.append("PARKED")
            notes.append(label)
            break
    if "PARKED" in issues or "ERROR" in issues:
        return {"issues": issues, "notes": notes}

    years = [
        int(y)
        for y in re.findall(
            r"(?:©|&copy;|&#169;|copyright)\s*(?:\d{4}\s*[-–]\s*)?((?:19|20)\d{2})",
            body,
            re.I,
        )
    ]
    if years:
        copyright_year = max(years)
        if copyright_year <= year - 4:
            notes.append("footer still says © %d" % copyright_year)
    mobile_viewport = bool(re.search(r"<meta[^>]+name=[\"']viewport", body, re.I))
    if not mobile_viewport and len(body) > 2000:
        notes.append("no mobile viewport tag: likely hard to use on a phone")
    gen = re.search(r"<meta[^>]+name=[\"']generator[\"'][^>]+content=[\"']([^\"']+)", body, re.I)
    if gen:
        generator = gen.group(1)[:60]
        wp = re.search(r"WordPress (\d+)\.(\d+)", generator)
        if wp and int(wp.group(1)) < 6:
            notes.append("runs WordPress %s.%s (released 4+ years ago)" % wp.groups())
        if re.search(r"FrontPage|Dreamweaver|iWeb", generator, re.I):
            notes.append("built with %s (discontinued)" % generator)
    if re.search(r"\.swf[\"'?]|application/x-shockwave-flash", body, re.I):
        notes.append("uses Flash (browsers stopped supporting it in 2021)")
    pw = ""
    for k, v in headers.items():
        if isinstance(k, str) and k.lower() == "x-powered-by" and v:
            pw = str(v)
            break
    if pw:
        powered_by = pw[:40]
        m = re.search(r"PHP/(\d+)\.(\d+)", powered_by)
        if m and (int(m.group(1)) < 7 or int(m.group(1)) == 7):
            notes.append("server runs PHP %s.%s (no security updates since 2022 or earlier)" % m.groups())
    dated_hits = [
        n
        for n in notes
        if n.startswith(
            ("footer still", "no mobile", "runs WordPress", "built with", "uses Flash", "server runs PHP")
        )
    ]
    if dated_hits:
        issues.append("DATED")
    if page["seconds"] > 6:
        issues.append("SLOW")
        notes.append("homepage took %.1f s to load" % page["seconds"])
    return {"issues": issues, "notes": notes}


def _extract_host(website) -> str:
    if not isinstance(website, str):
        return ""
    text = website.strip()
    if not text:
        return ""
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", text):
        text = "http://" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    return (parts.hostname or "").strip().lower().rstrip(".")


def _finish(out: dict) -> dict:
    out["severity"] = max([SEVERITY.get(i, 0) for i in out["issues"]] or [0])
    return out


def check_site(website, fetch, year: int) -> dict:
    """Check https and plain-http homepages for website and return health assessment."""
    host = _extract_host(website)
    out = {"host": host, "issues": [], "notes": [], "https": False, "severity": 0}
    if not host:
        out["issues"].append("NO URL")
        return _finish(out)
    page = None
    https_network_error = False
    try:
        page = fetch("https://" + host + "/")
        out["https"] = True
    except Exception as e:  # noqa: BLE001
        kind, msg = classify_error(e)
        out["https"] = False
        https_network_error = kind == "network"
        if kind == "cert":
            out["cert_error"] = msg
            out["issues"].append("NOT SECURE")
            out["notes"].append(
                "https certificate problem: %s (browsers show a full-page security warning)" % msg
            )
        elif kind == "dns":
            out["issues"].append("DOWN")
            out["notes"].append("domain doesn't resolve (expired or misconfigured domain)")
            return _finish(out)

    try:
        plain = fetch("http://" + host + "/")
        if not plain["final_url"].lower().startswith("https://"):
            if not out.get("https") and not https_network_error:
                if "NOT SECURE" not in out["issues"]:
                    out["issues"].append("NOT SECURE")
                out["notes"].append('site only works on http: browsers mark it "Not secure"')
            elif out.get("https"):
                out["notes"].append("http version doesn't redirect to https")
        if page is None:
            page = plain
    except Exception:  # noqa: BLE001
        pass

    if page is None:
        out["issues"].append("CHECK")
        out["notes"].append("couldn't load the page: open it in a browser")
        return _finish(out)

    assessed = assess_page(page, year)
    out["issues"].extend(assessed["issues"])
    out["notes"].extend(assessed["notes"])
    return _finish(out)


def health_signals(result: dict) -> list[str]:
    """Translate a check_site result dict into deduplicated pipeline health signals."""
    issues = result.get("issues") or []
    notes = result.get("notes") or []
    has_cert_error = bool(result.get("cert_error"))
    has_software_note = any(
        isinstance(n, str) and n.startswith(_SOFTWARE_NOTE_PREFIXES)
        for n in notes
    )
    signals: list[str] = []

    def add(sig: str) -> None:
        if sig not in signals:
            signals.append(sig)

    for issue in issues:
        if issue == "DOWN":
            add("health: domain does not resolve")
        elif issue == "PARKED":
            add("health: parked or expired page")
        elif issue == "ERROR":
            add("health: homepage shows an error")
        elif issue == "NOT SECURE":
            if has_cert_error:
                add("health: invalid https certificate")
            else:
                add("health: not secure in browsers")
        elif issue == "DATED":
            if has_software_note:
                add("health: outdated site software")
        elif issue == "SLOW":
            add("health: slow homepage")
        elif issue in ("BLOCKED", "CHECK", "NO URL"):
            add("health: check by hand")

    return signals
