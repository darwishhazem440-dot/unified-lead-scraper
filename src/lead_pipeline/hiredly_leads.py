"""Collect Hiredly job listings that suggest manual-work hiring needs."""

import argparse
from datetime import datetime
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

from runner_core import (ExitCode, LockBusy, RunnerLock, RunFolder, SeenLedger,
                         atomic_write_json, format_problem_lines, run_sources)

DEFAULT_SOURCES = [
    'https://my.hiredly.com/jobs-in-admin-human-resources',
    'https://my.hiredly.com/jobs-in-customer-service',
    'https://my.hiredly.com/jobs-in-accounting-finance',
]
USER_AGENT = 'LeadsResearchBot/1.0 (public job listing collector)'
MAX_BYTES = 5 * 1024 * 1024


# Adapted from Internship/build/jobs.py: _HiredlyPage and parse_hiredly.
class _HiredlyPage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_data = False
        self.data = []

    def handle_starttag(self, tag, attrs):
        if tag == 'script' and dict(attrs).get('id') == '__NEXT_DATA__':
            self.in_data = True

    def handle_endtag(self, tag):
        if tag == 'script':
            self.in_data = False

    def handle_data(self, data):
        if self.in_data:
            self.data.append(data)


def parse_listing(html):
    parser = _HiredlyPage()
    parser.feed(html)
    parser.close()
    if not parser.data:
        return []
    payload = json.loads(''.join(parser.data))
    jobs = payload.get('props', {}).get('pageProps', {}).get('jobs') or []
    cards = []
    for job in jobs:
        if not job.get('id') or not job.get('title') or not job.get('slug'):
            continue
        url = 'https://my.hiredly.com/jobs/' + job['slug']
        job_type = job.get('jobType') or ''
        if isinstance(job_type, dict):
            job_type = job_type.get('title', '')
        cards.append({
            'id': 'hiredly:' + str(job['id']),
            'title': job['title'],
            'company': (job.get('company') or {}).get('name', ''),
            'location': ', '.join(part for part in (job.get('location'), job.get('stateRegion')) if part),
            'posted': (job.get('activeAt') or '')[:10],
            'url': url, 'job_type': job_type, 'source': 'Hiredly',
            'apply_route': job.get('externalJobUrl') or url,
        })
    return cards


_MANUAL = re.compile(r'\b(?:data entry|admin|administrative|administration|clerk|billing|'
                     r'receptionist|front desk|customer service|customer support|'
                     r'account assistant|accounts assistant)\b', re.I)
_INTERN = re.compile(r'\b(?:intern|internship)\b', re.I)


def is_manual_role(title):
    return bool(title and not _INTERN.search(title) and _MANUAL.search(title))


def _collect_roles(fetch, sources, now):
    def source_cards(url):
        cards = parse_listing(fetch(url))
        for card in cards:
            for field in ('company', 'url', 'title'):
                if not isinstance(card.get(field) or '', str):
                    raise ValueError(f'invalid {field} in listing')
        return cards

    cards, problems, code = run_sources(
        {url: lambda url=url: source_cards(url) for url in sources})
    role_items = []
    for card in cards:
        company = (card.get('company') or '').strip()
        url = (card.get('url') or '').strip()
        title = card.get('title') or ''
        if not company or not url or not is_manual_role(title):
            continue
        role_items.append({'company': company, 'source_url': url, 'title': title})
    return role_items, problems, code


def _collapse_companies(role_items, now):
    companies = {}
    for item in role_items:
        company = item['company']
        key = company.casefold()
        signal = 'hiring: ' + item['title']
        if key not in companies:
            companies[key] = {'company': company, 'source': 'hiredly', 'source_url': item['source_url'],
                              'collected_at': now.isoformat(), 'signals': [], 'industry': None,
                              'score': None, 'reasons': [], 'website': None, 'link_status': None}
        if signal not in companies[key]['signals']:
            companies[key]['signals'].append(signal)
    return list(companies.values())


