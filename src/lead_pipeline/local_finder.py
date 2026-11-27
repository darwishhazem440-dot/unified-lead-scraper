"""Local business lead finder: Google Maps listings -> own-site email -> per-niche score -> daily top 10.

Sources: Places API (New) Text Search (--live, key from env or Credential Manager, hard free-tier cap),
a gosom/google-maps-scraper or maps_cdp CSV (--gosom-csv niche=path), or recorded fixtures
(--fixtures DIR, no network). Nothing is sent: the output is a JSON + Markdown list for the morning
batch approval. Each business is offered once (offered.json); leads beyond today's 10 are not stored
and come back when the next day's search finds them again.

    python -I -B build/local_finder.py --fixtures build/tests/fixtures/local --out data/local-finder-dry
    python -I -B build/local_finder.py --live --out data/local-finder
"""

import argparse
import json
import re
import sys
import urllib.parse
from datetime import date as date_cls
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_needed  # noqa: E402
import gosom_import  # noqa: E402
import lane_import  # noqa: E402
import lead_schema as ls  # noqa: E402
import leads_workbook  # noqa: E402
import local_drafts  # noqa: E402
import local_scoring  # noqa: E402
import mail_dns  # noqa: E402
import outreach  # noqa: E402  (read-only use: load_suppression, is_suppressed)
import pipeline  # noqa: E402
import places_source as ps  # noqa: E402
import retention  # noqa: E402
import robots  # noqa: E402
import runner_core  # noqa: E402
import site_email  # noqa: E402
import site_health  # noqa: E402
import site_signals  # noqa: E402

DAILY_PER_NICHE = 10
MALAYSIA = timezone(timedelta(hours=8))
DEFAULT_MAX_PAGES = 2
AREAS = {
    # UCSI University KL campus, Taman Connaught, Cheras
    "cheras": ps.Area("Cheras", 3.0794, 101.7330, 6000),
    "kl": ps.Area("Kuala Lumpur", 3.1478, 101.6953, 6000),
    "pj": ps.Area("Petaling Jaya", 3.1073, 101.6067, 6000),
    "subang": ps.Area("Subang Jaya", 3.0565, 101.5851, 6000),
    "shah-alam": ps.Area("Shah Alam", 3.0733, 101.5185, 6000),
    "klang": ps.Area("Klang", 3.0449, 101.4456, 6000),
    "puchong": ps.Area("Puchong", 3.0236, 101.6170, 6000),
    "ampang": ps.Area("Ampang", 3.1500, 101.7600, 6000),
}
DEFAULT_AREA = AREAS["cheras"]
ROOT = Path(__file__).resolve().parents[1]
STATE_DIR = ROOT / "data" / "local-finder"  # live state: usage counter, offered ledger, suppression list
LEDGER_LOCK_TIMEOUT = 30.0
FIXTURE_KEY = "fixture-mode-no-key"  # fixture mode never sends a request


def live_check_mx(domain, *, get_json=mail_dns.default_get_json) -> list[str]:
    """Distinguish DNS failures from successful lookups with no MX records."""
    host = ls.normalize_domain(domain)
    if not host or ls.is_shared_host(host):
        raise ValueError(f"invalid or shared domain: {domain!r}")
    url = mail_dns.DOH_URL + "?" + urllib.parse.urlencode(
        {"name": host, "type": "MX"}
    )
    try:
        payload = get_json(url)
    except HTTPException as error:
        raise OSError(f"bad DoH HTTP response ({type(error).__name__})") from None
    status = payload.get("Status") if isinstance(payload, dict) else None
    if (not isinstance(payload, dict) or type(status) is not int
            or status not in (0, 3)):
        raise OSError(f"DNS lookup failed with Status={status!r}")
    return mail_dns.parse_doh_mx(payload)


class LedgerError(Exception):
    """The offered ledger cannot be trusted; nothing is searched or offered until it is repaired."""


def state_paths(out: Path, *, fixtures: bool) -> dict:
    """Fixture runs keep their state under --out; real runs share one state folder whatever --out is."""
    base = Path(out) if fixtures else STATE_DIR
    return {"usage": base / ("fixture-usage.json" if fixtures else "places-usage.json"),
            "ledger": base / "offered.json", "suppression": base / "suppression.txt"}


