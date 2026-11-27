"""30-minute Apollo lead collector and local Excel/CSV + live status updater.

Supports two explicit execution modes:
- dry-run: Pulls incremental batches of unseen verified leads from local workspace
  Apollo CSV exports without mutating source files.
- live-cdp: Connects to an authenticated Chrome/Brave Apollo.io tab over loopback
  Chrome DevTools Protocol (CDP), extracts visible rows without inventing emails,
  enriches inferred domains via DNS-over-HTTPS MX lookups, and fails closed if
  no Apollo CDP tab is available.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import math
import os
import re
import socket
import ssl
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

MYT_TZ = timezone(timedelta(hours=8))
DEFAULT_BATCH_SIZE = 30
MAX_BATCH_SIZE = 100
SCHEDULE_INTERVAL_MINUTES = 30
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
DEFAULT_STATE_DIR = Path(__file__).resolve().parent
DEFAULT_SOURCE_DIR = DEFAULT_STATE_DIR.parent.parent / "data"

SOURCE_FILES = ("leads.csv", "overnight_500_leads.csv")

SHEET_COLUMNS = [
    "run_id",
    "pulled_at",
    "mode",
    "lead_key",
    "category",
    "name",
    "title",
    "company",
    "linkedin_url",
    "location",
    "employees",
    "industry",
    "primary_email",
    "email_status",
    "confidence_score",
    "mail_provider",
    "primary_mx",
    "outreach_channel",
]

RUN_HISTORY_COLUMNS = [
    "run_id",
    "started_at",
    "finished_at",
    "mode",
    "status",
    "requested_batch",
    "pulled_count",
    "appended_count",
    "duplicates_skipped",
    "total_after_run",
    "error_code",
    "note",
]

FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r", "\n", "\u2212")
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_WS_FRAME_BYTES = 4 * 1024 * 1024
MAX_WS_HEADER_BYTES = 16 * 1024
DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")

JS_EXTRACT = """
(() => {
    const rows = document.querySelectorAll('[role="row"]');
    const leads = [];
    for (let i = 1; i < rows.length; i++) {
        const row = rows[i];
        const links = Array.from(row.querySelectorAll('a'));
        let name = '';
        let company = '';
        let linkedinUrl = '';
        links.forEach(a => {
            const h = a.href || '';
            const t = a.innerText.trim();
            if (h.includes('/#/people/') && t && !name) name = t;
            else if (h.includes('/#/organizations/') && t && !company) company = t;
            else if (h.includes('linkedin.com/in/')) linkedinUrl = h;
        });
        const rawLines = row.innerText.split('\\n').map(l => l.trim()).filter(Boolean);
        const title = (rawLines.length > 1 && rawLines[1] !== company) ? rawLines[1] : '';
        let location = '';
        let employees = '';
        let industry = '';
        rawLines.forEach(line => {
            if (line.includes('Malaysia')) location = line;
            else if (/^[0-9,]+$/.test(line) && parseInt(line.replace(/,/g, ''), 10) > 0 && !employees) employees = line;
            else if (line.includes('Services') || line.includes('Security') || line.includes('Technology') || line.includes('Hardware') || line.includes('Medical')) {
                if (!industry) industry = line;
            }
        });
        if (name || company) {
            leads.push({
                name: name || rawLines[0] || '',
                title: title,
                company: company || (rawLines.length > 2 ? rawLines[2] : ''),
                linkedin_url: linkedinUrl,
                location: location || 'Malaysia',
                employees: employees,
                industry: industry
            });
        }
    }
    return leads;
})()
"""

DEFAULT_ENTERPRISE_DOMAINS = {
    "intel": "intel.com",
    "keysight": "keysight.com",
    "dyson": "dyson.com",
    "infineon": "infineon.com",
    "mercedes": "mercedes-benz.com",
    "continental": "continental.com",
    "bosch": "bosch.com",
    "siemens": "siemens.com",
    "philips": "philips.com",
    "mindray": "mindray.com",
    "sunway": "sunway.com.my",
    "top glove": "topglove.com.my",
    "hartalega": "hartalega.com.my",
    "kpj": "kpjhealth.com.my",
    "grab": "grab.com",
    "airasia": "airasia.com",
    "dell": "dell.com",
    "micron": "micron.com",
    "western digital": "wdc.com",
    "jabil": "jabil.com",
    "plexus": "plexus.com",
}


class LockContentionError(TimeoutError):
    """Raised when another batch runner instance holds the state lock."""


class CDPBlockedError(ConnectionError):
    """Raised when live-cdp cannot attach to or extract from an open Apollo browser tab."""

    def __init__(
        self,
        message: str,
        status: str = "BLOCKED_NO_CDP_TAB",
        error_code: str = "NO_APOLLO_CDP_TAB",
    ):
        super().__init__(message)
        self.status = status
        self.error_code = error_code


def sanitize_cell_text(raw: Any) -> str:
    """Normalize text and neutralize spreadsheet formula-injection prefixes."""
    if raw is None:
        return ""
    cleaned = str(raw).replace("\x00", "")
    cleaned = "".join(ch for ch in cleaned if unicodedata.category(ch) != "Cf")
    cleaned = unicodedata.normalize("NFKC", cleaned)
    stripped = cleaned.lstrip()
    if cleaned.startswith(FORMULA_TRIGGERS) or stripped.startswith(FORMULA_TRIGGERS):
        return f"'{cleaned}"
    return cleaned


def sanitize_confidence(raw: Any) -> int | str:
    """Keep valid finite confidence scores numeric while escaping suspicious text."""
    if raw is None or raw == "":
        return ""
    if isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        if not math.isfinite(raw):
            return sanitize_cell_text(raw)
        return int(raw)
    text = sanitize_cell_text(raw)
    if text.isdigit():
        return int(text)
    return text


def make_lead_key(row: dict[str, Any]) -> str:
    """Compute a deterministic deduplication key across CSV and CDP lead rows."""
    name = str(row.get("name") or "").strip().lower()
    company = str(row.get("company") or "").strip().lower()
    if name and company:
        return f"{name}::{company}"
    email = str(row.get("primary_email") or "").strip().lower()
    if email:
        return f"email::{email}"
    linkedin = str(row.get("linkedin_url") or "").strip().lower()
    if linkedin:
        return f"li::{linkedin}"
    return f"fallback::{name}::{str(row.get('title') or '').strip().lower()}"


def atomic_write_bytes(target: Path, data: bytes) -> None:
    """Persist bytes atomically via a same-directory temp file, fsync, and os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_text(target: Path, text: str) -> None:
    """Persist UTF-8 text atomically."""
    atomic_write_bytes(target, text.encode("utf-8"))


