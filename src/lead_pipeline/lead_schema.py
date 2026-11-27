"""Shared lead schema, normalisers, deduplication keys, and file-safe names."""

from datetime import datetime, timezone
import hashlib
import math
import re
import unicodedata
from urllib.parse import urlsplit

SCHEMA_VERSION = 1

STAGES = ("collected", "enriched", "scored", "drafted")

FIELDS = (
    "lead_id",
    "company",
    "source",
    "source_url",
    "collected_at",
    "website",
    "domain",
    "phone",
    "email",
    "email_source_url",
    "industry",
    "signals",
    "score",
    "reasons",
    "stage",
    "errors",
    "draft",
    "schema_version",
    "rating",
    "review_count",
    "place_id",
)

SHARED_HOSTS = (
    "facebook.com",
    "fb.com",
    "fb.me",
    "m.me",
    "instagram.com",
    "wa.me",
    "wa.link",
    "wasap.my",
    "api.whatsapp.com",
    "whatsapp.com",
    "t.me",
    "linktr.ee",
    "bit.ly",
    "google.com",
    "google.com.my",
    "goo.gl",
    "forms.gle",
    "business.site",
    "tiktok.com",
    "youtube.com",
    "x.com",
    "twitter.com",
    "linkedin.com",
    "shopee.com.my",
    "lazada.com.my",
)

_SCHEME_PREFIX_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_HTTP_SCHEME_RE = re.compile(r"^https?://", re.I)
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_PHONE_STRIP_RE = re.compile(r"[ \-.()]")
_NATIONAL_PHONE_RE = re.compile(r"^[1-9][0-9]{7,9}$")
_EMAIL_RE = re.compile(r"^[a-z0-9._%+-]{1,64}@[a-z0-9-]{1,63}(?:\.[a-z0-9-]{1,63}){1,10}$")
_FILE_EXT_TLDS = frozenset({"png", "jpg", "jpeg", "gif", "svg", "webp", "css", "js"})


def is_shared_host(domain: str | None) -> bool:
    """Return True if domain is a shared social/directory/marketplace host."""
    if not isinstance(domain, str) or not domain:
        return False
    host = domain.lower()
    return any(host == shared or host.endswith("." + shared) for shared in SHARED_HOSTS)


def is_http_url(value) -> bool:
    """Return True if value is a string with an http/https scheme and a host."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or any(ch.isspace() for ch in text):
        return False
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


def clean_text(value) -> str:
    """Turn whitespace into spaces, drop Cc/Cf/Cs chars, collapse spaces, and strip."""
    if not isinstance(value, str):
        return ""
    spaced = "".join(" " if ch.isspace() else ch for ch in value)
    filtered = "".join(
        ch for ch in spaced
        if unicodedata.category(ch) not in ("Cc", "Cf", "Cs")
    )
    return " ".join(filtered.split())


def normalize_domain(value, *, strict_port: bool = False) -> str | None:
    """Normalise a URL or hostname to its registrable/subdomain host or None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or any(ch.isspace() for ch in text):
        return None

    if _SCHEME_PREFIX_RE.match(text):
        if not _HTTP_SCHEME_RE.match(text):
            return None
        url_text = text
    elif "://" in text or ":" in text.split("/", 1)[0].split(".", 1)[0]:
        return None
    else:
        url_text = "http://" + text

    try:
        parts = urlsplit(url_text)
        port = parts.port
    except ValueError:
        return None

    if "[" in parts.netloc or "]" in parts.netloc:
        return None

    allowed_ports = (None, 80, 443) if strict_port else (None, 80, 443, 8080)
    if port not in allowed_ports:
        return None

    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host.endswith("."):
        host = host[:-1]

    if not host or len(host) > 253 or "." not in host:
        return None

    labels = host.split(".")
    if any(not _LABEL_RE.fullmatch(label) for label in labels):
        return None
    if labels[-1].isdigit() or all(label.isdigit() for label in labels):
        return None

    return host


def normalize_website(value) -> tuple[str | None, str | None]:
    """Return (canonical_website, domain) or (None, None) when validation fails."""
    if not isinstance(value, str):
        return None, None
    cleaned = clean_text(value)
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return None, None

    domain = normalize_domain(cleaned, strict_port=True)
    if domain is None:
        return None, None

    if _HTTP_SCHEME_RE.match(cleaned):
        parts = urlsplit(cleaned)
        host = (parts.hostname or "").lower()
        if not host:
            return None, None
        return f"{parts.scheme.lower()}://{host}{parts.path}", domain

    parts = urlsplit("http://" + cleaned)
    if "@" in parts.netloc or parts.port is not None:
        return None, None
    return cleaned, domain


def normalize_phone(value) -> str | None:
    """Normalise a Malaysian phone number to +60<national> or None."""
    if not isinstance(value, str):
        return None
    cleaned = _PHONE_STRIP_RE.sub("", value.strip())
    if not cleaned:
        return None

    if cleaned.startswith("+60"):
        national = cleaned[3:]
    elif cleaned.startswith("60"):
        national = cleaned[2:]
    elif cleaned.startswith("0"):
        national = cleaned[1:]
    else:
        return None

    if not _NATIONAL_PHONE_RE.fullmatch(national):
        return None
    return "+60" + national