def _load_ledger(path: Path) -> dict:
    """Read offered.json strictly; a bad file raises LedgerError and is left in place for repair."""
    if not path.exists():
        return {"offered": {}, "days": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise LedgerError(f"{path.name} unreadable ({type(error).__name__}); repair or restore it") from None
    if not isinstance(data, dict):
        raise LedgerError(f"{path.name} is not a JSON object")
    offered, days = data.get("offered"), data.get("days")
    if not isinstance(offered, dict) or not isinstance(days, dict):
        raise LedgerError(f"{path.name} is missing its offered or days section")
    if not all(isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)
               for k, v in offered.items()):
        raise LedgerError(f"{path.name} has a malformed offered entry")
    if not all(isinstance(v, list) and all(isinstance(n, str) for n in v) for v in days.values()):
        raise LedgerError(f"{path.name} has a malformed days entry")
    return data


def offline_page_fetch(path):
    """fetch(url) -> page dict from a JSON map of url -> html string or {status, final_url, body}."""
    pages = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(pages, dict):
        raise ValueError("pages fixture must be a JSON object")

    def fetch(url: str) -> dict:
        if url not in pages:
            raise OSError(f"URL not in offline pages fixture: {url}")
        value = pages[url]
        if isinstance(value, dict):
            return {"status": int(value.get("status", 200)), "final_url": value.get("final_url", url),
                    "body": str(value.get("body", "")), "headers": dict(value.get("headers") or {}),
                    "seconds": float(value.get("seconds", 0.3))}
        return {"status": 200, "final_url": url, "body": str(value), "headers": {}, "seconds": 0.3}

    return fetch


def fixture_transport(path):
    """Replay recorded Places responses keyed by (textQuery, pageToken)."""
    records = json.loads(Path(path).read_text(encoding="utf-8"))
    table = {(r["request"]["textQuery"], r["request"].get("pageToken")): r["response"] for r in records}

    def transport(url, headers, body):
        return table.get((body.get("textQuery"), body.get("pageToken")), {"places": []})

    return transport


def make_places_search(transport, *, api_key: str, budget, max_pages: int = DEFAULT_MAX_PAGES):
    def search(query, area, now):
        return ps.search_places(query, area, api_key=api_key, transport=transport, budget=budget,
                                now=now, max_pages=max_pages)
    return search


def make_site_fetch(fetch_page, *, min_interval: float = 1.0):
    return robots.guarded_fetch(fetch_page, robots.RobotsGuard(fetch_page), min_interval=min_interval)


def _memo(fetch_page):
    cache: dict = {}

    def fetch(url):
        if url not in cache:
            try:
                cache[url] = ("ok", fetch_page(url))
            except (OSError, ValueError) as error:
                cache[url] = ("err", error)
            except HTTPException as error:  # a broken site must not stop the run
                cache[url] = ("err", OSError(f"bad HTTP response ({type(error).__name__})"))
        kind, value = cache[url]
        if kind == "err":
            raise value
        return value

    return fetch


