"""Outreach suppression list, cold-email draft renderer, daily batch builder, and approval checks.

This module never sends email or opens network connections; it only prepares and verifies local
outbox artifacts for human review.
"""

from datetime import date as date_cls, datetime
import hashlib
import json
from pathlib import Path
import re
import unicodedata

import lead_schema as ls
import runner_core

OPT_OUT_LINE = "Reply 'no thanks' and I won't contact you again."
TEMPLATE_VERSION = "cold-email-v1"
TEMPLATE_V2_VERSION = "cold-email-v2"
DEFAULT_CAP = 20
MAX_SUBJECT_CHARS = 30
MAX_BODY_WORDS = 100

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BRACKET_CHARS_RE = re.compile(r"[\[\]{}]")
_DASH_CHARS_RE = re.compile(r"[‒–—―−]")
_SPACED_HYPHEN_RE = re.compile(r"(?<=\S)\s+-{1,3}\s+(?=\S)|(?<=\w)--(?=\w)")
_LIST_LINE_RE = re.compile(r"^\s*(?:[-*•●▪]|\d{1,2}[.)])\s+\S", re.MULTILINE)
_FAKE_PREFIX_RE = re.compile(r"^\s*(?:re|fwd?)\s*:", re.IGNORECASE)
_SELF_INTRO_RE = re.compile(
    r"\b(?:my name is|i am\b|i'm\b|hope you(?:'re| are) well|just wanted to (?:introduce|reach out))\b",
    re.IGNORECASE,
)
_FREE_MAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "yahoo.com.my",
        "ymail.com",
        "hotmail.com",
        "outlook.com",
        "live.com",
        "icloud.com",
        "me.com",
        "aol.com",
        "proton.me",
        "protonmail.com",
    }
)

_SITE_OBSERVATIONS = (
    (
        "site: no mobile viewport",
        "A quick check of your website showed it is not set up for phone screens.",
    ),
    (
        "site: http only",
        "A quick check of your website showed it does not use a secure (https) connection.",
    ),
    (
        "site: no whatsapp link",
        "A quick check of your website showed it has no WhatsApp chat button.",
    ),
    (
        "site: old copyright",
        "A quick check of your website showed the copyright year has not been updated for a few years.",
    ),
)


def _clean_inline(value) -> str:
    """Clean untrusted text for draft interpolation and strip bracket characters."""
    cleaned = ls.clean_text(value)
    return ls.clean_text(_BRACKET_CHARS_RE.sub("", cleaned))


def _is_shared_host(domain: str | None) -> bool:
    if not isinstance(domain, str) or not domain:
        return False
    host = domain.lower()
    return any(host == shared or host.endswith("." + shared) for shared in ls.SHARED_HOSTS)


def _domain_keys(domain: str | None) -> list[str]:
    norm = ls.normalize_domain(domain)
    if norm is None or _is_shared_host(norm):
        return []
    result: list[str] = []
    current = norm
    while "." in current:
        result.append(f"dom:{current}")
        current = current.split(".", 1)[1]
    return result


def _is_valid_subject(subject) -> bool:
    if not isinstance(subject, str) or not subject:
        return False
    if "\r" in subject or "\n" in subject or len(subject.splitlines()) != 1:
        return False
    return not any(unicodedata.category(ch) in ("Cc", "Cf") for ch in subject)


