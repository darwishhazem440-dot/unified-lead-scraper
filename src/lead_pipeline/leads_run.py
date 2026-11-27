"""CLI entry point for the local leads pipeline and daily outbox generation."""

import argparse
from datetime import date as date_cls, datetime
import ipaddress
import json
from pathlib import Path
import re
import socket
import sys
from urllib.parse import urlsplit

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import apollo_cdp_leads  # noqa: E402
import csv_import  # noqa: E402
import hiredly_leads  # noqa: E402
import lead_schema  # noqa: E402
import mail_dns  # noqa: E402
import obscura_fetch  # noqa: E402
import outreach  # noqa: E402
import pipeline  # noqa: E402
import runner_core  # noqa: E402
import scoring  # noqa: E402
import site_health  # noqa: E402

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _default_resolve(host: str, port: int | None) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port)
    except OSError as error:
        raise ValueError(f"cannot resolve host {host!r}: {error}") from error
    return [item[4][0] if isinstance(item, tuple) else str(item) for item in infos]


def check_public_url(url: str, resolve=None) -> None:
    """Validate that url is an http/https public domain URL whose DNS records resolve only to global IPs."""
    if not isinstance(url, str):
        raise ValueError("URL must be a string")
    text = url.strip()
    if not text or any(ch.isspace() for ch in text):
        raise ValueError(f"invalid URL: {url!r}")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as error:
        raise ValueError(f"invalid URL: {url!r}") from error

    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError(f"unsupported scheme: {parts.scheme!r}")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("URL must not contain userinfo")
    if port not in (None, 80, 443):
        raise ValueError(f"disallowed port: {port}")

    host = parts.hostname
    if not host:
        raise ValueError("URL has no host")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError(f"IP literal host not allowed: {host!r}")
    if host.rstrip(".").rsplit(".", 1)[-1].isdigit():
        raise ValueError(f"numeric host not allowed: {host!r}")

    resolver = _default_resolve if resolve is None else resolve
    try:
        resolved = list(resolver(host, port))
    except OSError as error:
        raise ValueError(f"cannot resolve host {host!r}: {error}") from error
    if not resolved:
        raise ValueError(f"no addresses resolved for {host!r}")

    for entry in resolved:
        addr_str = entry[4][0] if isinstance(entry, tuple) else str(entry)
        ip = ipaddress.ip_address(addr_str)
        if not ip.is_global:
            raise ValueError(f"non-global address {addr_str!r} for {host!r}")


def _is_valid_sent_log(entries) -> bool:
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, dict):
            return False
        if not all(isinstance(entry.get(k), str) and entry.get(k) for k in ("lead_id", "to", "date")):
            return False
    return True


def _parse_date(value: str) -> date_cls:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"invalid date (expected YYYY-MM-DD): {value!r}")
    try:
        return date_cls.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"invalid calendar date: {value!r}") from error