def _enrich(lead: dict, fetch, year: int, niche_name: str = "dental",
            offered_keys=None, prior_keys=None) -> str | None:
    """Add site signals and a cited email; return a problem line when an email had no source page."""
    domain = lead.get("domain")
    website = lead.get("website")
    if not website or not domain or ls.is_shared_host(domain):
        return None


    found = site_email.find_published_email(website, fetch, year=year)
    health = site_health.health_signals(site_health.check_site(website, fetch, year))
    extra_signals: list[str] = []
    read_homepage = False
    try:
        page = fetch(website)
    except (OSError, ValueError, HTTPException):
        page = None
    if isinstance(page, dict):
        status = page.get("status")
        body = page.get("body")
        if (isinstance(status, int) and 200 <= status < 300 and isinstance(body, str)
                and isinstance(page.get("final_url") or website, str)
                and site_email._on_site(page.get("final_url") or website, domain)):
            read_homepage = True
            if offered_keys is not None and prior_keys is not None:
                # A lone non-credit contact can conservatively block a repeat call.
                page_emails = pipeline.site_signals(
                    body, website, year=year
                )["emails"]
                emails = [
                    email for email in page_emails
                    if email.split("@", 1)[0] not in site_email._JUNK
                    and not site_email._is_credit(email, body)
                ]
                if len(emails) == 1 and f"mail:{emails[0]}" in offered_keys:
                    prior_keys.add(f"mail:{emails[0]}")
            extra_signals.extend(site_signals.page_signals(body))
            niche = local_scoring.NICHES.get(niche_name)
            if niche is not None and niche.fit_words:
                extra_signals.extend(f"fit: {word}" for word in site_signals.fit_hits(body, niche.fit_words))
    # pipeline.site_signals reads only the first 300,000 characters, so its WhatsApp verdict misses footer
    # buttons on large pages; the whole-page check in site_signals.page_signals is the only source for it.
    site_found = ([s for s in found["signals"] if s != site_signals.NO_WHATSAPP] if read_homepage else [])
    if not read_homepage:
        extra_signals.append(site_signals.NOT_READ)
    updates = {"signals": site_found + health + extra_signals}
    if found["email"]:
        updates.update(email=found["email"], email_source_url=found["email_source_url"])
    pipeline.apply_updates(lead, updates)
    if found["email"] and not lead.get("email"):
        return f"skipped an email for {lead['company']} (no cited source page)"
    return None


def _mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{(local[:1] or '*')}***@{domain}"


def _mask_phone(phone: str) -> str:
    return f"{phone[:4]}***{phone[-2:]}" if len(phone) >= 6 else "***"


def _drop_shared_contacts(leads: list[dict], problems: list[str]) -> None:
    email_companies: dict[str, set[str]] = {}
    phone_companies: dict[str, set[str]] = {}
    for lead in leads:
        name = ls.clean_text(lead.get("company") or "").casefold()
        domain = lead.get("domain")
        # Branches that share one website are one business; only different businesses make a contact "shared".
        company = f"dom:{domain}" if domain and not ls.is_shared_host(domain) else (name and f"name:{name}")
        email = lead.get("email")
        if email and company:
            email_companies.setdefault(email, set()).add(company)
        phone = lead.get("phone")
        if phone and company:
            phone_companies.setdefault(phone, set()).add(company)

    shared_emails = {e for e, names in email_companies.items() if len(names) >= 3}
    for email in sorted(shared_emails):
        problems.append(f"dropped shared email {_mask_email(email)} used by {len(email_companies[email])} businesses")
    shared_phones = {p for p, names in phone_companies.items() if len(names) >= 3}
    for phone in sorted(shared_phones):
        problems.append(f"dropped shared phone {_mask_phone(phone)} used by {len(phone_companies[phone])} businesses")

    if not shared_emails and not shared_phones:
        return
    for lead in leads:
        if lead.get("email") in shared_emails:
            lead["email"] = None
            lead["email_source_url"] = None
        if lead.get("phone") in shared_phones:
            lead["phone"] = None


def _key(lead: dict) -> str:
    return f"place:{lead['place_id']}" if lead.get("place_id") else lead["lead_id"]


def _offer_keys(lead: dict) -> set[str]:
    """Every identity a business can be offered under: Maps place, lead id (domain), email and phone."""
    keys = {_key(lead), lead["lead_id"]}
    if lead.get("email"):
        keys.add(f"mail:{lead['email']}")
    if lead.get("phone"):  # shared phones are already nulled, so a phone names one business
        keys.add(f"tel:{lead['phone']}")
    return keys