def normalize_email(value) -> str | None:
    """Normalise an email address to lowercase or None if invalid/asset name."""
    if not isinstance(value, str):
        return None
    email = value.strip().lower()
    if not email or len(email) > 254 or not _EMAIL_RE.fullmatch(email):
        return None
    last_label = email.rsplit(".", 1)[-1]
    if not last_label.isalpha() or not last_label.isascii() or last_label in _FILE_EXT_TLDS:
        return None
    return email


def dedupe_keys(lead: dict) -> list[str]:
    """Return deduplication keys for a lead in priority order."""
    keys: list[str] = []
    domain = lead.get("domain")
    if isinstance(domain, str) and domain and not is_shared_host(domain):
        keys.append(f"dom:{domain}")
    phone = lead.get("phone")
    if isinstance(phone, str) and phone:
        keys.append(f"tel:{phone}")
    email = lead.get("email")
    if isinstance(email, str) and email:
        keys.append(f"mail:{email}")
    if not keys:
        company = clean_text(lead.get("company") or "").casefold()
        keys.append(f"name:{company}")
    return keys


def make_lead(raw: dict, now: datetime | None = None) -> dict:
    """Validate and construct a canonical lead record from a raw dictionary."""
    if not isinstance(raw, dict):
        raise ValueError("raw lead must be a dict")

    raw_company = raw.get("company")
    if not isinstance(raw_company, str):
        raise ValueError("company must be a string")
    company = clean_text(raw_company)[:200].rstrip()
    if not company:
        raise ValueError("company must not be empty")

    raw_source = raw.get("source")
    if not isinstance(raw_source, str):
        raise ValueError("source must be a string")
    source = clean_text(raw_source)[:100].rstrip()
    if not source:
        raise ValueError("source must not be empty")

    raw_source_url = raw.get("source_url")
    if not is_http_url(raw_source_url):
        raise ValueError("source_url must be an http or https URL with a host")
    source_url = raw_source_url.strip()

    if now is None:
        now = datetime.now(timezone.utc)
    raw_collected_at = raw.get("collected_at")
    if isinstance(raw_collected_at, str) and clean_text(raw_collected_at):
        collected_at = clean_text(raw_collected_at)
    else:
        collected_at = now.isoformat()

    website, domain = normalize_website(raw.get("website"))

    phone = normalize_phone(raw.get("phone"))

    raw_email_source = raw.get("email_source_url")
    norm_email = normalize_email(raw.get("email"))
    if norm_email is not None and is_http_url(raw_email_source):
        email = norm_email
        email_source_url = raw_email_source.strip()
    else:
        email = None
        email_source_url = None

    raw_industry = raw.get("industry")
    cleaned_industry = clean_text(raw_industry).lower()[:100].rstrip() if isinstance(raw_industry, str) else ""
    industry = cleaned_industry if cleaned_industry else None

    signals: list[str] = []
    raw_signals = raw.get("signals")
    if isinstance(raw_signals, (list, tuple)):
        for item in raw_signals:
            if isinstance(item, str):
                cleaned_sig = clean_text(item)[:200].rstrip()
                if cleaned_sig and cleaned_sig not in signals:
                    signals.append(cleaned_sig)

    lead = {
        "lead_id": "",
        "company": company,
        "source": source,
        "source_url": source_url,
        "collected_at": collected_at,
        "website": website,
        "domain": domain,
        "phone": phone,
        "email": email,
        "email_source_url": email_source_url,
        "industry": industry,
        "signals": signals,
        "score": None,
        "reasons": [],
        "stage": "collected",
        "errors": [],
        "draft": None,
        "schema_version": SCHEMA_VERSION,
        "rating": _clean_rating(raw.get("rating")),
        "review_count": _clean_review_count(raw.get("review_count")),
        "place_id": _clean_place_id(raw.get("place_id")),
    }
    lead["lead_id"] = dedupe_keys(lead)[0]
    return lead


def _clean_rating(value) -> float | None:
    """Return a 0..5 star rating rounded to one decimal, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or not 0 <= value <= 5:
        return None
    return round(float(value), 1)


def _clean_review_count(value) -> int | None:
    """Return a non-negative integer review count, or None."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _clean_place_id(value) -> str | None:
    """Return a cleaned Google place id (max 200 chars), or None."""
    if not isinstance(value, str):
        return None
    cleaned = clean_text(value)[:200].rstrip()
    return cleaned or None


def safe_name(lead_id: str) -> str:
    """Return a filesystem-safe, distinct name for a lead_id."""
    text = str(lead_id)
    slug = re.sub(r"[^a-z0-9.-]+", "-", text.lower())
    while "--" in slug or ".." in slug:
        slug = re.sub(r"-{2,}", "-", slug)
        slug = re.sub(r"\.{2,}", ".", slug)
    slug = slug.lstrip(".-").rstrip(".-")
    slug = slug[:80].rstrip(".-")
    while "--" in slug or ".." in slug:
        slug = re.sub(r"-{2,}", "-", slug)
        slug = re.sub(r"\.{2,}", ".", slug)
    slug = slug.lstrip(".-").rstrip(".-")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    if not slug:
        return digest
    return f"{slug}-{digest}"
