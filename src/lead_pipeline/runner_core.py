"""Dependency-free primitives for isolated, repeatable collection runs."""

import json
import errno
import os
from pathlib import Path
import secrets
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from enum import IntEnum
from urllib.parse import urlsplit, urlunsplit


class LockBusy(Exception):
    """Another run owns the lock."""


@contextmanager
def _lock_guard(path):
    # Keep the guard file: unlinking it would let waiters lock different inodes.
    guard = path.with_name(path.name + '.guard')
    with guard.open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b'0')
                handle.flush()
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    time.sleep(0.01)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class RunnerLock:
    def __init__(self, path, stale_after=3600):
        self.path = Path(path)
        self.stale_after = stale_after
        self.token = secrets.token_hex(16)

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _lock_guard(self.path):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime < self.stale_after:
                        raise LockBusy(str(self.path))
                except FileNotFoundError:
                    pass
                self.path.unlink(missing_ok=True)
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    json.dump({'pid': os.getpid(), 'token': self.token}, handle)
            except BaseException:
                self.path.unlink(missing_ok=True)
                raise
        return self

    def __exit__(self, exc_type, exc, tb):
        with _lock_guard(self.path):
            try:
                with self.path.open(encoding='utf-8') as handle:
                    owner = json.load(handle)
                if isinstance(owner, dict) and owner.get('token') == self.token:
                    self.path.unlink(missing_ok=True)
            except (FileNotFoundError, json.JSONDecodeError, UnicodeError):
                pass
        return False


def atomic_write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.' + path.name + '.', suffix='.tmp',
                                         delete=False) as handle:
            temp_path = Path(handle.name)
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def load_json(path, default):
    path = Path(path)
    try:
        with path.open(encoding='utf-8') as handle:
            value = json.load(handle)
        if type(value) is not type(default):
            raise ValueError('unexpected top-level type')
        return value, None
    except FileNotFoundError:
        return default, None
    except (ValueError, UnicodeError) as error:
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '-' + secrets.token_hex(4)
        quarantine = path.with_name(path.name + '.corrupt-' + stamp)
        path.rename(quarantine)
        return default, f'{path.name}: corrupt JSON quarantined as {quarantine.name}: {error}'


def _canonical_url(url):
    parts = urlsplit(url)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip('/'), '', ''))


def _timestamp(now):
    return now.timestamp() if isinstance(now, datetime) else float(now)


class SeenLedger:
    def __init__(self, path, window_days=30):
        self.path = Path(path)
        self.window = window_days * 86400
        self.entries, self.problem = load_json(self.path, {})

    def new_items(self, items, now):
        current = _timestamp(now)
        urls = self.entries.setdefault('urls', {})
        roles = self.entries.setdefault('roles', {})
        result = []
        for item in items:
            url = _canonical_url(item.get('source_url') or '')
            company = (item.get('company') or '').strip().casefold()
            titles = [item['title']] if item.get('title') else [
                s[8:] for s in item.get('signals', []) if s.startswith('hiring: ')]
            role_keys = [json.dumps([company, title.strip().casefold()], ensure_ascii=False)
                         for title in titles if company and title.strip()]
            duplicate = (url and url in urls) or any(
                role in roles and current - roles[role] <= self.window
                for role in role_keys)
            if duplicate:
                continue
            result.append(item)
            if url:
                urls[url] = current
            for role in role_keys:
                roles[role] = current
        return result

    def save(self):
        atomic_write_json(self.path, self.entries)


class RunFolder:
    def __init__(self, root, now):
        self.root = Path(root)
        self.now = now if isinstance(now, datetime) else datetime.fromtimestamp(now)
        self.path = None
        self.receipt = {}

    def __enter__(self):
        self.root.mkdir(parents=True, exist_ok=True)
        name = self.now.strftime('%Y%m%d-%H%M%S')
        number = 0
        while True:
            candidate = self.root / (name if number == 0 else f'{name}-{number}')
            try:
                candidate.mkdir()
                self.path = candidate
                return self
            except FileExistsError:
                number += 1

    def __exit__(self, exc_type, exc, tb):
        self.receipt['status'] = 'crashed' if exc_type else 'ok'
        if exc_type:
            self.receipt['error'] = truncate_diagnostic(f'{exc_type.__name__}: {exc}')
        atomic_write_json(self.path / 'receipt.json', self.receipt)
        return False


class Budget:
    def __init__(self, seconds, clock=time.monotonic):
        self.clock = clock
        self.deadline = clock() + seconds

    def expired(self):
        return self.clock() >= self.deadline


def truncate_diagnostic(text, limit=300):
    return ' '.join(str(text).split()).replace('|', r'\|')[:max(0, limit)]


def format_problem_lines(problems, cap=17):
    problems = list(problems)
    lines = problems[:cap]
    if len(problems) > cap:
        lines.append(f'... {len(problems) - cap} more')
    return lines


class ExitCode(IntEnum):
    OK = 0
    PARTIAL = 1
    FAILED = 2
    BUSY = 3


def run_sources(sources):
    items, problems = [], []
    for name, source in sources.items():
        try:
            items.extend(list(source()))
        except Exception as error:
            problems.append(f'{name}: {truncate_diagnostic(error)}')
    code = (ExitCode.OK if not problems else
            ExitCode.FAILED if len(problems) == len(sources) else ExitCode.PARTIAL)
    return items, problems, code