def find_daily(*, niches, areas, search, fetch_page, ledger_path, now, suppressed, raw_sources=None,
               commit: bool = True, clock=None, check_mx=None) -> dict:
    """Collect, enrich and score leads, with separate daily email and call lists per niche.

    With commit=False the updated ledger is returned under "_ledger" for the caller to save after the
    daily list is on disk, so a failed write never marks leads as offered that nobody saw."""
    now = now.astimezone(MALAYSIA)  # one calendar for the budget counter and the offered ledger
    ledger_path = Path(ledger_path)
    offered = _load_ledger(ledger_path)  # before any paid search
    retention.prune_ledger(offered, now)
    offered_keys, days = offered["offered"], offered["days"]
    today = now.date().isoformat()
    done_today = set(days.get(today) or [])

    problems: list[str] = []
    failed: set[str] = set()
    attempts = successes = 0
    raws: dict[str, list[dict]] = {niche: list((raw_sources or {}).get(niche, [])) for niche in niches}
    if search is not None:
        for niche in niches:
            if niche in done_today:
                continue
            for area in areas:
                for query in local_scoring.NICHES[niche].queries:
                    text = f"{query} in {area.name}"
                    attempts += 1
                    try:
                        places = search(text, area, clock if clock is not None else now)
                    except ps.BudgetExceeded as error:
                        problems.append(f"Places budget stop at '{text}': {error}")
                        failed.add(niche)
                        continue
                    except (OSError, ValueError) as error:
                        problems.append(f"Places search failed for '{text}': {runner_core.truncate_diagnostic(error)}")
                        failed.add(niche)
                        continue
                    successes += 1
                    raws[niche].extend(r for r in (ps.place_to_raw(p, niche, area.name) for p in places) if r)

    fetch = _memo(fetch_page)
    seen: set[str] = set()
    collected_by_niche: dict[str, list[dict]] = {}
    contact_leads: list[dict] = []
    prior_page_keys = {}
    for niche in niches:
        niche_leads: list[dict] = []
        for raw in raws[niche]:
            try:
                lead = ls.make_lead(raw, now=now)
            except ValueError as error:
                problems.append(f"{niche}: skipped a listing ({error})")
                continue
            contact_leads.append(lead)  # retain shared-contact evidence even when identity deduplication skips a listing
            keys = {_key(lead), lead["lead_id"]}
            if keys & seen:
                continue
            seen.update(keys)
            prior_page_keys[id(lead)] = set()
            problem = _enrich(
                lead, fetch, now.year, niche, offered_keys, prior_page_keys[id(lead)]
            )
            if problem:
                problems.append(f"{niche}: {problem}")
            niche_leads.append(lead)
        collected_by_niche[niche] = niche_leads

    all_leads = [lead for leads in collected_by_niche.values() for lead in leads]
    suppressed_leads = {id(lead) for lead in all_leads if outreach.is_suppressed(lead, suppressed)}
    _drop_shared_contacts(contact_leads, problems)

    mx_cache = {}
    pre_clear_keys = {}
    item_keys = {}
    report = {}
    workbook = {"qualified": [], "unqualified": []}
    for niche in niches:
        niche_leads = collected_by_niche[niche]
        stats = {
            "collected": len(niche_leads),
            "qualified": 0,
            "emailable": 0,
            "no_email": 0,
            "suppressed": 0,
            "top": [],
            "call_list": [],
        }
        emailable = []
        call_candidates = []
        lane = local_scoring.NICHES[niche].lane
        for lead in niche_leads:
            result = local_scoring.score_local_lead(lead, niche)
            if (result.qualifies and id(lead) not in suppressed_leads
                    and lead.get("email") and check_mx is not None):
                mail_domain = ls.normalize_domain(lead["email"].partition("@")[2])
                if mail_domain and not ls.is_shared_host(mail_domain):
                    if mail_domain not in mx_cache:
                        try:
                            mx_cache[mail_domain] = check_mx(mail_domain)
                        except (OSError, ValueError, HTTPException):
                            mx_cache[mail_domain] = None
                    hosts = mx_cache[mail_domain]
                    if hosts is not None:
                        signal = mail_dns.mx_signal(hosts)
                        if signal not in lead["signals"]:
                            lead["signals"].append(signal)
                        if not hosts:
                            pre_clear_keys[id(lead)] = _offer_keys(lead)
                            problems.append(
                                f"{niche}: dropped undeliverable email "
                                f"{_mask_email(lead['email'])} (no MX records)"
                            )
                            lead["email"] = None
                            lead["email_source_url"] = None
                            result = local_scoring.score_local_lead(lead, niche)
            if id(lead) not in suppressed_leads:
                qualified = result.qualifies
                status = ("email" if lead.get("email") else "call" if lead.get("phone") else "no contact")
                workbook["qualified" if qualified else "unqualified"].append({
                    "date": today, "niche": niche, "lane": lane, "source": lead["source"],
                    "company": lead["company"], "score": result.score,
                    "status": status if qualified else "not qualified", "phone": lead.get("phone"),
                    "website": lead.get("website"), "email": lead.get("email"), "rating": lead.get("rating"),
                    "reviews": lead.get("review_count"), "source_url": lead["source_url"],
                    "reasons": "; ".join(result.reasons if qualified else local_scoring.fail_reasons(lead, niche)),
                    "key": _key(lead),
                })
            if not result.qualifies:
                continue
            stats["qualified"] += 1
            lead.update(score=result.score, reasons=result.reasons, stage="scored")
            if id(lead) in suppressed_leads:
                stats["suppressed"] += 1
                continue
            if not lead.get("email"):
                stats["no_email"] += 1
                if lead.get("phone") and lead.get("source") and lead.get("source_url"):
                    item = {**lead, "niche": niche, "lane": lane, "pains": result.pains}
                    item_keys[id(item)] = (
                        _offer_keys(item) | pre_clear_keys.get(id(lead), set())
                        | (prior_page_keys[id(lead)] if check_mx is not None else set())
                    )
                    item["builds"] = build_needed.recommend(item)
                    call_candidates.append(item)
                continue
            if not (lead.get("source") and lead.get("source_url") and lead.get("collected_at")
                    and lead.get("email_source_url")):
                problems.append(f"{niche}: skipped {lead['company']} (missing source metadata for email)")
                continue
            stats["emailable"] += 1
            item = {**lead, "niche": niche, "lane": lane, "pains": result.pains}
            item_keys[id(item)] = (
                _offer_keys(item) | pre_clear_keys.get(id(lead), set())
            )
            item["builds"] = build_needed.recommend(item)
            emailable.append(item)

        for candidates in (emailable, call_candidates):
            candidates.sort(key=lambda item: (-item["score"], item["rating"] if item["rating"] is not None else 0,
                                               item["company"]))
        if niche in done_today:
            stats["already_listed_today"] = True
        else:
            for item in emailable:
                if len(stats["top"]) >= DAILY_PER_NICHE:
                    break
                keys = item_keys[id(item)]
                if keys & offered_keys.keys():
                    continue
                for key in keys:
                    offered_keys[key] = now.timestamp()
                stats["top"].append(item)
            for item in call_candidates:
                if len(stats["call_list"]) >= DAILY_PER_NICHE:
                    break
                keys = item_keys[id(item)]
                if keys & offered_keys.keys():
                    continue
                for key in keys:
                    offered_keys[key] = now.timestamp()
                stats["call_list"].append(item)
            # Only an empty, failed niche may be retried today.
            if niche not in failed or stats["top"] or stats["call_list"]:
                days.setdefault(today, []).append(niche)
        report[niche] = stats

    result = {"generated_at": now.isoformat(), "niches": report, "problems": problems, "_workbook": workbook}
    if commit:
        runner_core.atomic_write_json(ledger_path, offered)
    else:
        result["_ledger"] = offered
        result["_search_counts"] = (attempts, successes)
    return result