def validate_email_style(
    subject: str,
    body: str,
    *,
    max_subject_chars: int = MAX_SUBJECT_CHARS,
    max_body_words: int = MAX_BODY_WORDS,
) -> list[str]:
    """Return a list of style violations for any outbound email (clients, internships, connections)."""
    errors: list[str] = []
    if not _is_valid_subject(subject):
        errors.append("invalid_subject")
    else:
        stripped = subject.strip()
        if len(stripped) >= max_subject_chars:
            errors.append(f"subject_too_long:{len(stripped)}>={max_subject_chars}")
        if _FAKE_PREFIX_RE.match(stripped):
            errors.append("subject_fake_prefix")

    if not isinstance(body, str) or not body.strip():
        errors.append("empty_body")
        return errors

    words = body.split()
    if len(words) >= max_body_words:
        errors.append(f"body_too_long:{len(words)}>={max_body_words}")
    if _DASH_CHARS_RE.search(body) or _SPACED_HYPHEN_RE.search(body):
        errors.append("contains_dash")
    if "!" in body:
        errors.append("contains_exclamation")
    if _LIST_LINE_RE.search(body):
        errors.append("contains_list")
    if body.count("?") > 1:
        errors.append(f"too_many_questions:{body.count('?')}")

    opening_lines = [ln.strip() for ln in body.splitlines() if ln.strip()][:2]
    if any(_SELF_INTRO_RE.search(ln) for ln in opening_lines):
        errors.append("self_intro_opener")

    return errors


def suppression_key(value) -> str | None:
    """Return a canonical suppression key ('mail:...', 'tel:...', or 'dom:...') or None."""
    email = ls.normalize_email(value)
    if email is not None:
        return f"mail:{email}"
    phone = ls.normalize_phone(value)
    if phone is not None:
        return f"tel:{phone}"
    domain = ls.normalize_domain(value)
    if domain is not None:
        return f"dom:{domain}"
    return None


def _canonical_recipient(value) -> str | None:
    """Normalize an email address and strip any +tag subaddressing on the local part."""
    email = ls.normalize_email(value)
    if email is None:
        return None
    local, _, domain_part = email.partition("@")
    if "+" in local:
        base_local = local.split("+", 1)[0]
        if base_local:
            return f"{base_local}@{domain_part}"
    return email


def _base_mail_key(key: str) -> str | None:
    if not isinstance(key, str) or not key.startswith("mail:"):
        return None
    email = ls.normalize_email(key[5:])
    if email is None:
        return None
    canonical = _canonical_recipient(email)
    if canonical is None or canonical == email:
        return None
    return f"mail:{canonical}"


def _company_domains(record: dict | None, recipient: str | None = None) -> set[str]:
    """Return non-shared, non-freemail company domains associated with a lead or log entry."""
    domains: set[str] = set()
    candidates: list[str] = []
    if isinstance(record, dict):
        if isinstance(record.get("domain"), str):
            candidates.append(record["domain"])
        if isinstance(record.get("website"), str):
            candidates.append(record["website"])
        lead_id = record.get("lead_id")
        if isinstance(lead_id, str) and lead_id.startswith("dom:"):
            candidates.append(lead_id[4:])
        if not recipient and isinstance(record.get("to"), str):
            recipient = record["to"]
        elif not recipient and isinstance(record.get("email"), str):
            recipient = record["email"]
    if isinstance(recipient, str) and "@" in recipient:
        candidates.append(recipient.rsplit("@", 1)[-1])
    for cand in candidates:
        dom = ls.normalize_domain(cand)
        if dom and not _is_shared_host(dom) and dom not in _FREE_MAIL_DOMAINS:
            domains.add(dom)
    return domains


def load_suppression(path: Path | str, required: bool = False) -> set[str]:
    """Load normalised suppression keys from a line-oriented UTF-8 file."""
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        if required:
            raise
        return set()

    keys: set[str] = set()
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if " #" in line:
            line = line.split(" #", 1)[0].strip()
        key = suppression_key(line)
        if key is None:
            raise ValueError(f"suppression file {file_path.name} line {lineno}: invalid entry {raw_line!r}")
        keys.add(key)
        base_key = _base_mail_key(key)
        if base_key is not None:
            keys.add(base_key)
    return keys