def _make_fixture_collector(fixture_path: Path):
    def collect_fixture():
        data = json.loads(fixture_path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("fixture must contain a JSON list of raw leads")
        return data

    return collect_fixture


def _make_offline_fetch(pages_path: Path):
    pages = json.loads(pages_path.read_text(encoding="utf-8"))
    if not isinstance(pages, dict):
        raise ValueError("pages file must contain a JSON object mapping URL to HTML")

    def fetch(url: str) -> str:
        if url not in pages:
            raise OSError(f"URL not in offline pages fixture: {url}")
        return str(pages[url])

    return fetch


def _with_health(enrich, health_fetch, year: int):
    """Add homepage health and MX signals to the updates of enrich for leads with an own website."""
    def enrich_with_health(lead: dict) -> dict:
        error = None
        try:
            updates = dict(enrich(lead) or {})
        except (ValueError, OSError) as exc:
            updates = {}
            error = exc

        website = updates.get("website") or lead.get("website")
        raw_domain = updates.get("domain") or lead.get("domain") or ""
        if updates.get("website") and not updates.get("domain"):
            raw_domain = urlsplit(website).hostname or ""
        domain = lead_schema.normalize_domain(raw_domain)

        if not website or not domain or lead_schema.is_shared_host(domain):
            if error is not None:
                raise error
            return updates

        extra = site_health.health_signals(site_health.check_site(website, health_fetch, year))
        try:
            extra.append(mail_dns.mx_signal(mail_dns.lookup_mx(domain, mail_dns.default_get_json)))
        except (ValueError, OSError):
            pass
        signals = list(updates.get("signals") or [])
        for signal in extra:
            if signal not in signals:
                signals.append(signal)
        updates["signals"] = signals

        if error is not None:
            if updates["signals"]:
                return pipeline.PartialUpdates({"signals": updates["signals"]}, error)
            raise error

        return updates

    return enrich_with_health


def main(argv=None) -> int:
    """Run collectors, pipeline stages, daily batch generation, and CSV export."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Root data directory")
    parser.add_argument(
        "--date",
        default=datetime.now().astimezone().date().isoformat(),
        help="Batch date in YYYY-MM-DD format (default: today local)",
    )
    parser.add_argument("--fixture", type=Path, help="JSON file containing a list of raw leads")
    parser.add_argument(
        "--hiredly",
        action="store_true",
        help="Collect live leads from Hiredly public listings",
    )
    parser.add_argument(
        "--import-csv",
        type=Path,
        action="append",
        help="Import company leads from harvester CSV export (repeatable)",
    )
    parser.add_argument(
        "--max-employees",
        type=int,
        default=csv_import.DEFAULT_MAX_EMPLOYEES,
        help=f"Maximum company employee count for CSV import (default: {csv_import.DEFAULT_MAX_EMPLOYEES})",
    )
    parser.add_argument(
        "--apollo",
        action="store_true",
        help="Collect live leads from active Apollo browser session via CDP port 9222",
    )
    parser.add_argument(
        "--apollo-port",
        type=int,
        default=9222,
        help="CDP port for Apollo browser session (default: 9222)",
    )
    parser.add_argument(
        "--apollo-max",
        type=int,
        default=25,
        help="Maximum leads to collect per Apollo run (default: 25)",
    )

    enrich_group = parser.add_mutually_exclusive_group()
    enrich_group.add_argument(
        "--pages",
        type=Path,
        help="Offline JSON mapping of {url: html} for site enrichment",
    )
    enrich_group.add_argument(
        "--live-enrich",
        action="store_true",
        help="Enrich lead websites over the live network",
    )
    enrich_group.add_argument(
        "--obscura",
        type=Path,
        metavar="EXE",
        help="Enrich homepages rendered by a local obscura.exe (fetch --dump html; never --stealth)",
    )
    parser.add_argument(
        "--health",
        action="store_true",
        help="With --live-enrich or --obscura: also run the homepage health check and MX lookup",
    )

    parser.add_argument(
        "--suppression",
        type=Path,
        default=None,
        help="Suppression list file (default: <root>/suppression.txt)",
    )
    parser.add_argument(
        "--cap",
        type=int,
        default=outreach.DEFAULT_CAP,
        help=f"Daily send cap (default: {outreach.DEFAULT_CAP})",
    )
    parser.add_argument(
        "--sign-off",
        default="KedaiWeb",
        help="Sign-off name for rendered drafts (default: KedaiWeb)",
    )
    parser.add_argument(
        "--privacy-notice-url",
        default=None,
        help="Optional PDPA privacy notice URL included in rendered drafts",
    )

    args = parser.parse_args(argv)

    if args.obscura is not None:
        parser.error("--obscura is disabled: the renderer cannot SSRF-check redirects and subresources")
    if args.privacy_notice_url is not None and (
        not lead_schema.is_http_url(args.privacy_notice_url)
        or any(ch in args.privacy_notice_url for ch in "{}[]")
    ):
        parser.error(f"invalid --privacy-notice-url: {args.privacy_notice_url!r}")
    if not args.fixture and not args.hiredly and not args.import_csv and not args.apollo:
        parser.error("at least one of --fixture, --hiredly, --import-csv, or --apollo is required")
    if args.health and not (args.live_enrich or args.obscura is not None):
        parser.error("--health needs --live-enrich or --obscura")

    try:
        parsed_date = _parse_date(args.date)
    except argparse.ArgumentTypeError as error:
        parser.error(str(error))

    root = Path(args.root)
    date_str = parsed_date.isoformat()
    suppression_explicit = args.suppression is not None
    suppression_path = Path(args.suppression) if suppression_explicit else (root / "suppression.txt")
    is_live = bool(
        args.hiredly
        or args.apollo
        or args.obscura is not None
        or (args.live_enrich and not args.fixture)
    )

    try:
        suppressed = outreach.load_suppression(suppression_path, required=suppression_explicit or is_live)
    except (ValueError, OSError) as error:
        print(f"Leads: suppression error: {runner_core.truncate_diagnostic(error)}")
        return int(runner_core.ExitCode.FAILED)

    ledger_problems: list[str] = []
    collectors = {}
    if args.fixture:
        collectors["fixture"] = _make_fixture_collector(Path(args.fixture))
    if args.hiredly:
        def _collect_hiredly():
            ledger = runner_core.SeenLedger(root / "seen.json")
            now_dt = datetime.now().astimezone()
            fresh, collect_problems = hiredly_leads.collect(
                hiredly_leads.default_fetch(),
                now=now_dt,
                ledger=ledger,
            )
            ledger.save()
            if ledger.problem:
                ledger_problems.append(ledger.problem)
            if collect_problems:
                ledger_problems.extend(collect_problems)
            return fresh

        collectors["hiredly"] = _collect_hiredly
    if args.import_csv:
        try:
            raws, import_report = csv_import.import_files(
                args.import_csv,
                max_employees=args.max_employees,
            )
        except (ValueError, OSError) as error:
            print(f"Leads: import error: {runner_core.truncate_diagnostic(error)}")
            return int(runner_core.ExitCode.FAILED)
        skipped_text = (
            ", ".join(f"{reason}={count}" for reason, count in import_report["skipped"].items())
            or "none"
        )
        dropped_text = ", ".join(import_report["personal_fields_dropped"]) or "none"
        print(
            f"Import: {import_report['rows']} rows -> {import_report['leads']} leads; "
            f"skipped {skipped_text}; personal fields dropped: {dropped_text}"
        )
        collectors["csv-import"] = lambda: raws
    if args.apollo:
        collectors["apollo"] = lambda: apollo_cdp_leads.collect(
            port=args.apollo_port,
            max_leads=args.apollo_max,
        )[0]

    fetch = None
    if args.pages is not None:
        fetch = _make_offline_fetch(Path(args.pages))
    elif args.live_enrich:
        raw_fetch = hiredly_leads.default_fetch()

        def fetch(url: str) -> str:
            check_public_url(url)
            return raw_fetch(url)
    elif args.obscura is not None:
        try:
            fetch = obscura_fetch.make_obscura_fetch(args.obscura, check_url=check_public_url)
        except FileNotFoundError as error:
            print(f"Leads: obscura error: {runner_core.truncate_diagnostic(error)}")
            return int(runner_core.ExitCode.FAILED)

    enrich = None
    if fetch is not None:
        site_enricher = pipeline.make_site_enricher(fetch, year=parsed_date.year)
        enrich = csv_import.make_domain_check_enricher(fetch, parsed_date.year, site_enricher)
        if args.health:
            enrich = _with_health(enrich, site_health.make_live_fetch(check_public_url), parsed_date.year)
    def draft_fn(lead):
        return outreach.make_draft(
            lead,
            suppressed,
            sign_off=args.sign_off,
            privacy_notice_url=args.privacy_notice_url,
        )

    summary = pipeline.run_pipeline(
        root,
        collectors,
        enrich=enrich,
        score=scoring.score_lead,
        draft=draft_fn,
        suppressed=suppressed,
        skip_suppressed_enrich=bool(args.live_enrich and not args.fixture),
    )

    if summary["exit_code"] == runner_core.ExitCode.BUSY:
        print("Leads: another run holds the lock")
        return int(summary["exit_code"])

    try:
        with runner_core.RunnerLock(root / ".outbox.lock"):
            sent_log, sent_problem = runner_core.load_json(root / "sent-log.json", [])
            if sent_problem is None and not _is_valid_sent_log(sent_log):
                sent_problem = "sent-log.json: each entry must be a dict with string lead_id, to, and date"
            if sent_problem is not None:
                print(f"Leads: sent-log error: {runner_core.truncate_diagnostic(sent_problem)}")
                return int(runner_core.ExitCode.FAILED)

            store = pipeline.LeadStore(root)
            batch = outreach.build_batch(
                store.leads.values(),
                date_str,
                cap=args.cap,
                sent_log=sent_log,
                suppressed=suppressed,
            )

            problems = [*ledger_problems, *(summary.get("problems") or [])]
            paths = None
            try:
                paths = outreach.write_batch(batch, root / "outbox")
            except OSError as error:
                problems.append(f"outbox: {runner_core.truncate_diagnostic(error)}")

            try:
                pipeline.export_csv(list(store.leads.values()), root / "leads.csv")
            except OSError as error:
                problems.append(f"csv: {runner_core.truncate_diagnostic(error)}")
    except runner_core.LockBusy:
        print("Leads: another run holds the lock")
        return int(runner_core.ExitCode.BUSY)

    exit_code = summary["exit_code"]
    if exit_code != runner_core.ExitCode.FAILED and problems:
        exit_code = runner_core.ExitCode.PARTIAL

    print(
        f"Leads: {summary['new']} new, {summary['drafted']} drafted, "
        f"{len(batch['items'])} in batch, {len(batch['skipped'])} skipped, "
        f"{len(problems)} problems"
    )
    for line in runner_core.format_problem_lines(problems):
        print(line)
    morning_list = paths["morning_list"] if paths is not None else (root / "outbox" / date_str / "morning-list.md")
    print(f"Morning list: {morning_list}")
    return int(exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