def _md(value) -> str:
    value = ls.clean_text(str(value if value is not None else ""))
    value = value.replace("\\", "\\\\")
    value = re.sub(r"([\[\]()!*_`#|])", r"\\\1", value)
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_markdown(report: dict) -> str:
    drafts_count = report.get("drafts_count", 0)
    lines = [f"# Local leads {report['date']}", "",
             "Nothing has been sent. These go to the morning batch for approval.",
             f"Drafts: {drafts_count} in drafts.json (not sent; each needs approval).", ""]
    for niche, stats in report["niches"].items():
        lines += [f"## {niche} ({len(stats['top'])} new of {stats['emailable']} emailable, "
                  f"{stats['no_email']} with no published email)", ""]
        if not stats["top"]:
            lines += ["No new leads today.", ""]
        else:
            lines += ["| # | Business | Score | Rating | Pains | Email (source) | Why | Build needed (evidence) |", "|---|---|---|---|---|---|---|---|"]
            for rank, lead in enumerate(stats["top"], 1):
                rating = f"{lead['rating']} ({lead['review_count']})" if lead["rating"] is not None else "none"
                builds = "; ".join(f"{b['build']}: {', '.join(b['evidence'])}" for b in lead.get("builds", []))
                lines.append(f"| {rank} | {_md(lead['company'])} | {lead['score']} | {rating} | {_md(', '.join(lead['pains']))} "
                             f"| {_md(lead['email'])} ({_md(lead['email_source_url'])}) | {_md('; '.join(lead['reasons']))} | {_md(builds)} |")
            lines.append("")
        if stats.get("call_list"):
            lines += ["### Call list (no published email)", "",
                      "| # | Business | Score | Rating | Phone | Website | Maps link | Build needed (evidence) |",
                      "|---|---|---|---|---|---|---|---|"]
            for rank, lead in enumerate(stats["call_list"], 1):
                rating = f"{lead['rating']} ({lead['review_count']})" if lead["rating"] is not None else "none"
                builds = "; ".join(f"{b['build']}: {', '.join(b['evidence'])}" for b in lead.get("builds", []))
                values = (rank, lead["company"], lead["score"], rating, lead["phone"], lead.get("website"),
                          lead["source_url"], builds)
                lines.append("| " + " | ".join(_md(value) for value in values) + " |")
            lines.append("")
    if report["problems"]:
        lines += ["## Problems", ""] + [f"- {_md(p)}" for p in report["problems"]] + [""]
    return "\n".join(lines)


