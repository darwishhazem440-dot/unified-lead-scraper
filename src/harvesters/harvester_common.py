"""Shared hardened utilities for Apollo CDP lead harvesters.

Provides scheme-validated HTTP/HTTPS helpers (for local CDP and DNS-over-HTTPS
MX lookups), fail-closed WebSocket CDP client framing, honest email pattern
synthesis labels, spreadsheet formula-injection sanitization, CSV fail-closed
loaders, and structured pipeline telemetry.
"""

from __future__ import annotations

import csv
import http.client
import json
import os
import re
import socket
import struct
import unicodedata
import urllib.parse
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Self

UNVERIFIED_CONFIDENCE = "UNVERIFIED"
STATUS_PATTERN_GUESS = "PATTERN_GUESS"
STATUS_GENERIC_FALLBACK = "GENERIC_FALLBACK"
STATUS_SMTP_VERIFIED = "SMTP_VERIFIED"
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_spreadsheet_cell(value: Any) -> Any:
    """Neutralize spreadsheet formula-injection payloads in text cells."""
    if not isinstance(value, str) or not value:
        return value
    normalized = unicodedata.normalize("NFKC", value).lstrip()
    if value[0] in ("\t", "\r") or (normalized and normalized[0] in FORMULA_PREFIXES):
        return f"'{value}"
    return value