def add_suppression(path: Path | str, value: str) -> str:
    """Validate value, append its normalised form to path, and return its suppression key."""
    key = suppression_key(value)
    if key is None:
        raise ValueError(f"unrecognised suppression entry: {value!r}")
    kind, normalised = key.split(":", 1)
    if kind == "dom" and _is_shared_host(normalised):
        raise ValueError(f"cannot suppress shared host: {value!r}")
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    needs_newline = False
    try:
        raw_bytes = file_path.read_bytes()
        if raw_bytes and not raw_bytes.endswith((b"\n", b"\r")):
            needs_newline = True
    except FileNotFoundError:
        pass
    with file_path.open("a", encoding="utf-8", newline="\n") as handle:
        if needs_newline:
            handle.write("\n")
        handle.write(normalised + "\n")
    return key


def _append_key(keys: list[str], key: str | None) -> None:
    if key and key not in keys:
        keys.append(key)


def _append_email_keys(keys: list[str], raw_email) -> None:
    email = ls.normalize_email(raw_email)
    if email is None:
        return
    mail_key = f"mail:{email}"
    _append_key(keys, mail_key)
    _append_key(keys, _base_mail_key(mail_key))
    for dom_key in _domain_keys(email.partition("@")[2]):
        _append_key(keys, dom_key)


def suppression_keys(lead: dict) -> list[str]:
    """Extract all applicable suppression keys for a lead or batch item, including alt_keys."""
    if not isinstance(lead, dict):
        return []
    keys: list[str] = []
    raw_email = lead.get("email") if "email" in lead else lead.get("to")
    _append_email_keys(keys, raw_email)

    lead_domain = ls.normalize_domain(lead.get("domain")) or ls.normalize_domain(lead.get("website"))
    for dom_key in _domain_keys(lead_domain):
        _append_key(keys, dom_key)

    phone = ls.normalize_phone(lead.get("phone"))
    if phone is not None:
        _append_key(keys, f"tel:{phone}")

    for alt in lead.get("alt_keys") or ():
        if not isinstance(alt, str):
            continue
        if alt.startswith("mail:"):
            _append_email_keys(keys, alt[5:])
        elif alt.startswith("dom:"):
            for dom_key in _domain_keys(alt[4:]):
                _append_key(keys, dom_key)
        elif alt.startswith("tel:"):
            alt_phone = ls.normalize_phone(alt[4:])
            if alt_phone is not None:
                _append_key(keys, f"tel:{alt_phone}")

    return keys


def is_suppressed(lead: dict, suppressed) -> bool:
    """Return True if any of the lead's suppression keys appear in suppressed."""
    if not suppressed:
        return False
    expanded = set(suppressed)
    for item in list(expanded):
        base_key = _base_mail_key(item)
        if base_key is not None:
            expanded.add(base_key)
    return any(key in expanded for key in suppression_keys(lead))


def observation(lead: dict) -> str | None:
    """Return the highest-priority single factual observation sentence for lead, or None."""
    signals = lead.get("signals") or []
    signal_set = {s for s in signals if isinstance(s, str)}

    for signal_name, sentence in _SITE_OBSERVATIONS:
        if signal_name in signal_set:
            return sentence

    company = _clean_inline(lead.get("company") or "")
    for sig in signals:
        if isinstance(sig, str) and sig.startswith("hiring: "):
            title = _clean_inline(sig[len("hiring: "):])[:120]
            if company and title:
                return f"I saw that {company} is hiring: {title}."

    return None