def _parse_area(text: str) -> ps.Area:
    preset = AREAS.get(text.strip().lower())
    if preset is not None:
        return preset
    name, _, coords = text.partition(":")
    try:
        lat, lng, radius = (float(part) for part in coords.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(f"bad area {text!r}; use a preset or Name:lat,lng,radius_m") from None
    if not name.strip() or not (-90 <= lat <= 90 and -180 <= lng <= 180 and 0 < radius <= 50000):
        raise argparse.ArgumentTypeError(f"bad area {text!r}; use Name:lat,lng,radius_m")
    return ps.Area(name.strip(), lat, lng, radius)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="call the Places API (needs the key, uses budget)")
    mode.add_argument("--fixtures", type=Path, help="folder with places.json and pages.json (no network)")
    parser.add_argument("--gosom-csv", action="append", default=[], metavar="NICHE=PATH")
    parser.add_argument("--lane-csv", action="append", default=[], metavar="NICHE=PATH")
    parser.add_argument("--pages", type=Path, help="offline pages JSON for website checks")
    parser.add_argument("--niche", action="append", choices=sorted(local_scoring.NICHES))
    parser.add_argument("--area", action="append", type=_parse_area, help="Name:lat,lng,radius_m (default Cheras)")
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES, choices=(1, 2, 3))
    parser.add_argument("--date", default=date_cls.today().isoformat())
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--workbook", type=Path, help="daily workbook (default data/leads.xlsx or <out>/leads.xlsx)")
    parser.add_argument("--ledger", type=Path, help="offered ledger (default data/local-finder/offered.json)")
    parser.add_argument("--usage", type=Path, help="Places usage counter (default data/local-finder/places-usage.json)")
    parser.add_argument("--suppression", type=Path, help="suppression list (default data/local-finder/suppression.txt)")
    parser.add_argument("--sign-off", default="Your Name", help="name on the draft sign-off (default Your Name)")
    args = parser.parse_args(argv)

    try:
        date_cls.fromisoformat(args.date)
    except ValueError:
        print(f"Finder: bad --date {args.date!r}")
        return 2
    if not (args.live or args.fixtures or args.gosom_csv or args.lane_csv):
        print("Finder: choose --live, --fixtures DIR, --gosom-csv NICHE=PATH or --lane-csv NICHE=PATH")
        return 2
    if args.live and args.ledger:
        print("Finder: --ledger is for fixture or CSV runs; live runs always use the shared offered ledger")
        return 2
    if args.live and args.usage:
        print("Finder: --usage is for fixture runs; live runs always count in the shared usage file")
        return 2
    if args.workbook is None:
        args.workbook = ROOT / "data" / "leads.xlsx" if args.out is None and not args.fixtures else None
    if args.out is None:
        args.out = ROOT / "data" / ("local-finder-fixtures" if args.fixtures else "local-finder")
    if args.workbook is None:
        args.workbook = args.out / "leads.xlsx"
    day_dir = args.out / args.date
    paths = state_paths(args.out, fixtures=bool(args.fixtures))
    ledger_path = args.ledger or paths["ledger"]
    usage_path = args.usage or paths["usage"]
    suppression_path = args.suppression or paths["suppression"]
    if args.fixtures:
        data = (ROOT / "data").resolve()
        fixture_data = data / "local-finder-fixtures"
        live_state = STATE_DIR.resolve()
        destinations = {
            "out": (args.out, day_dir, *(day_dir / name for name in ("daily-top.json", "daily-top.md", "drafts.json"))),
            "ledger": (ledger_path, ledger_path.with_name(ledger_path.name + ".lock")),
            "usage": (usage_path, usage_path.with_name(usage_path.name + ".lock")),
            "workbook": (args.workbook, args.workbook.parent, *leads_workbook.companion_csv_paths(args.workbook).values()),
            "suppression": (suppression_path,),
        }
        for name, candidates in destinations.items():
            try:
                resolved = [path.resolve() for path in candidates]
            except (OSError, RuntimeError):
                print(f"Finder: cannot resolve fixture --{name}")
                return 2
            if any(
                path.is_relative_to(live_state)
                or (path.is_relative_to(data) and not path.is_relative_to(fixture_data))
                for path in resolved
            ):
                print(f"Finder: fixture --{name} cannot use the live state directory")
                return 2

    api_key = None
    if args.live:
        api_key = ps.load_api_key()
        if not api_key:
            print(f"Finder: no usable Places API key (missing or not a plain key). Set {ps.KEY_ENV} or store it "
                  f"in Windows Credential Manager "
                  f"as a generic credential named {ps.CRED_TARGET}.", file=sys.stderr)
            return 2

    niches = args.niche or list(local_scoring.NICHES)
    raw_sources: dict[str, list] = {}
    for flag, specs, reader in (("--gosom-csv", args.gosom_csv, gosom_import.read_gosom_csv),
                                ("--lane-csv", args.lane_csv, lane_import.read_lane_csv)):
        for spec in specs:
            niche, _, path = spec.partition("=")
            if niche not in local_scoring.NICHES or not path:
                print(f"Finder: bad {flag} {spec!r}; use NICHE=PATH with NICHE in {sorted(local_scoring.NICHES)}")
                return 2
            try:
                raw_sources.setdefault(niche, []).extend(reader(path, niche))
            except (OSError, ValueError) as error:
                print(f"Finder: cannot read {flag} ({type(error).__name__})")
                return 2
            if niche not in niches:
                niches.append(niche)
    if (args.gosom_csv or args.lane_csv) and not (args.live or args.fixtures) and not args.niche:
        niches = [n for n in niches if n in raw_sources]

    try:  # real data (live or a gosom CSV) is never listed without a readable suppression list
        suppressed = outreach.load_suppression(
            suppression_path, required=bool(args.suppression) or not args.fixtures or bool(args.gosom_csv or args.lane_csv))
    except (OSError, ValueError) as error:
        print(f"Finder: suppression list problem ({runner_core.truncate_diagnostic(error)}); "
              "create an empty file if there is none yet.")
        return 2

    search = None
    if args.fixtures:
        budget = ps.RequestBudget(usage_path)
        search = make_places_search(fixture_transport(args.fixtures / "places.json"), api_key=FIXTURE_KEY,
                                    budget=budget, max_pages=args.max_pages)
        fetch_page = offline_page_fetch(args.pages or (args.fixtures / "pages.json"))
    else:
        budget = ps.RequestBudget(usage_path)
        if args.live:
            search = make_places_search(ps.live_transport, api_key=api_key, budget=budget, max_pages=args.max_pages)
        if args.pages:
            fetch_page = offline_page_fetch(args.pages)
        else:
            from leads_run import check_public_url
            fetch_page = make_site_fetch(site_health.make_live_fetch(check_public_url))

    try:
        with ps.file_lock(ledger_path, LEDGER_LOCK_TIMEOUT, LedgerError):
            return _run_locked(args, day_dir, niches, search, fetch_page, ledger_path, suppressed, raw_sources,
                               budget)
    except LedgerError as error:
        print(f"Finder: offered ledger problem, nothing searched or listed: {error}")
        return 4