def sanitize_lead_row(row: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a lead dict with every string value sanitized."""
    return {k: sanitize_spreadsheet_cell(v) for k, v in row.items()}


def synthesize_corporate_email(name: str, domain: str) -> tuple[str, str, str]:
    """Synthesize a candidate corporate email without claiming SMTP verification.

    Returns a tuple of (email, email_status, confidence_score).
    """
    clean_domain = (domain or "").strip().lower()
    raw_parts = [p for p in re.split(r"[\s.\-]+", (name or "").strip()) if p]
    alpha_parts = ["".join(ch for ch in part if ch.isalpha()).lower() for part in raw_parts]
    alpha_parts = [part for part in alpha_parts if part]

    if len(alpha_parts) >= 2:
        email = f"{alpha_parts[0]}.{alpha_parts[-1]}@{clean_domain}"
        return email, STATUS_PATTERN_GUESS, UNVERIFIED_CONFIDENCE
    if len(alpha_parts) == 1:
        email = f"{alpha_parts[0]}@{clean_domain}"
        return email, STATUS_PATTERN_GUESS, UNVERIFIED_CONFIDENCE
    return f"contact@{clean_domain}", STATUS_GENERIC_FALLBACK, UNVERIFIED_CONFIDENCE


def format_corporate_email(name: str, domain: str) -> str:
    """Return only the synthesized corporate email string for legacy callers."""
    email, _, _ = synthesize_corporate_email(name, domain)
    return email


def normalize_lead_verification(row: dict[str, Any]) -> dict[str, Any]:
    """Ensure rows without verified SMTP proof are labeled honestly."""
    updated = dict(row)
    status = str(updated.get("email_status", "")).strip().upper()
    method = str(updated.get("verification_method", "")).strip().upper()
    if method == STATUS_SMTP_VERIFIED and status == STATUS_SMTP_VERIFIED:
        return updated

    primary_email = str(updated.get("primary_email", "")).strip().lower()
    if status in {"", "VERIFIED", "HIGH CONFIDENCE", STATUS_PATTERN_GUESS, STATUS_GENERIC_FALLBACK}:
        if primary_email.startswith("contact@") or status == STATUS_GENERIC_FALLBACK:
            updated["email_status"] = STATUS_GENERIC_FALLBACK
        else:
            updated["email_status"] = STATUS_PATTERN_GUESS
        updated["confidence_score"] = UNVERIFIED_CONFIDENCE
        updated.setdefault("verification_method", "DOMAIN_PATTERN_ONLY")
    return updated


def _validate_local_cdp_target(host: str, port: int) -> tuple[str, int]:
    """Restrict CDP connections to local loopback addresses."""
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError(f"Refusing non-local CDP host: {host!r}")
    if not isinstance(port, int) or port <= 0 or port > 65535:
        raise ValueError(f"Invalid CDP port: {port!r}")
    return host, port


def get_apollo_tab(
    host: str = "127.0.0.1",
    port: int = 9222,
    timeout: float = 3.0,
    error_sink: list[str] | None = None,
) -> dict[str, Any] | None:
    """Query the local Chrome DevTools JSON endpoint for an open Apollo.io tab."""
    try:
        validated_host, validated_port = _validate_local_cdp_target(host, port)
        conn = http.client.HTTPConnection(validated_host, validated_port, timeout=timeout)
        try:
            conn.request("GET", "/json")
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            if resp.status != 200:
                raise RuntimeError(f"CDP /json returned HTTP {resp.status}")
            tabs = json.loads(body)
        finally:
            conn.close()

        if not isinstance(tabs, list):
            raise RuntimeError("CDP /json payload was not a list")

        for tab in tabs:
            if "apollo.io" in tab.get("url", "") and tab.get("type") == "page":
                return tab
        for tab in tabs:
            if "apollo.io" in tab.get("url", ""):
                return tab
        if error_sink is not None:
            error_sink.append("No open apollo.io tab returned by CDP /json.")
    except (OSError, http.client.HTTPException, json.JSONDecodeError, RuntimeError, ValueError) as exc:
        if error_sink is not None:
            error_sink.append(f"get_apollo_tab failed: {exc}")
    return None


def query_mx_doh(
    domain: str,
    timeout: float = 2.5,
    error_sink: list[str] | None = None,
) -> list[str]:
    """Query Google DNS-over-HTTPS for MX records of a corporate domain."""
    clean_domain = (domain or "").strip().lower()
    if not clean_domain:
        if error_sink is not None:
            error_sink.append("query_mx_doh received an empty domain.")
        return []

    query = urllib.parse.urlencode({"name": clean_domain, "type": "MX"})
    conn = http.client.HTTPSConnection("dns.google", 443, timeout=timeout)
    try:
        conn.request("GET", f"/resolve?{query}", headers={"User-Agent": "Mozilla/5.0"})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        if resp.status != 200:
            raise RuntimeError(f"DoH HTTP {resp.status} for {clean_domain}")
        data = json.loads(raw)
        answers = data.get("Answer", [])
        return [str(ans["data"]) for ans in answers if ans.get("type") == 15 and "data" in ans]
    except (OSError, http.client.HTTPException, json.JSONDecodeError, RuntimeError, ValueError) as exc:
        if error_sink is not None:
            error_sink.append(f"MX lookup failed for {clean_domain}: {exc}")
        return []
    finally:
        conn.close()


_MX_PROVIDER_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("mail.protection.outlook.com", "outlook.com"), "Microsoft 365 (Outlook Enterprise)"),
    (("pphosted.com", "proofpoint"), "Proofpoint Enterprise Security"),
    (("aspmx.l.google.com", "googlemail.com", "google.com"), "Google Workspace (Gmail Enterprise)"),
    (("mimecast.com",), "Mimecast Cloud Gateway"),
    (("iphmx.com", "ironport", "cisco"), "Cisco IronPort Enterprise"),
    (("barracudanetworks.com",), "Barracuda Networks Gateway"),
    (("trendmicro.com",), "Trend Micro Enterprise Security"),
    (("messagelabs.com", "symantec.com"), "Broadcom / Symantec Cloud"),
    (("retarus",), "Retarus Enterprise Gateway"),
    (("corpinter.net",), "Mercedes-Benz Enterprise Gateway"),
    (("intel.com",), "Intel Global Gateway"),
    (("infineon.com",), "Infineon Corporate Infrastructure"),
)


def classify_mail_provider_with_mx(
    mx_records: list[str],
    *,
    empty_label: str = "Unresolved / MX Lookup Failed",
    unknown_label: str | None = None,
) -> tuple[str, str]:
    """Classify corporate mail gateway from MX records, returning (provider, primary_mx)."""
    if not mx_records:
        return empty_label, "None"
    primary_host = mx_records[0].split()[-1].strip().rstrip(".")
    for item in mx_records:
        lowered = item.lower()
        host = item.split()[-1].strip().rstrip(".")
        for patterns, label in _MX_PROVIDER_RULES:
            if any(pat in lowered for pat in patterns):
                return label, host
    fallback = unknown_label if unknown_label is not None else f"Self-Hosted / Managed ({primary_host})"
    return fallback, primary_host


def classify_mail_provider(mx_records: list[str]) -> str:
    """Classify corporate mail gateway from MX records or report lookup failure."""
    provider, _ = classify_mail_provider_with_mx(mx_records)
    return provider


def get_workbook_styles() -> dict[str, Any]:
    """Return shared openpyxl styling objects for lead workbooks."""
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    thin = Side(border_style="thin", color="CBD5E1")
    return {
        "font_title": Font(name="Calibri", size=15, bold=True, color="FFFFFF"),
        "font_dash_title": Font(name="Calibri", size=16, bold=True, color="1E3A8A"),
        "font_subtitle": Font(name="Calibri", size=10, italic=True, color="CBD5E1"),
        "font_dash_subtitle": Font(name="Calibri", size=10, italic=True, color="64748B"),
        "font_kpi_num": Font(name="Calibri", size=20, bold=True, color="1E3A8A"),
        "font_kpi_lbl": Font(name="Calibri", size=9, bold=True, color="64748B"),
        "font_tbl_hdr": Font(name="Calibri", size=10, bold=True, color="FFFFFF"),
        "font_tbl_total": Font(name="Calibri", size=11, bold=True, color="0F172A"),
        "font_data": Font(name="Calibri", size=9.5, color="1E293B"),
        "font_data_bold": Font(name="Calibri", size=9.5, bold=True, color="0F172A"),
        "font_link": Font(name="Calibri", size=10, color="0A66C2", underline="single"),
        "font_status": Font(name="Calibri", size=9.5, bold=True, color="047857"),
        "font_status_high": Font(name="Calibri", size=10, bold=True, color="0369A1"),
        "fill_hdr_navy": PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid"),
        "fill_navy": PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid"),
        "fill_soft_blue": PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid"),
        "fill_alt": PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid"),
        "fill_white": PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid"),
        "fill_status": PatternFill(start_color="D1FAE5", end_color="D1FAE5", fill_type="solid"),
        "border_thin": Border(left=thin, right=thin, top=thin, bottom=thin),
        "border_total": Border(
            top=Side(style="thin", color="1E3A8A"),
            bottom=Side(style="double", color="1E3A8A"),
            left=thin,
            right=thin,
        ),
        "align_left": Alignment(horizontal="left", vertical="center"),
        "align_center": Alignment(horizontal="center", vertical="center"),
    }


def write_styled_lead_sheet(
    ws: Any,
    rows: list[dict[str, Any]],
    column_specs: list[tuple[str, str, int]],
    *,
    styles: dict[str, Any],
    header_fill_hex: str = "1E3A8A",
    banner_title: str | None = None,
    banner_subtitle: str | None = None,
    header_row: int = 1,
    data_start_row: int = 2,
    center_cols: set[int] | None = None,
    bold_cols: set[int] | None = None,
    status_col: int | None = None,
    link_url_key: str | None = None,
    link_col: int | None = None,
    freeze_panes: str | None = None,
    auto_filter: bool = False,
) -> None:
    """Populate a worksheet with sanitized lead rows and consistent openpyxl styling."""
    from openpyxl.styles import PatternFill
    from openpyxl.utils import get_column_letter

    ws.views.sheetView[0].showGridLines = True
    if freeze_panes:
        ws.freeze_panes = freeze_panes

    last_col_letter = get_column_letter(len(column_specs))
    if banner_title is not None:
        ws.merge_cells(f"A1:{last_col_letter}1")
        ws["A1"] = banner_title
        ws["A1"].font = styles["font_title"]
        ws["A1"].fill = styles["fill_hdr_navy"]
        ws["A1"].alignment = styles["align_left"]
        ws.row_dimensions[1].height = 28

    if banner_subtitle is not None:
        ws.merge_cells(f"A2:{last_col_letter}2")
        ws["A2"] = banner_subtitle
        ws["A2"].font = styles["font_subtitle"]
        ws["A2"].fill = styles["fill_hdr_navy"]
        ws["A2"].alignment = styles["align_left"]
        ws.row_dimensions[2].height = 18
        if header_row > 3:
            ws.row_dimensions[3].height = 8

    hdr_fill = PatternFill(start_color=header_fill_hex, end_color=header_fill_hex, fill_type="solid")
    ws.row_dimensions[header_row].height = 24
    center_set = center_cols or set()
    bold_set = bold_cols or set()

    for col_idx, (header_text, _key, width) in enumerate(column_specs, start=1):
        cell = ws.cell(row=header_row, column=col_idx, value=header_text)
        cell.font = styles["font_tbl_hdr"]
        cell.fill = hdr_fill
        cell.alignment = styles["align_center"] if col_idx in center_set else styles["align_left"]
        cell.border = styles["border_thin"]
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    for row_idx, raw_row in enumerate(rows, start=data_start_row):
        safe = sanitize_lead_row(normalize_lead_verification(raw_row))
        ws.row_dimensions[row_idx].height = 20
        is_alt = row_idx % 2 == 0
        for col_idx, (_header_text, key, _width) in enumerate(column_specs, start=1):
            if link_col and col_idx == link_col and link_url_key:
                url = str(safe.get(link_url_key, "") or "").strip()
                cell = ws.cell(row=row_idx, column=col_idx, value="LinkedIn Profile" if url else "N/A")
                if url:
                    cell.hyperlink = url
                    cell.font = styles["font_link"]
                else:
                    cell.font = styles["font_data"]
            else:
                default_val = "Corporate Email (Pattern Only) / InMail" if key == "outreach_channel" else ""
                cell = ws.cell(row=row_idx, column=col_idx, value=safe.get(key, default_val))
                cell.font = styles["font_data_bold"] if col_idx in bold_set else styles["font_data"]

            cell.border = styles["border_thin"]
            cell.alignment = styles["align_center"] if col_idx in center_set else styles["align_left"]
            if status_col and col_idx == status_col:
                if banner_title is not None:
                    cell.fill = styles["fill_status"]
                    cell.font = styles["font_status"]
                    cell.alignment = styles["align_center"]
                else:
                    cell.font = styles["font_status"] if cell.value == STATUS_SMTP_VERIFIED else styles["font_status_high"]
            elif is_alt:
                cell.fill = styles["fill_alt"]

    if auto_filter:
        ws.auto_filter.ref = f"A{header_row}:{last_col_letter}{max(header_row, data_start_row + len(rows) - 1)}"


def save_workbook_safe(wb: Any, output_path: str) -> str:
    """Create output parent directories if needed and save an openpyxl workbook."""
    parent = os.path.dirname(output_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    wb.save(output_path)
    return output_path


class CDPClient:
    """Minimal fail-closed Chrome DevTools WebSocket client."""

    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        parsed = urllib.parse.urlsplit(ws_url)
        if parsed.scheme != "ws" or not parsed.hostname:
            raise ValueError(f"Unsupported CDP WebSocket URL: {ws_url!r}")
        port = parsed.port or 80
        host, validated_port = _validate_local_cdp_target(parsed.hostname, port)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self.s = socket.create_connection((host, validated_port), timeout=timeout)
        key = "dGhlIHNhbXBsZSBub25jZQ=="
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{validated_port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.s.sendall(req.encode("utf-8"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.s.recv(4096)
            if not chunk:
                self.close()
                raise ConnectionError("CDP WebSocket handshake closed unexpectedly")
            buf += chunk
        header_line = buf.split(b"\r\n", 1)[0]
        if b"101" not in header_line:
            self.close()
            raise ConnectionError(f"CDP WebSocket handshake failed: {header_line.decode('utf-8', errors='replace')}")
        self.cmd_id = 0

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying socket."""
        try:
            self.s.close()
        except OSError:
            pass

    def _recv_exact(self, num_bytes: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < num_bytes:
            chunk = self.s.recv(num_bytes - len(chunks))
            if not chunk:
                raise ConnectionError("CDP WebSocket connection closed before frame completed")
            chunks.extend(chunk)
        return bytes(chunks)

    def send(self, method: str, params: dict[str, Any] | None = None) -> int:
        """Send a masked WebSocket text frame containing a CDP command."""
        self.cmd_id += 1
        payload = json.dumps({"id": self.cmd_id, "method": method, "params": params or {}}).encode("utf-8")
        length = len(payload)
        frame = bytearray([0x81])
        if length < 126:
            frame.append(0x80 | length)
        elif length < 65536:
            frame.append(0x80 | 126)
            frame.extend(struct.pack(">H", length))
        else:
            frame.append(0x80 | 127)
            frame.extend(struct.pack(">Q", length))
        mask = b"\x12\x34\x56\x78"
        frame.extend(mask)
        masked = bytes(payload[idx] ^ mask[idx % 4] for idx in range(length))
        frame.extend(masked)
        self.s.sendall(bytes(frame))
        return self.cmd_id

    def recv(self, target_id: int | None = None, timeout: float | None = None) -> dict[str, Any]:
        """Receive WebSocket frames until a matching CDP JSON message arrives."""
        if timeout is not None:
            self.s.settimeout(timeout)
        while True:
            header = self._recv_exact(2)
            opcode = header[0] & 0x0F
            b2 = header[1]
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._recv_exact(8))[0]
            if b2 & 0x80:
                _ = self._recv_exact(4)
            data = self._recv_exact(length) if length else b""

            if opcode == 0x08:
                raise ConnectionError("CDP WebSocket received close frame")
            if opcode in {0x09, 0x0A}:
                continue

            text = data.decode("utf-8", errors="replace")
            msg = json.loads(text)
            if target_id is None or msg.get("id") == target_id:
                return msg

    def eval_js(self, expr: str, await_promise: bool = True) -> Any:
        """Evaluate JavaScript in the inspected browser page via CDP."""
        cid = self.send(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": await_promise},
        )
        res = self.recv(cid)
        return res.get("result", {}).get("result", {}).get("value")

    def evaluate(self, expression: str) -> Any:
        """Backwards-compatible alias for eval_js."""
        return self.eval_js(expression, await_promise=True)


def read_csv_rows_fail_closed(
    csv_path: str,
    required_columns: tuple[str, ...] | None = None,
    allow_missing: bool = False,
) -> list[dict[str, Any]]:
    """Load CSV rows and raise RuntimeError on corruption or missing schema."""
    if not os.path.exists(csv_path):
        if allow_missing:
            return []
        raise FileNotFoundError(f"Required input CSV not found: {csv_path}")

    try:
        with open(csv_path, "r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is None:
                raise RuntimeError(f"CSV file has no header row: {csv_path}")
            if required_columns:
                missing = [col for col in required_columns if col not in reader.fieldnames]
                if missing:
                    raise RuntimeError(f"CSV {csv_path} missing required columns: {missing}")
            rows = list(reader)
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise RuntimeError(f"Failed to read CSV {csv_path}: {exc}") from exc

    for idx, row in enumerate(rows, start=2):
        if None in row:
            raise RuntimeError(f"Malformed CSV row {idx} in {csv_path}: extra columns")
    return rows


def build_pipeline_telemetry(script_name: str, target_count: int) -> dict[str, Any]:
    """Initialize structured run telemetry for a harvester execution."""
    return {
        "script": script_name,
        "started_at_utc": utc_now_iso(),
        "finished_at_utc": None,
        "status": "RUNNING",
        "exit_code": 1,
        "target_count": target_count,
        "initial_pool_count": 0,
        "targets_attempted": 0,
        "targets_succeeded": 0,
        "targets_failed": 0,
        "table_timeouts": 0,
        "cdp_errors": 0,
        "mx_lookup_failures": 0,
        "leads_extracted": 0,
        "pattern_guess_count": 0,
        "generic_fallback_count": 0,
        "final_count": 0,
        "errors": [],
        "output_csv": None,
        "output_xlsx": None,
    }


def write_telemetry(telemetry_path: str | None, telemetry: dict[str, Any]) -> None:
    """Persist structured pipeline telemetry to JSON when a path is provided."""
    telemetry["finished_at_utc"] = utc_now_iso()
    if not telemetry_path:
        return
    parent = os.path.dirname(telemetry_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(telemetry_path, "w", encoding="utf-8") as handle:
        json.dump(telemetry, handle, indent=2)
