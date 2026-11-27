"""Apollo.io Chrome DevTools Protocol (CDP) lead collector.

Attaches to an authenticated Apollo.io browser session via Chrome DevTools Protocol
(port 9222), extracts rendered table rows via client-side DOM harvesting, checks
mail gateways via DNS-over-HTTPS MX lookups for unverified inferred domains,
and yields standard canonical lead dictionaries.
"""

import base64
from datetime import datetime, timezone
import json
import os
import re
import socket
import time
import urllib.parse
import urllib.request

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
            else if (/^[0-9,]+$/.test(line) && parseInt(line.replace(/,/g, '')) > 0 && !employees) employees = line;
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

# Known Malaysian enterprise domain directory for high-accuracy MX matching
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


class CDPClient:
    """Minimal WebSocket client for Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, sock: socket.socket | None = None):
        if sock is not None:
            self.s = sock
        else:
            raw = ws_url.replace("ws://", "").replace("wss://", "")
            host_port, path = raw.split("/", 1)
            host, port_str = host_port.split(":")
            self.s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.s.connect((host, int(port_str)))
            sec_key = base64.b64encode(os.urandom(16)).decode()
            handshake = (
                f"GET /{path} HTTP/1.1\r\n"
                f"Host: {host}:{port_str}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {sec_key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            self.s.sendall(handshake.encode())
            resp = self.s.recv(4096).decode(errors="ignore")
            if "101" not in resp:
                raise ConnectionError(f"CDP WebSocket handshake failed: {resp[:100]}")
        self.msg_id = 1

    def send(self, method: str, params: dict | None = None) -> int:
        mid = self.msg_id
        self.msg_id += 1
        payload = json.dumps({"id": mid, "method": method, "params": params or {}}).encode("utf-8")
        frame = bytearray([0x81])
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
        return mid

    def recv(self, target_id: int | None = None, timeout: float = 8.0) -> dict | None:
        start = time.time()
        self.s.settimeout(timeout)
        while time.time() - start < timeout:
            try:
                header = self.s.recv(2)
            except (socket.timeout, OSError):
                break
            if len(header) < 2:
                continue
            b2 = header[1]
            is_masked = bool(b2 & 0x80)
            payload_len = b2 & 0x7F
            if payload_len == 126:
                ext = self.s.recv(2)
                if len(ext) < 2:
                    break
                payload_len = int.from_bytes(ext, "big")
            elif payload_len == 127:
                ext = self.s.recv(8)
                if len(ext) < 8:
                    break
                payload_len = int.from_bytes(ext, "big")
            mask_key = self.s.recv(4) if is_masked else None
            data = bytearray()
            while len(data) < payload_len:
                chunk = self.s.recv(min(4096, payload_len - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            if is_masked and mask_key:
                data = bytearray(b ^ mask_key[i % 4] for i, b in enumerate(data))
            text = data.decode("utf-8", errors="ignore")
            try:
                msg = json.loads(text)
                if target_id is None or msg.get("id") == target_id:
                    return msg
            except Exception:
                pass
        return None

    def evaluate(self, expression: str) -> any:
        mid = self.send("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True
        })
        res = self.recv(target_id=mid)
        if res and "result" in res:
            inner = res["result"].get("result", {})
            return inner.get("value")
        return None

    def close(self) -> None:
        try:
            self.s.close()
        except Exception:
            pass


def get_apollo_tab(port: int = 9222, fetch_json=None) -> dict | None:
    """Discover the active Apollo tab from Chrome remote debugging endpoint."""
    url = f"http://127.0.0.1:{port}/json"
    try:
        if fetch_json is not None:
            tabs = fetch_json(url)
        else:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                tabs = json.loads(resp.read().decode("utf-8"))
        for t in tabs:
            tab_url = t.get("url", "")
            if "apollo.io" in tab_url and t.get("type") == "page":
                return t
        for t in tabs:
            if "apollo.io" in t.get("url", ""):
                return t
    except Exception:
        pass
    return None


def query_mx_doh(domain: str, fetch_doh=None) -> list[str]:
    """Resolve DNS MX records for domain via Google DNS-over-HTTPS (port 443)."""
    url = f"https://dns.google/resolve?name={domain}&type=MX"
    try:
        if fetch_doh is not None:
            data = fetch_doh(url)
        else:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        answers = data.get("Answer", [])
        return [a["data"] for a in answers if a.get("type") == 15]
    except Exception:
        return []


def _clean_mx_host(raw_record: str) -> str:
    cleaned = raw_record.strip().rstrip(".")
    parts = cleaned.split()
    return parts[-1] if len(parts) > 1 else cleaned


def classify_mail_provider(mx_records: list[str]) -> tuple[str, str]:
    """Identify enterprise email infrastructure from resolved MX records."""
    if not mx_records:
        return "Unresolved / Pending Review", "None"
    _clean_mx_host(mx_records[0]).lower()
    for item in mx_records:
        it = item.lower()
        cleaned_host = _clean_mx_host(item)
        if "mail.protection.outlook.com" in it:
            return "Microsoft 365 Exchange Online", cleaned_host
        if "pphosted.com" in it:
            return "Proofpoint Enterprise Protection", cleaned_host
        if "aspmx.l.google.com" in it or "googlemail.com" in it or "google.com" in it:
            return "Google Workspace Enterprise", cleaned_host
        if "mimecast.com" in it:
            return "Mimecast Security Gateway", cleaned_host
        if "trendmicro.com" in it:
            return "Trend Micro Enterprise Security", cleaned_host
        if "messagelabs.com" in it or "symantec.com" in it:
            return "Broadcom / Symantec Cloud", cleaned_host
        if "corpinter.net" in it:
            return "Mercedes-Benz Enterprise Gateway", cleaned_host
        if "intel.com" in it:
            return "Intel Global Gateway", cleaned_host
        if "infineon.com" in it:
            return "Infineon Corporate Infrastructure", cleaned_host
    return "Enterprise Corporate Gateway", _clean_mx_host(mx_records[0])


def format_corporate_email(name: str, domain: str) -> str | None:
    """Format standard first.last@domain enterprise email syntax."""
    parts = [p for p in re.split(r"[\s\.\-]+", name) if p]
    if len(parts) < 2:
        return None
    first = "".join(c for c in parts[0] if c.isalpha()).lower()
    last = "".join(c for c in parts[-1] if c.isalpha()).lower()
    if not first or not last or not domain:
        return None
    return f"{first}.{last}@{domain.lower()}"


def infer_domain_for_company(company: str) -> str | None:
    """Match company name against known enterprise directory or normalize name."""
    co_lower = company.lower().strip()
    for key, dom in DEFAULT_ENTERPRISE_DOMAINS.items():
        if key in co_lower:
            return dom
    cleaned = re.sub(r"\b(sdn\s+bhd|bhd|berhad|pte\s+ltd|ltd|inc|corp|corporation)\b", "", co_lower, flags=re.I).strip()
    slug = "".join(c for c in cleaned if c.isalnum() or c == "-")
    if slug:
        return f"{slug}.com"
    return None


def collect(
    port: int = 9222,
    max_leads: int = 25,
    fetch_tabs=None,
    client_factory=None,
    fetch_doh=None,
    now: datetime | None = None,
) -> tuple[list[dict], list[str]]:
    """Collect decision-maker leads from an active Apollo CDP browser session."""
    if now is None:
        now = datetime.now(timezone.utc)
    problems: list[str] = []

    tab = get_apollo_tab(port=port, fetch_json=fetch_tabs)
    if not tab:
        raise ConnectionError(
            f"No active Apollo tab found on port {port}. "
            f"Ensure Chrome is running with --remote-debugging-port={port} and an Apollo tab is open."
        )

    ws_url = tab.get("webSocketDebuggerUrl")
    if not ws_url:
        raise ConnectionError("Apollo tab missing webSocketDebuggerUrl")

    tab_url = tab.get("url", "https://app.apollo.io")

    client = None
    try:
        if client_factory is not None:
            client = client_factory(ws_url)
        else:
            client = CDPClient(ws_url)

        raw_leads = client.evaluate(JS_EXTRACT) or []
    except Exception as error:
        problems.append(f"apollo cdp evaluation: {error}")
        return [], problems
    finally:
        if client is not None:
            client.close()

    collected: list[dict] = []
    seen: set[tuple[str, str]] = set()

    for item in raw_leads:
        if len(collected) >= max_leads:
            break
        name = (item.get("name") or "").strip()
        company = (item.get("company") or "").strip()
        title = (item.get("title") or "").strip()
        linkedin_url = (item.get("linkedin_url") or "").strip()
        industry = (item.get("industry") or "").strip().lower()

        if not company or not name or len(name) < 2:
            continue

        pair_key = (name.lower(), company.lower())
        if pair_key in seen:
            continue
        seen.add(pair_key)

        domain = infer_domain_for_company(company)
        provider = "Unresolved / Pending Review"
        primary_mx = "None"

        if domain:
            mx_records = query_mx_doh(domain, fetch_doh=fetch_doh)
            provider, primary_mx = classify_mail_provider(mx_records)

        signals: list[str] = []
        if domain:
            signals.append(f"import domain (unverified): {domain}")
        if title:
            signals.append(f"title: {title}")
            signals.append(f"contact: {name} ({title})")
        else:
            signals.append(f"contact: {name}")

        if linkedin_url:
            signals.append(f"linkedin: {linkedin_url}")

        if provider != "Unresolved / Pending Review":
            signals.append(f"mx_provider: {provider}")
            signals.append(f"mx_host: {primary_mx}")

        lead_record = {
            "company": company,
            "source": "apollo:cdp",
            "source_url": tab_url,
            "collected_at": now.isoformat(),
            "website": None,
            "domain": None,
            "email": None,
            "email_source_url": None,
            "industry": industry if industry else None,
            "signals": signals,
        }
        collected.append(lead_record)

    return collected, problems