def _run_locked(args, day_dir, niches, search, fetch_page, ledger_path, suppressed, raw_sources, budget) -> int:
    """Select, publish and record today's list while holding the offered-ledger lock."""
    now = datetime.now(MALAYSIA)
    retention.sweep_lists(args.out, now.date(), keep_days=30)
    try:
        ledger = _load_ledger(ledger_path)
        if set(niches).issubset(ledger["days"].get(now.date().isoformat(), [])):
            print("Finder: every requested niche was listed today already (offered ledger)")
            return 3
        if (day_dir / "daily-top.json").exists():  # another run may have finished while we waited
            print(f"Finder: {day_dir / 'daily-top.json'} already exists; today's list was made already.")
            return 3
        report = find_daily(niches=niches, areas=args.area or [DEFAULT_AREA], search=search, fetch_page=fetch_page,
                            ledger_path=ledger_path, now=now, suppressed=suppressed, raw_sources=raw_sources,
                            commit=False, clock=lambda: datetime.now(MALAYSIA),
                            check_mx=(live_check_mx if args.pages is None
                                      and not args.fixtures else None))
    except LedgerError as error:
        print(f"Finder: offered ledger problem, nothing searched or listed: {error}")
        return 4
    ledger = report.pop("_ledger")
    workbook = report.pop("_workbook")
    attempts, successes = report.pop("_search_counts")
    if attempts and not successes and not any(raw_sources.values()):
        for item in report["problems"]:
            print(f"Finder: problem: {runner_core.truncate_diagnostic(item)}")
        print("Finder: no Places search succeeded; nothing listed, rerun later")
        return 5
    drafts = [
        draft
        for stats in report["niches"].values()
        for item in stats["top"]
        if (draft := local_drafts.draft_for(item, sign_off=args.sign_off)) is not None
    ]
    report = {"date": args.date, "drafts_count": len(drafts), **report}
    if search is not None:
        try:
            report["places_requests"] = budget.used(datetime.now(MALAYSIA))
        except ps.BudgetExceeded as error:
            report["problems"].append(str(error))
    day_dir.mkdir(parents=True, exist_ok=True)
    runner_core.atomic_write_json(
        day_dir / "drafts.json",
        {
            "date": args.date,
            "sent": 0,
            "status": "drafts need the owner's approval; nothing was sent",
            "drafts": drafts,
        },
    )
    (day_dir / "daily-top.md").write_text(render_markdown(report), encoding="utf-8")
    runner_core.atomic_write_json(day_dir / "daily-top.json", report)  # its presence means "done today"
    try:
        runner_core.atomic_write_json(ledger_path, ledger)  # only after the list exists
    except OSError as error:
        for name in ("daily-top.json", "daily-top.md", "drafts.json"):
            (day_dir / name).unlink(missing_ok=True)
        print(f"Finder: offered ledger not saved ({type(error).__name__}); today's list withdrawn, rerun later")
        return 6

    try:
        leads_workbook.update(workbook, args.workbook, keep=lambda row: not outreach.is_suppressed(
            {"email": row["email"], "website": row["website"], "phone": row["phone"]}, suppressed))
    except OSError as error:
        print(f"Finder: list, drafts and ledger saved; workbook not saved ({type(error).__name__})")
        return 9

    for niche, stats in report["niches"].items():
        print(f"Finder: {niche}: {len(stats['top'])} new today, {stats['emailable']} emailable, "
              f"{stats['qualified']} qualified of {stats['collected']} collected, {stats['no_email']} without email")
    for item in report["problems"]:
        print(f"Finder: problem: {runner_core.truncate_diagnostic(item)}")
    if "places_requests" in report:
        print(f"Finder: Places requests used today {report['places_requests']['day']}, "
              f"this month {report['places_requests']['month']} (cap {budget.monthly_cap})")
    print(f"Finder: wrote {day_dir / 'daily-top.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
