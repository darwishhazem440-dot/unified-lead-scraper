"""DNS-over-HTTPS MX lookup and generic mail provider classification."""

import json
import urllib.parse
import urllib.request

import lead_schema as ls
import site_health

DOH_URL = "https://dns.google/resolve"

_PROVIDER_SUFFIXES = (
    (("google.com", "googlemail.com"), "google workspace"),
    (("outlook.com",), "microsoft 365"),
    (("zoho.com", "zoho.eu", "zoho.in", "zohomail.com"), "zoho"),
    (("pphosted.com", "ppe-hosted.com"), "proofpoint"),
    (("mimecast.com",), "mimecast"),
)


def parse_doh_mx(payload) -> list[str]:
    """Extract sorted, deduplicated MX hostnames from a Google DoH JSON payload."""
    if not isinstance(payload, dict) or type(payload.get("Status")) is not int or payload.get("Status") != 0:
        return []
    answers = payload.get("Answer")
    if not isinstance(answers, list):
        return []
    records: list[tuple[int, str]] = []
    for entry in answers:
        if not isinstance(entry, dict) or type(entry.get("type")) is not int or entry.get("type") != 15:
            continue
        data = entry.get("data")
        if not isinstance(data, str):
            continue
        parts = data.strip().split()
        if len(parts) != 2:
            continue
        pref_str, raw_host = parts
        try:
            pref = int(pref_str)
        except ValueError:
            continue
        if raw_host == ".":
            continue
        host = raw_host.rstrip(".").strip().lower()
        if not host:
            continue
        records.append((pref, host))
    records.sort(key=lambda item: (item[0], item[1]))
    hosts: list[str] = []
    for _, host in records:
        if host not in hosts:
            hosts.append(host)
    return hosts


def classify_mx(hosts) -> str:
    """Classify MX hostnames into a generic mail provider label."""
    if not hosts:
        return "none"
    for raw_host in hosts:
        if not isinstance(raw_host, str):
            continue
        host = raw_host.strip().lower().rstrip(".")
        if not host:
            continue
        for suffixes, provider in _PROVIDER_SUFFIXES:
            if any(host == s or host.endswith("." + s) for s in suffixes):
                return provider
    return "other"


def mx_signal(hosts) -> str:
    """Format the pipeline mail signal for a list of MX hosts."""
    provider = classify_mx(hosts)
    if provider == "none":
        return "mail: no mx records (cannot receive email)"
    if provider == "other":
        return "mail: own or other mail server"
    return f"mail: {provider}"


def lookup_mx(domain, get_json) -> list[str]:
    """Query MX hosts for a non-shared domain using the injected get_json callable."""
    host = ls.normalize_domain(domain)
    if not host or ls.is_shared_host(host):
        raise ValueError(f"invalid or shared domain: {domain!r}")
    url = DOH_URL + "?" + urllib.parse.urlencode({"name": host, "type": "MX"})
    return parse_doh_mx(get_json(url))


def default_get_json(url: str):
    """Fetch a JSON response from DOH_URL with strict URL prefix and size limits."""
    if not isinstance(url, str) or not url.startswith(DOH_URL + "?"):
        raise ValueError(f"disallowed DoH URL: {url!r}")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": site_health.USER_AGENT,
            "Accept": "application/dns-json",
        },
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        raw = resp.read(65536)
    return json.loads(raw.decode("utf-8", "replace"))