def _collect(fetch, sources, now, ledger=None):
    role_items, problems, code = _collect_roles(fetch, sources, now)
    if ledger is not None:
        role_items = ledger.new_items(role_items, now)
    return _collapse_companies(role_items, now), problems, code


def collect(fetch, sources=DEFAULT_SOURCES, now=None, ledger=None):
    if now is None:
        now = datetime.now().astimezone()
    elif not isinstance(now, datetime):
        now = datetime.fromtimestamp(now).astimezone()
    leads, problems, _ = _collect(fetch, sources, now, ledger=ledger)
    return leads, problems


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _looks_challenged(text):
    return bool(re.search(r'(?i)(?:<title>\s*(?:just a moment|attention required|access denied)|'
                          r'cf-chl-|captcha|verify you are human|checking your browser)', text))


def default_fetch():
    opener = build_opener(_NoRedirect())
    last_request = {}
    robots_cache = {}

    def request(url):
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            raise ValueError('invalid URL')
        host = parsed.netloc.lower()
        delay = 6 - (time.monotonic() - last_request.get(host, float('-inf')))
        if delay > 0:
            time.sleep(delay)
        last_request[host] = time.monotonic()
        req = Request(url, headers={'User-Agent': USER_AGENT})
        try:
            with opener.open(req, timeout=30) as response:
                status = response.status
                body = response.read(MAX_BYTES + 1)
        except HTTPError as error:
            try:
                status = error.code
                body = error.read(MAX_BYTES + 1)
            finally:
                error.close()
        if len(body) > MAX_BYTES:
            raise ValueError('response exceeds 5 MB')
        text = body.decode('utf-8', errors='replace')
        if _looks_challenged(text):
            raise PermissionError('challenge page')
        return status, text

    def fetch(url):
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.netloc:
            raise ValueError('invalid URL')
        origin = f'{parts.scheme.lower()}://{parts.netloc.lower()}'
        if origin not in robots_cache:
            status, body = request(origin + '/robots.txt')
            if 200 <= status < 300:
                if re.search(r'(?i)<(?:!doctype\s+html|html|head|body)\b', body):
                    raise PermissionError('robots.txt returned HTML')
                rules = RobotFileParser()
                rules.parse(body.splitlines())
                robots_cache[origin] = rules
            elif 400 <= status < 500:
                robots_cache[origin] = None
            else:
                raise PermissionError(f'robots.txt returned HTTP {status}')
        rules = robots_cache[origin]
        if rules is not None and not rules.can_fetch(USER_AGENT, url):
            raise PermissionError('robots.txt disallows URL')
        status, text = request(url)
        if not 200 <= status < 300:
            raise OSError(f'HTTP {status}')
        return text

    return fetch


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=Path(__file__).resolve().parents[1] / 'data' / 'hiredly')
    args = parser.parse_args(argv)
    try:
        with RunnerLock(args.out / '.lock'):
            now = datetime.now().astimezone()
            with RunFolder(args.out / 'runs', now) as run:
                ledger = SeenLedger(args.out / 'seen.json')
                role_items, problems, code = _collect_roles(default_fetch(), DEFAULT_SOURCES, now)
                if ledger.problem:
                    problems.append(ledger.problem)
                total_companies = len(_collapse_companies(role_items, now))
                fresh_roles = ledger.new_items(role_items, now)
                new = _collapse_companies(fresh_roles, now)
                atomic_write_json(run.path / 'leads.json', new)
                ledger.save()
                seen_count = max(0, total_companies - len(new))
                run.receipt.update(new_leads=len(new), seen_leads=seen_count, problems=problems)
            print(f'Hiredly: {len(new)} new, {seen_count} seen, {len(problems)} problems')
            for line in format_problem_lines(problems):
                print(line)
            return code
    except LockBusy:
        print('Hiredly: another run holds the lock')
        return ExitCode.BUSY


if __name__ == '__main__':
    raise SystemExit(main())