def content_sha256(to: str, subject: str, body: str) -> str:
    """Compute the canonical SHA-256 hex digest over [to, subject, body]."""
    payload = json.dumps([to, subject, body], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def render_draft(
    lead: dict,
    sign_off: str = "KedaiWeb",
    privacy_notice_url: str | None = None,
) -> dict:
    """Render an outreach draft for a lead with a valid email address."""
    to = ls.normalize_email(lead.get("email"))
    if not to:
        raise ValueError("lead has no valid email")

    company = _clean_inline(lead.get("company") or "")
    if not company:
        raise ValueError("lead has no company name")

    cleaned_sign_off = _clean_inline(sign_off)
    if not cleaned_sign_off:
        raise ValueError("sign_off must not be empty")

    email_source_url = ls.clean_text(lead.get("email_source_url") or lead.get("source_url") or "")
    if not email_source_url:
        raise ValueError("lead has no email_source_url")

    raw_notice = privacy_notice_url if privacy_notice_url is not None else lead.get("privacy_notice_url")
    cleaned_notice_url: str | None = None
    if raw_notice is not None and str(raw_notice).strip():
        cleaned_notice_url = ls.clean_text(str(raw_notice))
        if not ls.is_http_url(cleaned_notice_url) or _BRACKET_CHARS_RE.search(cleaned_notice_url):
            raise ValueError("invalid privacy_notice_url")

    if lead.get("website"):
        subject = f"Quick question about {company}'s website"
    else:
        subject = f"A website for {company}"

    footer_lines = [f"I found your contact details on {email_source_url}."]
    if cleaned_notice_url is not None:
        footer_lines.append(f"Privacy notice: {cleaned_notice_url}")
    footer_lines.append(OPT_OUT_LINE)

    paragraphs: list[str] = [f"Hi {company} team,"]
    obs = observation(lead)
    if obs is not None:
        paragraphs.append(obs)
    paragraphs.extend(
        [
            (
                "I run KedaiWeb, a small web studio in Malaysia that helps local businesses with "
                "mobile-friendly websites, WhatsApp chat buttons and Google Maps links."
            ),
            (
                "I work on a fixed quote with no hidden charges. You pay 50% upfront and the "
                "remaining 50% only after you approve the finished site, with 30 days of free fixes."
            ),
            "Would you be open to a quick 15-minute call this week?",
            f"Best regards,\n{cleaned_sign_off}",
            "\n".join(footer_lines),
        ]
    )
    body = "\n\n".join(paragraphs)

    if (
        any(ch in subject or ch in body for ch in "{}[]")
        or "\r" in subject
        or "\n" in subject
        or "\r" in to
        or "\n" in to
    ):
        raise ValueError("rendered draft contains forbidden characters")

    return {
        "to": to,
        "subject": subject,
        "body": body,
        "template": TEMPLATE_VERSION,
    }


def render_draft_v2(
    lead: dict,
    sign_off: str = "KedaiWeb",
    privacy_notice_url: str | None = None,
) -> dict:
    """Render a short, style-compliant outbound draft (<30 char subject, <100 word body, no self-intro opener)."""
    to = ls.normalize_email(lead.get("email"))
    if not to:
        raise ValueError("lead has no valid email")

    company = _clean_inline(lead.get("company") or "")
    if not company:
        raise ValueError("lead has no company name")

    cleaned_sign_off = _clean_inline(sign_off)
    if not cleaned_sign_off:
        raise ValueError("sign_off must not be empty")

    email_source_url = ls.clean_text(lead.get("email_source_url") or lead.get("source_url") or "")
    if not email_source_url:
        raise ValueError("lead has no email_source_url")

    raw_notice = privacy_notice_url if privacy_notice_url is not None else lead.get("privacy_notice_url")
    cleaned_notice_url: str | None = None
    if raw_notice is not None and str(raw_notice).strip():
        cleaned_notice_url = ls.clean_text(str(raw_notice))
        if not ls.is_http_url(cleaned_notice_url) or _BRACKET_CHARS_RE.search(cleaned_notice_url):
            raise ValueError("invalid privacy_notice_url")

    candidate_subject = f"Site note for {company}" if lead.get("website") else f"Website for {company}"
    subject = candidate_subject if len(candidate_subject) < MAX_SUBJECT_CHARS else "Quick site note"

    obs = observation(lead) or f"Noticed {company} does not have a mobile site with WhatsApp chat yet."
    footer_lines = [f"Source: {email_source_url}"]
    if cleaned_notice_url is not None:
        footer_lines.append(f"Privacy: {cleaned_notice_url}")
    footer_lines.append(OPT_OUT_LINE)

    paragraphs = [
        f"Hi {company} team,",
        obs,
        "We build fast local sites with WhatsApp buttons on a fixed quote, 50% upfront and 50% after approval.",
        "Can I send a quick preview?",
        f"Best,\n{cleaned_sign_off}",
        "\n".join(footer_lines),
    ]
    body = "\n\n".join(paragraphs)

    if (
        any(ch in subject or ch in body for ch in "{}[]")
        or "\r" in to
        or "\n" in to
    ):
        raise ValueError("rendered draft contains forbidden characters")

    violations = validate_email_style(subject, body)
    if violations:
        raise ValueError(f"rendered draft failed style rules: {', '.join(violations)}")

    return {
        "to": to,
        "subject": subject,
        "body": body,
        "template": TEMPLATE_V2_VERSION,
    }


def make_draft(
    lead: dict,
    suppressed,
    sign_off: str = "KedaiWeb",
    privacy_notice_url: str | None = None,
) -> dict:
    """Produce a draft status dictionary ('drafted' or 'skipped') for a scored lead."""
    if not ls.normalize_email(lead.get("email")):
        return {"status": "skipped", "reason": "no email printed on company site"}
    if is_suppressed(lead, suppressed):
        return {"status": "skipped", "reason": "suppressed"}

    rendered = render_draft(lead, sign_off=sign_off, privacy_notice_url=privacy_notice_url)
    digest = content_sha256(rendered["to"], rendered["subject"], rendered["body"])
    return {
        **rendered,
        "status": "drafted",
        "content_sha256": digest,
    }


def _compute_batch_sha256(date: str, items: list[dict], cap: int = DEFAULT_CAP) -> str:
    payload = {
        "date": date,
        "cap": int(cap),
        "items": [[item["lead_id"], item["to"], item["content_sha256"]] for item in items],
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_batch(
    leads,
    date: str,
    cap: int = DEFAULT_CAP,
    sent_log=(),
    suppressed=frozenset(),
) -> dict:
    """Build a deterministic daily outreach batch from drafted leads."""
    sent_entries = [e for e in sent_log if isinstance(e, dict)]
    sent_lead_ids = {e.get("lead_id") for e in sent_entries if e.get("lead_id")}
    sent_recipients = {
        _canonical_recipient(e.get("to")) or str(e.get("to"))
        for e in sent_entries
        if e.get("to")
    }
    sent_domains: set[str] = set()
    for entry in sent_entries:
        sent_domains.update(_company_domains(entry, _canonical_recipient(entry.get("to")) or entry.get("to")))
    sent_today_count = sum(1 for e in sent_entries if e.get("date") == date)

    skipped: list[dict] = []
    candidates: list[tuple[dict, str, str, str, str]] = []

    for lead in leads:
        if not isinstance(lead, dict):
            continue
        draft = lead.get("draft")
        if not isinstance(draft, dict):
            continue

        lead_id = str(lead.get("lead_id") or "")
        company = str(lead.get("company") or "")
        status = draft.get("status")

        if status == "skipped":
            skipped.append(
                {
                    "lead_id": lead_id,
                    "company": company,
                    "reason": str(draft.get("reason") or "skipped"),
                }
            )
            continue

        if status != "drafted":
            continue

        raw_to = draft.get("to")
        raw_subject = draft.get("subject")
        if (
            not isinstance(raw_to, str)
            or ls.normalize_email(raw_to) != raw_to
            or not _is_valid_subject(raw_subject)
        ):
            skipped.append({"lead_id": lead_id, "company": company, "reason": "invalid draft"})
            continue

        to = raw_to
        subject = raw_subject
        body = str(draft.get("body") or "")
        recomputed_hash = content_sha256(to, subject, body)

        if is_suppressed(lead, suppressed) or is_suppressed(
            {"to": to, "domain": lead.get("domain"), "phone": lead.get("phone"), "alt_keys": lead.get("alt_keys")},
            suppressed,
        ):
            skipped.append({"lead_id": lead_id, "company": company, "reason": "suppressed"})
            continue

        recipient_key = _canonical_recipient(to) or to
        lead_domains = _company_domains(lead, recipient_key)
        if lead_id in sent_lead_ids or recipient_key in sent_recipients or (lead_domains & sent_domains):
            skipped.append({"lead_id": lead_id, "company": company, "reason": "already sent"})
            continue

        candidates.append((lead, to, subject, body, recomputed_hash))

    candidates.sort(key=lambda entry: (-int(entry[0].get("score") or 0), str(entry[0].get("lead_id") or "")))

    remaining_cap = max(0, int(cap) - sent_today_count)
    seen_recipients: set[str] = set()
    seen_domains: set[str] = set()
    items: list[dict] = []

    for lead, to, subject, body, recomputed_hash in candidates:
        lead_id = str(lead.get("lead_id") or "")
        company = str(lead.get("company") or "")
        recipient_key = _canonical_recipient(to) or to
        lead_domains = _company_domains(lead, recipient_key)

        if recipient_key in seen_recipients or (lead_domains & seen_domains):
            skipped.append({"lead_id": lead_id, "company": company, "reason": "duplicate recipient"})
            continue

        seen_recipients.add(recipient_key)
        seen_domains.update(lead_domains)
        if len(items) < remaining_cap:
            item_record = {
                "lead_id": lead_id,
                "company": company,
                "to": to,
                "subject": subject,
                "body": body,
                "content_sha256": recomputed_hash,
                "score": int(lead.get("score") or 0),
                "reasons": list(lead.get("reasons") or []),
                "domain": lead.get("domain"),
                "phone": lead.get("phone"),
            }
            if lead.get("alt_keys"):
                item_record["alt_keys"] = list(lead["alt_keys"])
            items.append(item_record)
        else:
            skipped.append({"lead_id": lead_id, "company": company, "reason": "over daily cap"})

    batch_hash = _compute_batch_sha256(date, items, cap=int(cap))
    return {
        "date": date,
        "template": TEMPLATE_VERSION,
        "cap": int(cap),
        "items": items,
        "skipped": skipped,
        "batch_sha256": batch_hash,
    }


def verify_batch(batch: dict) -> None:
    """Verify every item hash and the overall batch_sha256, raising ValueError('batch changed') on mismatch."""
    if not isinstance(batch, dict) or not isinstance(batch.get("items"), list):
        raise ValueError("batch changed")

    raw_cap = batch.get("cap")
    if isinstance(raw_cap, bool) or not isinstance(raw_cap, int) or raw_cap < 0:
        raise ValueError("batch changed")

    items = batch["items"]
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("batch changed")
        expected_content = content_sha256(
            str(item.get("to") or ""),
            str(item.get("subject") or ""),
            str(item.get("body") or ""),
        )
        if item.get("content_sha256") != expected_content:
            raise ValueError("batch changed")

    expected_batch = _compute_batch_sha256(str(batch.get("date") or ""), items, cap=raw_cap)
    if batch.get("batch_sha256") != expected_batch:
        raise ValueError("batch changed")


def _compute_approval_sha256(approval: dict) -> str:
    unsigned = {k: v for k, v in approval.items() if k != "approval_sha256"}
    encoded = json.dumps(unsigned, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def approve(batch: dict, lead_ids, sender: str, now: datetime) -> dict:
    """Create a cryptographically bound approval record for selected lead_ids in batch."""
    verify_batch(batch)

    norm_sender = ls.normalize_email(sender)
    if norm_sender is None:
        raise ValueError("invalid sender email")

    id_list = list(lead_ids)
    if not id_list or len(set(id_list)) != len(id_list):
        raise ValueError("lead_ids must be non-empty without duplicates")

    batch_ids = {item["lead_id"] for item in batch["items"]}
    if any(lead_id not in batch_ids for lead_id in id_list):
        raise ValueError("all lead_ids must belong to batch items")

    approved_set = set(id_list)
    approved_items = [
        {
            "lead_id": item["lead_id"],
            "to": item["to"],
            "content_sha256": item["content_sha256"],
            "domain": item.get("domain"),
            "phone": item.get("phone"),
        }
        for item in batch["items"]
        if item["lead_id"] in approved_set
    ]

    approval = {
        "date": batch["date"],
        "sender": norm_sender,
        "cap": int(batch["cap"]),
        "batch_sha256": batch["batch_sha256"],
        "approved_at": now.isoformat(),
        "items": approved_items,
    }
    approval["approval_sha256"] = _compute_approval_sha256(approval)
    return approval


def check_send(
    approval: dict,
    item: dict,
    sender: str,
    suppressed,
    sent_log,
    today: str,
    cap: int = DEFAULT_CAP,
) -> tuple[bool, str]:
    """Validate whether item is permitted to be sent under approval on today."""
    if not isinstance(approval, dict) or not isinstance(approval.get("items"), list):
        return False, "approval tampered"
    if approval.get("approval_sha256") != _compute_approval_sha256(approval):
        return False, "approval tampered"

    approved_cap = approval.get("cap")
    if approved_cap is not None and (isinstance(approved_cap, bool) or not isinstance(approved_cap, int) or approved_cap < 0):
        return False, "approval tampered"

    if today != approval.get("date"):
        return False, "approval expired"

    norm_sender = ls.normalize_email(sender)
    if norm_sender is None or norm_sender != approval.get("sender"):
        return False, "sender changed"

    lead_id = item.get("lead_id")
    approved_entry = next(
        (entry for entry in approval["items"] if isinstance(entry, dict) and entry.get("lead_id") == lead_id),
        None,
    )
    if approved_entry is None:
        return False, "not approved"

    if item.get("to") != approved_entry.get("to"):
        return False, "recipient changed"

    recomputed_hash = content_sha256(
        str(item.get("to") or ""),
        str(item.get("subject") or ""),
        str(item.get("body") or ""),
    )
    if recomputed_hash != approved_entry.get("content_sha256"):
        return False, "content changed"

    approved_target = {
        "to": approved_entry.get("to"),
        "domain": approved_entry.get("domain"),
        "phone": approved_entry.get("phone"),
    }
    item_target = {
        "to": item.get("to"),
        "domain": item.get("domain"),
        "phone": item.get("phone"),
        "alt_keys": item.get("alt_keys"),
    }
    if is_suppressed(approved_target, suppressed) or is_suppressed(item_target, suppressed):
        return False, "suppressed"

    sent_entries = [e for e in sent_log if isinstance(e, dict)]
    item_recipient = _canonical_recipient(item.get("to")) or item.get("to")
    item_domains = _company_domains(item, item_recipient) | _company_domains(approved_entry, approved_entry.get("to"))
    for entry in sent_entries:
        entry_recipient = _canonical_recipient(entry.get("to")) or entry.get("to")
        if entry.get("lead_id") == lead_id or (item_recipient and entry_recipient == item_recipient):
            return False, "already sent"
        if item_domains and (item_domains & _company_domains(entry, entry_recipient)):
            return False, "already sent"

    effective_cap = min(int(cap), int(approved_cap)) if approved_cap is not None else int(cap)
    sent_today = sum(1 for entry in sent_entries if entry.get("date") == today)
    if sent_today >= effective_cap:
        return False, "daily cap reached"

    return True, "ok"


def _escape_md_cell(value) -> str:
    text = ls.clean_text(str(value) if value is not None else "")
    return (
        text.replace("\\", "\\\\")
        .replace("|", r"\|")
        .replace("#", "&#35;")
        .replace("$", "&#36;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("[", "&#91;")
        .replace("]", "&#93;")
        .replace("`", "&#96;")
    )


def _ensure_inside(path: Path, root_resolved: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ValueError(f"path escapes outbox directory: {path}")
    return resolved


def _render_morning_list(batch: dict) -> str:
    date = str(batch.get("date") or "")
    batch_hash = str(batch.get("batch_sha256") or "")[:12]
    items = batch.get("items") or []
    skipped = batch.get("skipped") or []
    cap = batch.get("cap", DEFAULT_CAP)

    lines = [
        f"# Morning list {date}",
        "",
        f"Nothing has been sent. Sender: not chosen yet. Batch {batch_hash}, {len(items)} drafts, daily cap {cap}.",
        "",
        "Before any send, confirm the offer terms in the template: fixed quote, 50% upfront and 50% after approval, 30 days of free fixes.",
        "",
        "| # | Company | To | Score | Why | Draft | Hash |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]

    for idx, item in enumerate(items, start=1):
        filename = f"{ls.safe_name(item['lead_id'])}.txt"
        reasons_text = "; ".join(str(r) for r in (item.get("reasons") or [])[:3])
        row = " | ".join(
            [
                _escape_md_cell(idx),
                _escape_md_cell(item.get("company", "")),
                _escape_md_cell(item.get("to", "")),
                _escape_md_cell(item.get("score", "")),
                _escape_md_cell(reasons_text),
                _escape_md_cell(f"drafts/{filename}"),
                _escape_md_cell(str(item.get("content_sha256", ""))[:12]),
            ]
        )
        lines.append(f"| {row} |")

    lines.extend(
        [
            "",
            f"## Skipped ({len(skipped)})",
            "",
            "| Company | Reason |",
            "| --- | --- |",
        ]
    )

    for entry in skipped:
        row = " | ".join(
            [
                _escape_md_cell(entry.get("company", "")),
                _escape_md_cell(entry.get("reason", "")),
            ]
        )
        lines.append(f"| {row} |")

    return "\n".join(lines) + "\n"


def write_batch(batch: dict, out_dir: Path | str) -> dict:
    """Write batch.json, individual draft .txt files, and morning-list.md inside out_dir/date."""
    date = batch.get("date") if isinstance(batch, dict) else None
    if not isinstance(date, str) or not _DATE_RE.fullmatch(date):
        raise ValueError(f"invalid batch date: {date!r}")
    date_cls.fromisoformat(date)

    out_root = Path(out_dir).resolve()
    day_dir = Path(out_dir) / date
    day_resolved = _ensure_inside(day_dir, out_root)

    drafts_dir = day_dir / "drafts"
    _ensure_inside(drafts_dir, day_resolved)
    drafts_dir.mkdir(parents=True, exist_ok=True)

    batch_path = day_dir / "batch.json"
    _ensure_inside(batch_path, day_resolved)
    runner_core.atomic_write_json(batch_path, batch)

    draft_paths: list[Path] = []
    expected_names: set[str] = set()
    for item in batch.get("items") or []:
        filename = f"{ls.safe_name(item['lead_id'])}.txt"
        expected_names.add(filename)
        draft_path = drafts_dir / filename
        _ensure_inside(draft_path, day_resolved)
        draft_text = f"To: {item['to']}\nSubject: {item['subject']}\n\n{item['body']}\n"
        draft_path.write_text(draft_text, encoding="utf-8", newline="\n")
        draft_paths.append(draft_path)

    for existing in drafts_dir.glob("*.txt"):
        if existing.name not in expected_names:
            _ensure_inside(existing, day_resolved)
            existing.unlink(missing_ok=True)

    morning_list_path = day_dir / "morning-list.md"
    _ensure_inside(morning_list_path, day_resolved)
    morning_list_path.write_text(_render_morning_list(batch), encoding="utf-8", newline="\n")

    return {
        "batch": batch_path,
        "morning_list": morning_list_path,
        "drafts": draft_paths,
    }