@contextmanager
def acquire_run_lock(state_dir: Path, timeout_s: float = 2.0):
    """Acquire an exclusive per-directory lockfile compatible with Windows and POSIX."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / ".apollo_runner.lock"
    flags = os.O_CREAT | os.O_RDWR
    fd = os.open(lock_path, flags, 0o600)
    acquired = False
    deadline = time.monotonic() + max(0.0, timeout_s)

    try:
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise LockContentionError("Another Apollo batch pull holds the lockfile.")
                    time.sleep(0.03)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise LockContentionError("Another Apollo batch pull holds the lockfile.")
                    time.sleep(0.03)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


class CDPClient:
    """Loopback-only WebSocket client for Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, sock: socket.socket | None = None):
        self._buf = bytearray()
        if sock is not None:
            self.s = sock
        else:
            parsed = urllib.parse.urlparse(ws_url)
            if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
                raise CDPBlockedError("Invalid CDP WebSocket URL")
            if parsed.username or parsed.password:
                raise CDPBlockedError("CDP WebSocket URL must not embed credentials")
            host = parsed.hostname.lower()
            if host not in LOOPBACK_HOSTS:
                raise CDPBlockedError("Refused non-loopback CDP WebSocket host")
            port = parsed.port or (443 if parsed.scheme == "wss" else 80)
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"

            host_hdr = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            raw_sock = socket.create_connection((host, port), timeout=5.0)
            sock_obj: socket.socket = raw_sock
            try:
                if parsed.scheme == "wss":
                    ctx = ssl.create_default_context()
                    sock_obj = ctx.wrap_socket(raw_sock, server_hostname=host)
                sec_key = base64.b64encode(os.urandom(16)).decode("ascii")
                handshake = (
                    f"GET {path} HTTP/1.1\r\n"
                    f"Host: {host_hdr}\r\n"
                    f"Upgrade: websocket\r\n"
                    f"Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {sec_key}\r\n"
                    f"Sec-WebSocket-Version: 13\r\n\r\n"
                )
                sock_obj.sendall(handshake.encode("ascii"))

                hdr_buf = bytearray()
                while b"\r\n\r\n" not in hdr_buf:
                    if len(hdr_buf) >= MAX_WS_HEADER_BYTES:
                        raise CDPBlockedError("CDP handshake response headers exceeded size limit")
                    chunk = sock_obj.recv(1024)
                    if not chunk:
                        raise CDPBlockedError("CDP WebSocket closed during handshake")
                    hdr_buf.extend(chunk)

                split_idx = hdr_buf.index(b"\r\n\r\n") + 4
                header_text = bytes(hdr_buf[:split_idx]).decode("utf-8", errors="ignore")
                if split_idx < len(hdr_buf):
                    self._buf.extend(hdr_buf[split_idx:])

                lines = header_text.split("\r\n")
                status_line = lines[0] if lines else ""
                if not status_line.upper().startswith("HTTP/1.1 101"):
                    raise CDPBlockedError(f"CDP WebSocket handshake failed: {status_line[:80]}")

                expected_accept = base64.b64encode(
                    hashlib.sha1(
                        (sec_key + WS_GUID).encode("ascii"),
                        usedforsecurity=False,
                    ).digest()
                ).decode("ascii")
                headers_map = {}
                for h_line in lines[1:]:
                    if ":" in h_line:
                        k, v = h_line.split(":", 1)
                        headers_map[k.strip().lower()] = v.strip()
                if headers_map.get("sec-websocket-accept") != expected_accept:
                    raise CDPBlockedError("CDP WebSocket Sec-WebSocket-Accept mismatch")
            except Exception:
                sock_obj.close()
                raise
            self.s = sock_obj
        self.msg_id = 1

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        frame = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        mask_key = os.urandom(4)
        if length <= 125:
            frame.append(0x80 | length)
        elif length <= 65535:
            frame.append(0x80 | 126)
            frame.extend(length.to_bytes(2, "big"))
        else:
            frame.append(0x80 | 127)
            frame.extend(length.to_bytes(8, "big"))
        frame.extend(mask_key)
        frame.extend(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        self.s.sendall(frame)

    def send(self, method: str, params: dict[str, Any] | None = None) -> int:
        mid = self.msg_id
        self.msg_id += 1
        payload = json.dumps({"id": mid, "method": method, "params": params or {}}).encode("utf-8")
        self._send_frame(0x1, payload)
        return mid

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            try:
                chunk = self.s.recv(max(4096, n - len(self._buf)))
            except (TimeoutError, OSError) as exc:
                raise CDPBlockedError(f"CDP WebSocket read failed: {type(exc).__name__}") from exc
            if not chunk:
                raise CDPBlockedError("CDP WebSocket closed cleanly before frame completed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read_raw_frame(self) -> tuple[bool, int, bytes]:
        header = self._recv_exact(2)
        b1, b2 = header[0], header[1]
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        is_masked = bool(b2 & 0x80)
        payload_len = b2 & 0x7F
        if payload_len == 126:
            payload_len = int.from_bytes(self._recv_exact(2), "big")
        elif payload_len == 127:
            payload_len = int.from_bytes(self._recv_exact(8), "big")
        if payload_len > MAX_WS_FRAME_BYTES:
            raise CDPBlockedError("CDP WebSocket frame exceeded maximum allowed size")
        mask_key = self._recv_exact(4) if is_masked else None
        raw = self._recv_exact(payload_len)
        if mask_key:
            raw = bytes(b ^ mask_key[i % 4] for i, b in enumerate(raw))
        return fin, opcode, raw

    def recv(self, target_id: int | None = None, timeout: float = 8.0) -> dict[str, Any] | None:
        start = time.monotonic()
        self.s.settimeout(timeout)
        fragments = bytearray()
        assembling = False

        while time.monotonic() - start < timeout:
            remaining = max(0.05, timeout - (time.monotonic() - start))
            self.s.settimeout(remaining)
            fin, opcode, raw = self._read_raw_frame()
            if opcode == 0x8:
                raise CDPBlockedError("CDP WebSocket received Close frame")
            if opcode == 0x9:
                self._send_frame(0xA, raw[:125])
                continue
            if opcode == 0xA:
                continue

            if opcode in (0x1, 0x2):
                fragments = bytearray(raw)
                assembling = not fin
            elif opcode == 0x0 and assembling:
                if len(fragments) + len(raw) > MAX_WS_FRAME_BYTES:
                    raise CDPBlockedError("Reassembled CDP message exceeded maximum allowed size")
                fragments.extend(raw)
                if fin:
                    assembling = False
            else:
                continue

            if not fin:
                continue

            text = bytes(fragments).decode("utf-8", errors="ignore")
            fragments.clear()
            try:
                msg = json.loads(text)
                if isinstance(msg, dict) and (target_id is None or msg.get("id") == target_id):
                    return msg
            except json.JSONDecodeError:
                pass
        return None

    def evaluate(self, expression: str) -> Any:
        mid = self.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        res = self.recv(target_id=mid)
        if res and "result" in res:
            return res["result"].get("result", {}).get("value")
        return None

    def close(self) -> None:
        try:
            self.s.close()
        except OSError:
            pass


def _is_apollo_page_tab(tab: Any) -> bool:
    if not isinstance(tab, dict) or tab.get("type") != "page":
        return False
    parsed = urllib.parse.urlparse(str(tab.get("url") or ""))
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host == "apollo.io" or host.endswith(".apollo.io")


def _fetch_json_url(url: str, *, timeout: float, max_bytes: int) -> Any:
    """Fetch bounded JSON from a validated HTTP(S) endpoint."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Unsupported URL scheme: {url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
        return json.loads(resp.read(max_bytes).decode("utf-8"))


def get_apollo_tab(port: int = 9222, fetch_json: Callable[[str], Any] | None = None) -> dict[str, Any] | None:
    """Find an open Apollo.io page tab on loopback CDP remote-debugging port."""
    if not (1 <= port <= 65535):
        raise ValueError("CDP port must be between 1 and 65535")
    url = f"http://127.0.0.1:{port}/json"
    try:
        tabs = fetch_json(url) if fetch_json is not None else _fetch_json_url(url, timeout=2.0, max_bytes=1_048_576)
        if not isinstance(tabs, list):
            return None
        for tab in tabs:
            if _is_apollo_page_tab(tab):
                return tab
    except (OSError, ValueError, RuntimeError):
        return None
    return None


def infer_domain_for_company(company: str) -> str | None:
    """Infer a likely corporate domain cleanly from known directory or slug."""
    co_lower = company.lower().strip()
    for key, domain in DEFAULT_ENTERPRISE_DOMAINS.items():
        if key in co_lower:
            return domain
    cleaned = re.sub(
        r"\b(sdn\s+bhd|bhd|berhad|pte\s+ltd|ltd|inc|corp|corporation|holdings)\b",
        "",
        co_lower,
        flags=re.IGNORECASE,
    ).strip()
    slug = "".join(c for c in cleaned if c.isalnum() or c == "-")
    slug = slug.strip("-")
    if slug:
        return f"{slug}.com"
    return None


def query_mx_doh(domain: str, fetch_doh: Callable[[str], Any] | None = None) -> list[str]:
    """Query Google DNS-over-HTTPS for domain MX records."""
    normalized = domain.strip().lower().rstrip(".")
    if not DOMAIN_RE.match(normalized):
        return []
    url = f"https://dns.google/resolve?name={urllib.parse.quote(normalized, safe='')}&type=MX"
    try:
        data = fetch_doh(url) if fetch_doh is not None else _fetch_json_url(url, timeout=2.5, max_bytes=262_144)
        answers = data.get("Answer", []) if isinstance(data, dict) else []
        return [str(a["data"]) for a in answers if isinstance(a, dict) and a.get("type") == 15 and "data" in a]
    except (OSError, ValueError, RuntimeError):
        return []


def classify_mail_provider(mx_records: list[str]) -> tuple[str, str]:
    """Map raw MX hosts to normalized mail provider names."""
    if not mx_records:
        return "Unresolved / Pending Review", "None"

    def _clean_host(raw_record: str) -> str:
        cleaned = raw_record.strip().rstrip(".")
        parts = cleaned.split()
        return parts[-1] if len(parts) > 1 else cleaned

    for item in mx_records:
        it = item.lower()
        host = _clean_host(item)
        if "mail.protection.outlook.com" in it:
            return "Microsoft 365 Exchange Online", host
        if "pphosted.com" in it:
            return "Proofpoint Enterprise Protection", host
        if "aspmx.l.google.com" in it or "googlemail.com" in it or "google.com" in it:
            return "Google Workspace Enterprise", host
        if "mimecast.com" in it:
            return "Mimecast Security Gateway", host
        if "trendmicro.com" in it:
            return "Trend Micro Enterprise Security", host
        if "messagelabs.com" in it or "symantec.com" in it:
            return "Broadcom / Symantec Cloud", host
    return "Enterprise Corporate Gateway", _clean_host(mx_records[0])


def load_dry_run_pool(source_dir: Path) -> list[dict[str, Any]]:
    """Read local Apollo CSV exports cleanly by header name without mutating sources."""
    pool: list[dict[str, Any]] = []
    for filename in SOURCE_FILES:
        csv_path = source_dir / filename
        if not csv_path.is_file():
            continue
        with csv_path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("name") or "").strip()
                company = str(row.get("company") or "").strip()
                if not name and not company:
                    continue
                pool.append({
                    "category": row.get("category", ""),
                    "name": name,
                    "title": row.get("title", ""),
                    "company": company,
                    "linkedin_url": row.get("linkedin_url", ""),
                    "location": row.get("location", ""),
                    "employees": row.get("employees", ""),
                    "industry": row.get("industry", ""),
                    "primary_email": row.get("primary_email", ""),
                    "email_status": row.get("email_status", ""),
                    "confidence_score": row.get("confidence_score", ""),
                    "mail_provider": row.get("mail_provider", ""),
                    "primary_mx": row.get("primary_mx", ""),
                    "outreach_channel": row.get("outreach_channel", ""),
                })
    return pool


def collect_live_cdp_candidates(
    cdp_port: int,
    seen_keys: set[str] | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    fetch_tabs: Callable[[str], Any] | None = None,
    client_factory: Callable[[str], Any] | None = None,
    fetch_doh: Callable[[str], Any] | None = None,
) -> tuple[list[tuple[str, dict[str, Any]]], int, int]:
    """Harvest visible Apollo rows via CDP without inventing missing emails."""
    tab = get_apollo_tab(port=cdp_port, fetch_json=fetch_tabs)
    if not tab:
        raise CDPBlockedError(
            f"No open apollo.io tab found on loopback CDP port {cdp_port}.",
            status="BLOCKED_NO_CDP_TAB",
            error_code="NO_APOLLO_CDP_TAB",
        )

    ws_url = str(tab.get("webSocketDebuggerUrl") or "").strip()
    if not ws_url:
        raise CDPBlockedError(
            "Apollo CDP tab missing webSocketDebuggerUrl.",
            status="BLOCKED_NO_CDP_TAB",
            error_code="NO_APOLLO_CDP_TAB",
        )

    client = client_factory(ws_url) if client_factory is not None else CDPClient(ws_url)
    try:
        raw_leads = client.evaluate(JS_EXTRACT)
    finally:
        client.close()

    if not isinstance(raw_leads, list):
        raise CDPBlockedError(
            "Apollo CDP evaluation returned unexpected non-list data.",
            status="BLOCKED_EMPTY_DOM",
            error_code="EMPTY_APOLLO_DOM",
        )

    valid_items: list[dict[str, Any]] = []
    for item in raw_leads:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        company = str(item.get("company") or "").strip()
        if not name or not company or len(name) < 2:
            continue
        valid_items.append({
            "name": name,
            "title": str(item.get("title") or "").strip(),
            "company": company,
            "linkedin_url": str(item.get("linkedin_url") or "").strip(),
            "location": str(item.get("location") or "Malaysia").strip(),
            "employees": str(item.get("employees") or "").strip(),
            "industry": str(item.get("industry") or "").strip(),
        })

    if not valid_items:
        raise CDPBlockedError(
            "Apollo CDP tab returned 0 visible lead rows (check login, filters, or table view).",
            status="BLOCKED_EMPTY_DOM",
            error_code="EMPTY_APOLLO_DOM",
        )

    known = seen_keys or set()
    batch_seen: set[str] = set()
    duplicates_skipped = 0
    selected: list[tuple[str, dict[str, Any]]] = []
    doh_cache: dict[str, tuple[str, str]] = {}

    for item in valid_items:
        key = make_lead_key(item)
        if key in known or key in batch_seen:
            duplicates_skipped += 1
            continue
        if len(selected) >= batch_size:
            continue
        batch_seen.add(key)

        domain = infer_domain_for_company(item["company"])
        provider = "Unresolved / Pending Review"
        primary_mx = "None"
        if domain:
            if domain not in doh_cache:
                mx_records = query_mx_doh(domain, fetch_doh=fetch_doh)
                doh_cache[domain] = classify_mail_provider(mx_records)
            provider, primary_mx = doh_cache[domain]

        selected.append((
            key,
            {
                "category": f"Apollo Live CDP ({provider})",
                "name": item["name"],
                "title": item["title"],
                "company": item["company"],
                "linkedin_url": item["linkedin_url"],
                "location": item["location"],
                "employees": item["employees"],
                "industry": item["industry"],
                "primary_email": "",
                "email_status": "UNVERIFIED_DOM_ONLY",
                "confidence_score": 0,
                "mail_provider": provider,
                "primary_mx": primary_mx,
                "outreach_channel": "LinkedIn / Pending Email Enrichment",
            },
        ))

    return selected, len(valid_items), duplicates_skipped


def normalize_sheet_row(
    raw: dict[str, Any],
    run_id: int,
    pulled_at_myt: str,
    mode: str,
    lead_key: str,
) -> dict[str, Any]:
    """Produce a sanitized 18-column lead record safe for CSV, XLSX, and HTML output."""
    return {
        "run_id": int(run_id),
        "pulled_at": pulled_at_myt,
        "mode": sanitize_cell_text(mode),
        "lead_key": sanitize_cell_text(lead_key),
        "category": sanitize_cell_text(raw.get("category")),
        "name": sanitize_cell_text(raw.get("name")),
        "title": sanitize_cell_text(raw.get("title")),
        "company": sanitize_cell_text(raw.get("company")),
        "linkedin_url": sanitize_cell_text(raw.get("linkedin_url")),
        "location": sanitize_cell_text(raw.get("location")),
        "employees": sanitize_cell_text(raw.get("employees")),
        "industry": sanitize_cell_text(raw.get("industry")),
        "primary_email": sanitize_cell_text(raw.get("primary_email")),
        "email_status": sanitize_cell_text(raw.get("email_status")),
        "confidence_score": sanitize_confidence(raw.get("confidence_score")),
        "mail_provider": sanitize_cell_text(raw.get("mail_provider")),
        "primary_mx": sanitize_cell_text(raw.get("primary_mx")),
        "outreach_channel": sanitize_cell_text(raw.get("outreach_channel")),
    }


def load_state(state_path: Path) -> dict[str, Any]:
    """Load persisted runner state or return an initialized empty state."""
    if not state_path.is_file():
        return {
            "version": 1,
            "last_run_id": 0,
            "source_cursor": 0,
            "seen_keys": [],
            "leads": [],
            "runs": [],
        }
    loaded = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("Corrupted state.json: expected JSON object")
    return {
        "version": int(loaded.get("version", 1)),
        "last_run_id": int(loaded.get("last_run_id", 0)),
        "source_cursor": int(loaded.get("source_cursor", 0)),
        "seen_keys": list(loaded.get("seen_keys", [])),
        "leads": list(loaded.get("leads", [])),
        "runs": list(loaded.get("runs", [])),
    }


def write_leads_csv(
    csv_path: Path,
    leads: list[dict[str, Any]],
    appended_rows: list[dict[str, Any]] | None = None,
) -> None:
    """Append newly added rows to CSV when header matches, or atomically rebuild if missing."""
    import io

    if appended_rows is not None and len(appended_rows) == 0 and csv_path.is_file():
        return

    if appended_rows and csv_path.is_file():
        try:
            with csv_path.open("rb") as fh:
                raw_bytes = fh.read()
            first_line = raw_bytes.splitlines()[0].decode("utf-8", errors="strict").strip()
            expected_header = ",".join(SHEET_COLUMNS)
            if first_line == expected_header and raw_bytes.endswith(b"\n"):
                buf = io.StringIO()
                writer = csv.DictWriter(
                    buf,
                    fieldnames=SHEET_COLUMNS,
                    extrasaction="ignore",
                    lineterminator="\n",
                )
                for row in appended_rows:
                    writer.writerow(row)
                with csv_path.open("ab") as fh:
                    fh.write(buf.getvalue().encode("utf-8"))
                return
        except (OSError, UnicodeDecodeError, IndexError):
            pass

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=SHEET_COLUMNS, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in leads:
        writer.writerow(row)
    atomic_write_text(csv_path, buf.getvalue())


def _build_kpi_rows(live_status: dict[str, Any]) -> list[tuple[str, Any]]:
    return [
        ("Apollo 30-Min Lead Pipeline KPI", "Current Value"),
        ("Pipeline Status", live_status["status"]),
        ("Active Mode", live_status["mode"]),
        ("Total Unique Leads", live_status["total_unique_leads"]),
        ("Total Runs", live_status["total_runs"]),
        ("Successful Runs", live_status["successful_runs"]),
        ("Failed / Blocked Runs", live_status["failed_runs"]),
        ("Last Run Added", live_status["last_appended_count"]),
        ("Last Run Timestamp (MYT)", live_status["last_run_at_myt"]),
    ]


def _append_styled_lead_row(
    ws_leads: Any,
    row_idx: int,
    lead: dict[str, Any],
    body_font: Font,
    alt_fill: PatternFill,
) -> None:
    ws_leads.append([lead.get(col, "") for col in SHEET_COLUMNS])
    for c_idx in range(1, len(SHEET_COLUMNS) + 1):
        c = ws_leads.cell(row=row_idx, column=c_idx)
        c.font = body_font
        if row_idx % 2 == 1:
            c.fill = alt_fill


def _append_run_history_row(ws_hist: Any, run_entry: dict[str, Any]) -> None:
    ws_hist.append(
        [
            sanitize_cell_text(run_entry.get(k, "")) if isinstance(run_entry.get(k), str) else run_entry.get(k, "")
            for k in RUN_HISTORY_COLUMNS
        ]
    )


def write_leads_xlsx(
    xlsx_path: Path,
    state: dict[str, Any],
    live_status: dict[str, Any],
    appended_rows: list[dict[str, Any]] | None = None,
) -> str:
    """Incrementally append new leads to multi-tab workbook, or build fresh; spill cleanly on lock."""
    header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="F8FAFC")
    alt_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    body_font = Font(name="Calibri", size=10, color="1E293B")
    last_col_letter = get_column_letter(len(SHEET_COLUMNS))
    kpi_rows = _build_kpi_rows(live_status)

    pending_path = xlsx_path.with_name(f"{xlsx_path.stem}.pending{xlsx_path.suffix}")
    wb = None

    if xlsx_path.is_file() and not pending_path.exists() and appended_rows is not None:
        try:
            candidate_wb = openpyxl.load_workbook(xlsx_path)
            if "Live Leads" in candidate_wb.sheetnames and "Run History & KPIs" in candidate_wb.sheetnames:
                ws_leads = candidate_wb["Live Leads"]
                ws_hist = candidate_wb["Run History & KPIs"]
                existing_headers = tuple(ws_leads.cell(row=1, column=c).value for c in range(1, len(SHEET_COLUMNS) + 1))
                prior_count = max(0, len(state["leads"]) - len(appended_rows))
                hist_headers_row = len(kpi_rows) + 2
                existing_hist_headers = tuple(
                    ws_hist.cell(row=hist_headers_row, column=c).value
                    for c in range(1, len(RUN_HISTORY_COLUMNS) + 1)
                )
                if (
                    existing_headers == tuple(SHEET_COLUMNS)
                    and ws_leads.max_row == prior_count + 1
                    and existing_hist_headers == tuple(RUN_HISTORY_COLUMNS)
                ):
                    start_row = ws_leads.max_row + 1
                    for offset, lead in enumerate(appended_rows):
                        _append_styled_lead_row(ws_leads, start_row + offset, lead, body_font, alt_fill)
                    ws_leads.auto_filter.ref = f"A1:{last_col_letter}{max(1, ws_leads.max_row)}"

                    for idx, (_, val) in enumerate(kpi_rows[1:], start=2):
                        ws_hist.cell(row=idx, column=2, value=val)

                    seen_run_ids = {
                        ws_hist.cell(row=r, column=1).value
                        for r in range(hist_headers_row + 1, ws_hist.max_row + 1)
                    }
                    for run_entry in state["runs"]:
                        if run_entry.get("run_id") not in seen_run_ids:
                            _append_run_history_row(ws_hist, run_entry)
                    wb = candidate_wb
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            wb = None

    if wb is None:
        wb = openpyxl.Workbook()
        ws_leads = wb.active
        ws_leads.title = "Live Leads"

        ws_leads.append(SHEET_COLUMNS)
        for col_idx in range(1, len(SHEET_COLUMNS) + 1):
            cell = ws_leads.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="left", vertical="center")
        ws_leads.freeze_panes = "A2"

        for r_idx, lead in enumerate(state["leads"], start=2):
            _append_styled_lead_row(ws_leads, r_idx, lead, body_font, alt_fill)

        ws_leads.auto_filter.ref = f"A1:{last_col_letter}{max(1, len(state['leads']) + 1)}"
        widths = {
            1: 8, 2: 24, 3: 10, 4: 28, 5: 22, 6: 22, 7: 26, 8: 26, 9: 34,
            10: 22, 11: 12, 12: 24, 13: 28, 14: 20, 15: 14, 16: 26, 17: 28, 18: 22,
        }
        for c_idx, width in widths.items():
            ws_leads.column_dimensions[get_column_letter(c_idx)].width = width

        ws_hist = wb.create_sheet(title="Run History & KPIs")
        for idx, (label, val) in enumerate(kpi_rows, start=1):
            ws_hist.append([label, val])
            if idx == 1:
                ws_hist.cell(row=1, column=1).fill = header_fill
                ws_hist.cell(row=1, column=1).font = header_font
                ws_hist.cell(row=1, column=2).fill = header_fill
                ws_hist.cell(row=1, column=2).font = header_font
            else:
                ws_hist.cell(row=idx, column=1).font = Font(name="Calibri", size=10, bold=True)
                ws_hist.cell(row=idx, column=2).font = body_font

        ws_hist.append([])
        history_header_row = ws_hist.max_row + 1
        ws_hist.append(RUN_HISTORY_COLUMNS)
        for col_idx in range(1, len(RUN_HISTORY_COLUMNS) + 1):
            c = ws_hist.cell(row=history_header_row, column=col_idx)
            c.fill = header_fill
            c.font = header_font

        for run_entry in state["runs"]:
            _append_run_history_row(ws_hist, run_entry)

        for col_idx in range(1, len(RUN_HISTORY_COLUMNS) + 1):
            ws_hist.column_dimensions[get_column_letter(col_idx)].width = 22

    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{xlsx_path.name}.", suffix=".tmp", dir=str(xlsx_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        wb.save(tmp_path)
        try:
            os.replace(tmp_path, xlsx_path)
            pending_path.unlink(missing_ok=True)
            return ""
        except PermissionError:
            os.replace(tmp_path, pending_path)
            return f"XLSX locked open in Excel; CSV synced and wrote {pending_path.name}."
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def safe_json_for_html_script(payload: Any) -> str:
    """Serialize JSON with HTML-breaking characters escaped for inline <script> safety."""
    raw = json.dumps(payload, ensure_ascii=True)
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_live_status_html(live_status: dict[str, Any]) -> str:
    """Render an offline-safe, XSS-safe, auto-refreshing telemetry dashboard HTML."""
    embedded_json = safe_json_for_html_script(live_status)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="30">
  <title>Apollo 30-Min Lead Pipeline | Live Status</title>
  <style>
    :root {{
      --bg: #0b1120;
      --surface: #111827;
      --border: #1e293b;
      --text: #f1f5f9;
      --muted: #94a3b8;
      --ok: #10b981;
      --warn: #f59e0b;
      --err: #ef4444;
      --accent: #38bdf8;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 24px;
      background: var(--bg);
      color: var(--text);
      font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
      line-height: 1.5;
    }}
    .wrap {{ max-width: 1200px; margin: 0 auto; }}
    .header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 16px;
      margin-bottom: 20px;
      padding-bottom: 16px;
      border-bottom: 1px solid var(--border);
    }}
    .title {{ margin: 0; font-size: 22px; font-weight: 700; }}
    .sub {{ margin: 4px 0 0; color: var(--muted); font-size: 13px; }}
    .controls {{ display: flex; align-items: center; gap: 12px; }}
    .pill {{
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0.04em;
      background: #1e293b;
    }}
    .pill.ok {{ background: rgba(16, 185, 129, 0.16); color: var(--ok); border: 1px solid rgba(16, 185, 129, 0.4); }}
    .pill.err {{ background: rgba(239, 68, 68, 0.16); color: var(--err); border: 1px solid rgba(239, 68, 68, 0.4); }}
    .pill.warn {{ background: rgba(245, 158, 11, 0.16); color: var(--warn); border: 1px solid rgba(245, 158, 11, 0.4); }}
    button {{
      background: var(--accent);
      color: #082f49;
      border: 0;
      border-radius: 8px;
      padding: 8px 14px;
      font-weight: 700;
      cursor: pointer;
    }}
    .kpis {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
      gap: 14px;
      margin-bottom: 22px;
    }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px 16px;
    }}
    .card-label {{ color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; }}
    .card-val {{ margin-top: 6px; font-size: 22px; font-weight: 700; word-break: break-word; }}
    .card-val.small {{ font-size: 14px; font-weight: 600; }}
    .section {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px;
      margin-bottom: 20px;
      overflow-x: auto;
    }}
    .section h2 {{ margin: 0 0 12px; font-size: 16px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ text-align: left; padding: 9px 10px; border-bottom: 1px solid var(--border); white-space: nowrap; }}
    th {{ color: var(--muted); font-weight: 600; }}
    td.wrap {{ white-space: normal; max-width: 260px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="header">
      <div>
        <h1 class="title" id="pipeline-title">Apollo 30-Min Lead Pipeline</h1>
        <p class="sub" id="pipeline-sub">Loading telemetry...</p>
      </div>
      <div class="controls">
        <span class="pill" id="status-pill">STATUS</span>
        <span class="sub" id="refresh-countdown">Auto-refresh 30s</span>
        <button id="refresh-btn" type="button">Refresh Now</button>
      </div>
    </div>

    <div class="kpis">
      <div class="card"><div class="card-label">Total Unique Leads</div><div class="card-val" id="kpi-total">0</div></div>
      <div class="card"><div class="card-label">Runs Completed</div><div class="card-val" id="kpi-runs">0</div></div>
      <div class="card"><div class="card-label">Last Pull Added</div><div class="card-val" id="kpi-added">0</div></div>
      <div class="card"><div class="card-label">Execution Mode</div><div class="card-val small" id="kpi-mode">dry-run</div></div>
      <div class="card"><div class="card-label">Last Update (MYT)</div><div class="card-val small" id="kpi-updated">-</div></div>
      <div class="card"><div class="card-label">Next Expected Run</div><div class="card-val small" id="kpi-next">-</div></div>
    </div>

    <div class="section">
      <h2>Recent Pull Runs (Latest First)</h2>
      <table>
        <thead>
          <tr>
            <th>Run ID</th>
            <th>Finished (MYT)</th>
            <th>Mode</th>
            <th>Status</th>
            <th>Pulled</th>
            <th>Appended</th>
            <th>Dupes Skipped</th>
            <th>Sheet Total</th>
            <th>Note</th>
          </tr>
        </thead>
        <tbody id="runs-body"></tbody>
      </table>
    </div>

    <div class="section">
      <h2>Latest Appended Leads Preview (Last 15)</h2>
      <table>
        <thead>
          <tr>
            <th>Run</th>
            <th>Name</th>
            <th>Title</th>
            <th>Company</th>
            <th>Location</th>
            <th>Email</th>
            <th>Status</th>
            <th>Mail Provider</th>
          </tr>
        </thead>
        <tbody id="leads-body"></tbody>
      </table>
    </div>
  </div>

  <script id="live-status-data" type="application/json">{embedded_json}</script>
  <script>
    (function () {{
      function appendCell(tr, value, wrapClass) {{
        var td = document.createElement("td");
        if (wrapClass) td.className = wrapClass;
        td.textContent = value === null || value === undefined ? "" : String(value);
        tr.appendChild(td);
      }}

      function render(data) {{
        document.getElementById("pipeline-title").textContent = data.pipeline_name || "Apollo Pipeline";
        document.getElementById("pipeline-sub").textContent =
          "Batch target: " + (data.target_batch_size || 30) + " leads every " + (data.schedule_interval_minutes || 30) + " minutes";

        var pill = document.getElementById("status-pill");
        pill.textContent = data.status || "UNKNOWN";
        pill.className = "pill " + (data.status === "OK" ? "ok" : (data.status === "SOURCE_EXHAUSTED" ? "warn" : "err"));

        document.getElementById("kpi-total").textContent = String(data.total_unique_leads || 0);
        document.getElementById("kpi-runs").textContent =
          String(data.successful_runs || 0) + " OK / " + String(data.failed_runs || 0) + " Blocked";
        document.getElementById("kpi-added").textContent = "+" + String(data.last_appended_count || 0);
        document.getElementById("kpi-mode").textContent = String(data.mode || "dry-run");
        document.getElementById("kpi-updated").textContent = String(data.last_run_at_myt || "-");
        document.getElementById("kpi-next").textContent = String(data.next_expected_run_at_myt || "-");

        var runsBody = document.getElementById("runs-body");
        runsBody.replaceChildren();
        (data.recent_runs || []).forEach(function (run) {{
          var tr = document.createElement("tr");
          appendCell(tr, run.run_id);
          appendCell(tr, run.finished_at);
          appendCell(tr, run.mode);
          appendCell(tr, run.status);
          appendCell(tr, run.pulled_count);
          appendCell(tr, run.appended_count);
          appendCell(tr, run.duplicates_skipped);
          appendCell(tr, run.total_after_run);
          appendCell(tr, run.note || run.error_code, "wrap");
          runsBody.appendChild(tr);
        }});

        var leadsBody = document.getElementById("leads-body");
        leadsBody.replaceChildren();
        (data.latest_leads_preview || []).forEach(function (lead) {{
          var tr = document.createElement("tr");
          appendCell(tr, lead.run_id);
          appendCell(tr, lead.name);
          appendCell(tr, lead.title, "wrap");
          appendCell(tr, lead.company, "wrap");
          appendCell(tr, lead.location);
          appendCell(tr, lead.primary_email || (lead.mode === "live-cdp" ? "(DOM-only)" : "(No email)"));
          appendCell(tr, lead.email_status);
          appendCell(tr, lead.mail_provider);
          leadsBody.appendChild(tr);
        }});
      }}

      var rawEl = document.getElementById("live-status-data");
      var initial = JSON.parse(rawEl.textContent);
      render(initial);

      var secLeft = 30;
      var cdEl = document.getElementById("refresh-countdown");
      setInterval(function () {{
        secLeft = secLeft <= 1 ? 30 : secLeft - 1;
        cdEl.textContent = "Auto-refresh " + secLeft + "s";
      }}, 1000);

      document.getElementById("refresh-btn").addEventListener("click", function () {{
        window.location.reload();
      }});

      if (window.location.protocol === "http:" || window.location.protocol === "https:") {{
        setInterval(function () {{
          fetch("./live_status.json", {{ cache: "no-store" }})
            .then(function (r) {{ return r.ok ? r.json() : null; }})
            .then(function (d) {{ if (d) render(d); }})
            .catch(function () {{}});
        }}, 15000);
      }}
    }})();
  </script>
</body>
</html>
"""


def build_live_status_payload(
    state: dict[str, Any],
    mode: str,
    batch_size: int,
    status: str,
    last_appended_count: int,
    last_run_at_myt: str,
    next_run_at_myt: str,
    source_pool_size: int,
    state_dir: Path,
) -> dict[str, Any]:
    """Build live status telemetry JSON dictionary."""
    runs = state["runs"]
    successful_runs = sum(1 for r in runs if r.get("status") == "OK")
    failed_runs = sum(1 for r in runs if r.get("status") != "OK")
    recent_runs = list(reversed(runs[-20:]))
    latest_leads_preview = list(reversed(state["leads"][-15:]))
    return {
        "pipeline_name": "Apollo 30-Min Lead Batch & Sheet Pipeline",
        "status": status,
        "mode": mode,
        "target_batch_size": batch_size,
        "schedule_interval_minutes": SCHEDULE_INTERVAL_MINUTES,
        "last_run_id": state["last_run_id"],
        "last_run_at_myt": last_run_at_myt,
        "next_expected_run_at_myt": next_run_at_myt,
        "total_runs": len(runs),
        "successful_runs": successful_runs,
        "failed_runs": failed_runs,
        "total_unique_leads": len(state["leads"]),
        "last_appended_count": last_appended_count,
        "source_cursor": state["source_cursor"],
        "source_pool_size": source_pool_size,
        "recent_runs": recent_runs,
        "latest_leads_preview": latest_leads_preview,
        "sheet_paths": {
            "xlsx": str((state_dir / "apollo_leads_sheet.xlsx").as_posix()),
            "csv": str((state_dir / "apollo_leads_sheet.csv").as_posix()),
            "html": str((state_dir / "live_status.html").as_posix()),
        },
    }


def _select_unseen_batch(
    pool: list[dict[str, Any]],
    start_cursor: int,
    seen_keys: set[str],
    batch_size: int,
    advance_cursor: bool,
) -> tuple[list[tuple[str, dict[str, Any]]], int, int]:
    """Select up to batch_size unseen leads, tracking duplicates skipped."""
    chosen: list[tuple[str, dict[str, Any]]] = []
    batch_seen: set[str] = set()
    duplicates_skipped = 0
    idx = start_cursor if advance_cursor else 0

    while idx < len(pool) and len(chosen) < batch_size:
        candidate = pool[idx]
        idx += 1
        key = make_lead_key(candidate)
        if key in seen_keys or key in batch_seen:
            duplicates_skipped += 1
            continue
        batch_seen.add(key)
        chosen.append((key, candidate))

    return chosen, duplicates_skipped, (idx if advance_cursor else start_cursor)


def run_batch(
    mode: str = "dry-run",
    batch_size: int = DEFAULT_BATCH_SIZE,
    state_dir: Path = DEFAULT_STATE_DIR,
    source_dir: Path = DEFAULT_SOURCE_DIR,
    cdp_port: int = 9222,
    lock_timeout_s: float = 2.0,
    fetch_tabs: Callable[[str], Any] | None = None,
    client_factory: Callable[[str], Any] | None = None,
    fetch_doh: Callable[[str], Any] | None = None,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Execute one locked batch pull, update local sheets, and refresh live status."""
    if mode not in ("dry-run", "live-cdp"):
        raise ValueError("mode must be 'dry-run' or 'live-cdp'")
    if not (1 <= batch_size <= MAX_BATCH_SIZE):
        raise ValueError(f"batch_size must be between 1 and {MAX_BATCH_SIZE}")

    now = (now_dt or datetime.now(MYT_TZ)).astimezone(MYT_TZ)
    started_at = now.isoformat(timespec="seconds")
    next_run_at = (now + timedelta(minutes=SCHEDULE_INTERVAL_MINUTES)).isoformat(timespec="seconds")

    state_dir = Path(state_dir)
    source_dir = Path(source_dir)
    state_path = state_dir / "state.json"
    csv_path = state_dir / "apollo_leads_sheet.csv"
    xlsx_path = state_dir / "apollo_leads_sheet.xlsx"
    status_json_path = state_dir / "live_status.json"
    status_html_path = state_dir / "live_status.html"

    try:
        lock_ctx = acquire_run_lock(state_dir, timeout_s=lock_timeout_s)
        lock_ctx.__enter__()
    except LockContentionError as exc:
        return {
            "status": "BLOCKED_LOCK_CONTENTION",
            "mode": mode,
            "run_id": 0,
            "pulled_count": 0,
            "appended_count": 0,
            "duplicates_skipped": 0,
            "total_unique_leads": 0,
            "last_run_at_myt": started_at,
            "error_code": "LOCK_CONTENTION",
            "note": str(exc),
        }

    try:
        state = load_state(state_path)
        run_id = state["last_run_id"] + 1
        seen_keys = set(state["seen_keys"])
        pool_size = 0
        new_cursor = state["source_cursor"]
        error_code = ""
        note = ""
        status = "OK"
        pulled_count = 0
        duplicates_skipped = 0
        appended_rows: list[dict[str, Any]] = []

        if mode == "dry-run":
            pool = load_dry_run_pool(source_dir)
            pool_size = len(pool)
            chosen, duplicates_skipped, new_cursor = _select_unseen_batch(
                pool=pool,
                start_cursor=state["source_cursor"],
                seen_keys=seen_keys,
                batch_size=batch_size,
                advance_cursor=True,
            )
            pulled_count = len(chosen) + duplicates_skipped
            if not chosen:
                status = "SOURCE_EXHAUSTED"
                error_code = "SOURCE_POOL_EXHAUSTED"
                note = "No unseen Apollo leads remaining in local dry-run source CSVs."
            else:
                for key, raw_lead in chosen:
                    seen_keys.add(key)
                    state["seen_keys"].append(key)
                    normalized = normalize_sheet_row(raw_lead, run_id, started_at, mode, key)
                    appended_rows.append(normalized)
                state["leads"].extend(appended_rows)
                note = f"Dry run appended {len(appended_rows)} leads from local Apollo corpus."
        else:
            try:
                chosen, pool_size, duplicates_skipped = collect_live_cdp_candidates(
                    cdp_port=cdp_port,
                    seen_keys=seen_keys,
                    batch_size=batch_size,
                    fetch_tabs=fetch_tabs,
                    client_factory=client_factory,
                    fetch_doh=fetch_doh,
                )
                pulled_count = pool_size
                for key, raw_lead in chosen:
                    seen_keys.add(key)
                    state["seen_keys"].append(key)
                    normalized = normalize_sheet_row(raw_lead, run_id, started_at, mode, key)
                    appended_rows.append(normalized)
                state["leads"].extend(appended_rows)
                note = f"Live CDP extracted {len(appended_rows)} unique DOM-only leads."
            except CDPBlockedError as exc:
                status = exc.status
                error_code = exc.error_code
                note = str(exc)

        finished_at = datetime.now(MYT_TZ).isoformat(timespec="seconds")
        state["last_run_id"] = run_id
        state["source_cursor"] = new_cursor
        run_record = {
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "mode": mode,
            "status": status,
            "requested_batch": batch_size,
            "pulled_count": pulled_count,
            "appended_count": len(appended_rows),
            "duplicates_skipped": duplicates_skipped,
            "total_after_run": len(state["leads"]),
            "error_code": error_code,
            "note": note,
        }
        state["runs"].append(run_record)
        if len(state["runs"]) > 200:
            state["runs"] = state["runs"][-200:]

        live_status = build_live_status_payload(
            state=state,
            mode=mode,
            batch_size=batch_size,
            status=status,
            last_appended_count=len(appended_rows),
            last_run_at_myt=finished_at,
            next_run_at_myt=next_run_at,
            source_pool_size=pool_size,
            state_dir=state_dir,
        )

        # Write lock-sensitive sheets only when rows were appended or pending catch-up/file creation is required.
        pending_xlsx_path = xlsx_path.with_name(f"{xlsx_path.stem}.pending{xlsx_path.suffix}")
        if appended_rows or (
            len(state["leads"]) > 0
            and (pending_xlsx_path.exists() or not csv_path.exists() or not xlsx_path.exists())
        ):
            if pending_xlsx_path.exists() or not csv_path.exists():
                write_leads_csv(csv_path, state["leads"])
            else:
                write_leads_csv(csv_path, state["leads"], appended_rows=appended_rows)
            xlsx_note = write_leads_xlsx(xlsx_path, state, live_status, appended_rows=appended_rows)
            if xlsx_note:
                note = f"{note} [{xlsx_note}]" if note else xlsx_note
                run_record["note"] = note
                if live_status.get("recent_runs"):
                    live_status["recent_runs"][0]["note"] = note

        atomic_write_text(state_path, json.dumps(state, indent=2))
        atomic_write_text(status_json_path, json.dumps(live_status, indent=2))
        atomic_write_text(status_html_path, render_live_status_html(live_status))

        return {
            "status": status,
            "mode": mode,
            "run_id": run_id,
            "pulled_count": pulled_count,
            "appended_count": len(appended_rows),
            "duplicates_skipped": duplicates_skipped,
            "total_unique_leads": len(state["leads"]),
            "last_run_at_myt": finished_at,
            "error_code": error_code,
            "note": note,
        }
    finally:
        lock_ctx.__exit__(None, None, None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a 30-lead Apollo batch pull and refresh sheet/live status.")
    parser.add_argument("--mode", choices=["dry-run", "live-cdp"], default="dry-run")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    parser.add_argument("--source-dir", type=Path, default=DEFAULT_SOURCE_DIR)
    parser.add_argument("--cdp-port", type=int, default=9222)
    parser.add_argument(
        "--n8n-zero-exit",
        action="store_true",
        help="Exit 0 on structured blocked/exhausted receipts so n8n Execute Command preserves stdout JSON.",
    )
    args = parser.parse_args(argv)

    try:
        receipt = run_batch(
            mode=args.mode,
            batch_size=args.batch_size,
            state_dir=args.state_dir,
            source_dir=args.source_dir,
            cdp_port=args.cdp_port,
        )
    except (ValueError, OSError, csv.Error) as exc:
        err = {
            "status": "ERROR",
            "mode": args.mode,
            "run_id": 0,
            "appended_count": 0,
            "duplicates_skipped": 0,
            "total_unique_leads": 0,
            "error_code": "RUNNER_EXCEPTION",
            "note": str(exc),
        }
        sys.stdout.write(json.dumps(err) + "\n")
        return 0 if args.n8n_zero_exit else 2

    sys.stdout.write(json.dumps(receipt) + "\n")
    if receipt["status"] == "OK" or args.n8n_zero_exit:
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
