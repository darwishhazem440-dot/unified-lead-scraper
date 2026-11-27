"""Lead store, multi-stage pipeline runner, website signal extractor, and CSV export."""

import copy
import csv
from datetime import datetime, timezone
import html as html_lib
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import secrets
import tempfile
import unicodedata
from urllib.parse import unquote, urlsplit

from csv_dedupe import escape_cell
import lead_schema as ls
import runner_core
import scoring

ALLOWED_UPDATES = (
    "website",
    "phone",
    "email",
    "email_source_url",
    "industry",
    "signals",
)


class PartialUpdates(dict):
    """Enrichment updates paired with the error that caused partial completion."""

    def __init__(self, updates: dict, error: Exception):
        super().__init__(updates)
        self.error = error

CSV_COLUMNS = (
    "lead_id",
    "company",
    "score",
    "reasons",
    "website",
    "phone",
    "email",
    "email_source_url",
    "industry",
    "signals",
    "source",
    "source_url",
    "stage",
)

_WHATSAPP_MARKERS = ("wa.me/", "api.whatsapp.com/", "whatsapp://")
_EMAIL_TOKEN_RE = re.compile(
    r"(?<![a-zA-Z0-9._%+-])"
    r"[a-zA-Z0-9._%+-]{1,64}@[a-zA-Z0-9-]{1,63}(?:\.[a-zA-Z0-9-]{1,63}){1,8}"
)
_COPYRIGHT_NOTICE_RE = re.compile(
    r"(?i)(?:©|\(\s{0,2}c\s{0,2}\)|\bcopyright\b)"
    r"[\s,.:;©()]{0,12}"
    r"(?:(?:\bcopyright\b|\(\s{0,2}c\s{0,2}\))[\s,.:;©()]{0,12})?"
    r"((?:19|20)\d{2}(?:\s{0,4}(?:[-–—/,]|to)\s{0,4}(?:19|20)\d{2}){0,4})"
)
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
_MAX_HTML_CHARS = 300_000


def apply_updates(lead: dict, updates: dict) -> dict:
    """Apply allowed enrichment updates to empty fields on lead and merge signals."""
    if not isinstance(updates, dict):
        return lead

    had_website = bool(lead.get("website"))
    before = (
        lead.get("email"),
        lead.get("phone"),
        lead.get("website"),
        lead.get("industry"),
        list(lead.get("signals") or []),
    )

    if not lead.get("website") and "website" in updates:
        website, domain = ls.normalize_website(updates.get("website"))
        if domain is not None:
            lead["website"] = website
            lead["domain"] = domain

    lead["domain"] = ls.normalize_domain(lead["website"]) if lead.get("website") else None

    if not lead.get("phone") and "phone" in updates:
        phone = ls.normalize_phone(updates.get("phone"))
        if phone is not None:
            lead["phone"] = phone

    if not lead.get("email") and "email" in updates and "email_source_url" in updates:
        norm_email = ls.normalize_email(updates.get("email"))
        raw_source_url = updates.get("email_source_url")
        if norm_email is not None and ls.is_http_url(raw_source_url):
            lead["email"] = norm_email
            lead["email_source_url"] = raw_source_url.strip()

    if not lead.get("industry") and "industry" in updates:
        raw_industry = updates.get("industry")
        cleaned_industry = ls.clean_text(raw_industry).lower()[:100].rstrip() if isinstance(raw_industry, str) else ""
        if cleaned_industry:
            lead["industry"] = cleaned_industry

    if "signals" in updates and isinstance(updates.get("signals"), (list, tuple)):
        signals = lead.setdefault("signals", [])
        for item in updates["signals"]:
            if isinstance(item, str):
                cleaned_sig = ls.clean_text(item)[:200].rstrip()
                if cleaned_sig and cleaned_sig not in signals:
                    signals.append(cleaned_sig)

    after = (
        lead.get("email"),
        lead.get("phone"),
        lead.get("website"),
        lead.get("industry"),
        list(lead.get("signals") or []),
    )
    if not had_website and lead.get("website") and lead.get("stage") in ("enriched", "scored", "drafted"):
        lead["stage"] = "collected"
        lead["draft"] = None
        lead["score"] = None
        lead["reasons"] = []
    elif after != before and lead.get("stage") in ("scored", "drafted"):
        lead["stage"] = "enriched"
        lead["draft"] = None

    return lead


def _is_valid_lead_record(lead) -> bool:
    if not isinstance(lead, dict):
        return False
    for key in ("company", "source"):
        val = lead.get(key)
        if not isinstance(val, str) or not val.strip():
            return False
    if not ls.is_http_url(lead.get("source_url")):
        return False
    if lead.get("stage") not in ls.STAGES:
        return False
    for key in ("signals", "reasons", "errors"):
        val = lead.get(key)
        if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
            return False
    score = lead.get("score")
    if score is not None and (isinstance(score, bool) or not isinstance(score, int)):
        return False
    lead_id = lead.get("lead_id")
    if not isinstance(lead_id, str) or not lead_id.strip():
        return False
    draft = lead.get("draft")
    if draft is not None and not isinstance(draft, dict):
        return False
    for key in ("website", "domain", "phone", "email", "email_source_url", "industry"):
        val = lead.get(key)
        if val is not None and not isinstance(val, str):
            return False
    rating = lead.get("rating")
    if rating is not None and (isinstance(rating, bool) or not isinstance(rating, (int, float))
                               or not 0 <= rating <= 5):  # NaN fails the range test too
        return False
    review_count = lead.get("review_count")
    if review_count is not None and (isinstance(review_count, bool) or not isinstance(review_count, int)
                                     or review_count < 0):
        return False
    place_id = lead.get("place_id")
    if place_id is not None and not isinstance(place_id, str):
        return False
    if "alt_keys" in lead:
        alt_keys = lead["alt_keys"]
        if not isinstance(alt_keys, list) or not all(isinstance(item, str) for item in alt_keys):
            return False
    return True


def _is_valid_store_payload(raw_store) -> bool:
    if not isinstance(raw_store, dict):
        return False
    version = raw_store.get("schema_version")
    if type(version) is not int or version > ls.SCHEMA_VERSION:
        return False
    leads = raw_store.get("leads")
    if not isinstance(leads, dict):
        return False
    return all(_is_valid_lead_record(v) for v in leads.values())


class LeadStore:
    """Persistent store of deduplicated leads backed by root/'leads.json'."""

    def __init__(self, root: Path | str):
        self.root = Path(root)
        self.path = self.root / "leads.json"
        default_store = {"schema_version": ls.SCHEMA_VERSION, "leads": {}}
        raw_store, self.problem = runner_core.load_json(self.path, default_store)
        if self.problem is None and not _is_valid_store_payload(raw_store):
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-" + secrets.token_hex(4)
            quarantine = self.path.with_name(self.path.name + ".corrupt-" + stamp)
            self.path.rename(quarantine)
            self.problem = (
                f"{self.path.name}: corrupt JSON quarantined as {quarantine.name}: "
                "unexpected store schema"
            )
            raw_store = default_store

        loaded_leads = raw_store.get("leads", {})
        self.leads: dict[str, dict] = {}
        self._index: dict[str, str] = {}
        for lead_id, lead in loaded_leads.items():
            self.leads[lead_id] = lead
            self._index_lead(lead_id, lead)
        for lead_id, lead in self.leads.items():
            for key in lead.get("alt_keys", []):
                if key.startswith(("dom:", "tel:", "mail:")):
                    self._index.setdefault(key, lead_id)

    def _index_lead(self, lead_id: str, lead: dict) -> None:
        self._index.setdefault(lead_id, lead_id)
        for key in ls.dedupe_keys(lead):
            self._index.setdefault(key, lead_id)

    def _filter_owned_updates(self, lead_id: str, updates: dict) -> dict:
        if not isinstance(updates, dict):
            return {}
        filtered = dict(updates)
        if "website" in filtered:
            _, dom = ls.normalize_website(filtered.get("website"))
            if dom and not ls.is_shared_host(dom):
                owner = self._index.get(f"dom:{dom}")
                if owner is not None and owner != lead_id:
                    filtered.pop("website", None)
                    filtered.pop("domain", None)
        if "phone" in filtered:
            phone = ls.normalize_phone(filtered.get("phone"))
            if phone:
                owner = self._index.get(f"tel:{phone}")
                if owner is not None and owner != lead_id:
                    filtered.pop("phone", None)
        if "email" in filtered:
            email = ls.normalize_email(filtered.get("email"))
            if email:
                owner = self._index.get(f"mail:{email}")
                if owner is not None and owner != lead_id:
                    filtered.pop("email", None)
                    filtered.pop("email_source_url", None)
        return filtered

    def add(self, raws, now: datetime | None = None) -> tuple[list[str], list[str]]:
        """Validate and add or merge raw leads, returning (new_ids, problems)."""
        if now is None:
            now = datetime.now(timezone.utc)
        new_ids: list[str] = []
        problems: list[str] = []
        for raw in raws:
            try:
                candidate = ls.make_lead(raw, now=now)
                keys = ls.dedupe_keys(candidate)
                existing_id = next((self._index[k] for k in keys if k in self._index), None)
                if existing_id is not None:
                    existing = self.leads[existing_id]
                    safe_updates = self._filter_owned_updates(existing_id, candidate)
                    apply_updates(existing, safe_updates)
                    self._index_lead(existing_id, existing)
                    for key in keys:
                        if key.startswith(("dom:", "tel:", "mail:")) and key not in self._index:
                            alt_keys = existing.setdefault("alt_keys", [])
                            if key not in alt_keys:
                                alt_keys.append(key)
                            self._index.setdefault(key, existing_id)
                else:
                    lead_id = candidate["lead_id"]
                    self.leads[lead_id] = candidate
                    self._index_lead(lead_id, candidate)
                    new_ids.append(lead_id)
            except Exception as error:
                problems.append(f"invalid lead: {runner_core.truncate_diagnostic(error)}")
                continue

        return new_ids, problems

    def save(self) -> None:
        """Atomically persist the store to disk."""
        runner_core.atomic_write_json(
            self.path,
            {"schema_version": ls.SCHEMA_VERSION, "leads": self.leads},
        )


def _record_lead_error(lead: dict, prefix: str, error: Exception, problems: list[str]) -> str:
    msg = f"{prefix}: {runner_core.truncate_diagnostic(error)}"
    errors = lead.setdefault("errors", [])
    errors.append(msg)
    if len(errors) > 10:
        del errors[:-10]
    problems.append(msg)
    return msg


def _handle_enrich_failure(lead: dict, error: Exception, problems: list[str]) -> bool:
    """Record an enrichment failure and advance to enriched once three failures accumulate."""
    _record_lead_error(lead, "enrich", error, problems)
    enrich_failures = sum(
        1 for err in lead.get("errors", [])
        if isinstance(err, str) and err.startswith("enrich:")
    )
    if enrich_failures < 3:
        return False
    signals = lead.setdefault("signals", [])
    if "site: could not load" not in signals:
        signals.append("site: could not load")
    lead["stage"] = "enriched"
    return True


def run_pipeline(
    root: Path | str,
    collectors: dict,
    enrich=None,
    score=scoring.score_lead,
    draft=None,
    now: datetime | None = None,
    suppressed=frozenset(),
    skip_suppressed_enrich: bool = False,
) -> dict:
    """Run collect -> enrich -> score -> draft stages with lock and crash-safe saves."""
    root_path = Path(root)
    if now is None:
        now = datetime.now(timezone.utc)
    if score is None:
        score = scoring.score_lead

    def _lead_is_suppressed(lead: dict) -> bool:
        if not suppressed:
            return False
        import outreach

        if outreach.is_suppressed(lead, suppressed):
            return True
        draft_obj = lead.get("draft")
        if isinstance(draft_obj, dict) and draft_obj.get("to"):
            return outreach.is_suppressed(
                {
                    "to": draft_obj.get("to"),
                    "domain": lead.get("domain"),
                    "phone": lead.get("phone"),
                    "alt_keys": lead.get("alt_keys"),
                },
                suppressed,
            )
        return False

    try:
        with runner_core.RunnerLock(root_path / ".lock"):
            with runner_core.RunFolder(root_path / "runs", now) as run:
                store = LeadStore(root_path)
                problems: list[str] = []
                if store.problem:
                    problems.append(store.problem)

                items, source_problems, source_code = runner_core.run_sources(collectors)
                problems.extend(source_problems)

                new_ids, add_problems = store.add(items, now=now)
                problems.extend(add_problems)
                store.save()

                enriched_count = 0
                scored_count = 0
                drafted_count = 0

                for lead_id, lead in store.leads.items():
                    if suppressed and _lead_is_suppressed(lead):
                        existing_draft = lead.get("draft")
                        if (
                            lead.get("stage") == "drafted"
                            and isinstance(existing_draft, dict)
                            and existing_draft.get("status") == "drafted"
                        ):
                            lead["draft"] = {"status": "skipped", "reason": "suppressed"}
                            store.save()

                    if lead.get("stage") == "collected":
                        if suppressed and skip_suppressed_enrich and _lead_is_suppressed(lead):
                            lead["stage"] = "enriched"
                            enriched_count += 1
                            store.save()
                        else:
                            try:
                                updates = enrich(copy.deepcopy(lead)) if enrich is not None else {}
                            except Exception as error:
                                if _handle_enrich_failure(lead, error, problems):
                                    enriched_count += 1
                                store.save()
                            else:
                                partial_error = updates.error if isinstance(updates, PartialUpdates) else None
                                safe_updates = store._filter_owned_updates(lead_id, updates)
                                apply_updates(lead, safe_updates)
                                store._index_lead(lead_id, lead)
                                if partial_error is not None:
                                    if _handle_enrich_failure(lead, partial_error, problems):
                                        enriched_count += 1
                                else:
                                    lead["stage"] = "enriched"
                                    enriched_count += 1
                                store.save()

                    if lead.get("stage") == "enriched":
                        try:
                            lead_score, lead_reasons = score(copy.deepcopy(lead))
                        except Exception as error:
                            _record_lead_error(lead, "score", error, problems)
                            store.save()
                        else:
                            lead["score"] = int(lead_score)
                            lead["reasons"] = list(lead_reasons)
                            lead["stage"] = "scored"
                            scored_count += 1
                            store.save()

                    if lead.get("stage") == "scored" and draft is not None:
                        try:
                            lead_draft = draft(copy.deepcopy(lead))
                        except Exception as error:
                            _record_lead_error(lead, "draft", error, problems)
                            store.save()
                        else:
                            lead["draft"] = lead_draft
                            lead["stage"] = "drafted"
                            drafted_count += 1
                            store.save()

                if collectors and source_code == runner_core.ExitCode.FAILED:
                    exit_code = runner_core.ExitCode.FAILED
                elif problems:
                    exit_code = runner_core.ExitCode.PARTIAL
                else:
                    exit_code = runner_core.ExitCode.OK

                receipt_summary = {
                    "new": len(new_ids),
                    "enriched": enriched_count,
                    "scored": scored_count,
                    "drafted": drafted_count,
                    "problems": problems,
                    "exit_code": exit_code,
                }
                run.receipt.update(receipt_summary)
                return {**receipt_summary, "run_dir": str(run.path)}
    except runner_core.LockBusy:
        return {
            "new": 0,
            "enriched": 0,
            "scored": 0,
            "drafted": 0,
            "problems": [],
            "exit_code": runner_core.ExitCode.BUSY,
            "run_dir": None,
        }


class _SiteHTMLParser(HTMLParser):
    """Extract viewport meta, WhatsApp links, mailto emails, and visible text in document order."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.has_viewport = False
        self.has_whatsapp = False
        self.emails: list[str] = []
        self.text_chunks: list[str] = []
        self._skip_depth = 0

    def _add_email(self, candidate: str) -> None:
        norm = ls.normalize_email(candidate)
        if norm is not None and norm not in self.emails:
            self.emails.append(norm)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        if tag_lower == "meta":
            for k, v in attrs:
                if k == "name" and (v or "").strip().lower() == "viewport":
                    self.has_viewport = True
                    break

        for k, v in attrs:
            if k == "href" and v:
                href = v.strip()
                href_lower = href.lower()
                if any(marker in href_lower for marker in _WHATSAPP_MARKERS):
                    self.has_whatsapp = True
                if href_lower.startswith("mailto:"):
                    raw_addr = unquote(href[7:].split("?", 1)[0].split("#", 1)[0])
                    for part in raw_addr.split(","):
                        self._add_email(part)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
            return
        self.text_chunks.append(data)
        for match in _EMAIL_TOKEN_RE.finditer(data):
            self._add_email(match.group(0))


def site_signals(html: str, url: str, year: int) -> dict:
    """Inspect a website's HTML and URL to return {'signals': [...], 'emails': [...]}."""
    text_html = html[:_MAX_HTML_CHARS] if isinstance(html, str) else ""
    parser = _SiteHTMLParser()
    parser.feed(text_html)
    parser.close()

    signals: list[str] = []
    scheme = urlsplit((url or "").strip()).scheme.lower()
    if scheme == "http":
        signals.append("site: http only")
    if not parser.has_viewport:
        signals.append("site: no mobile viewport")
    if not parser.has_whatsapp:
        signals.append("site: no whatsapp link")

    unescaped = html_lib.unescape(" ".join(parser.text_chunks))
    years: list[int] = []
    for match in _COPYRIGHT_NOTICE_RE.finditer(unescaped):
        for y_str in _YEAR_RE.findall(match.group(1)):
            years.append(int(y_str))
    if years and (year - max(years)) >= 3:
        signals.append("site: old copyright")

    return {"signals": signals, "emails": parser.emails}


def make_site_enricher(fetch, year: int):
    """Create an enrich(lead) callable using the injected fetch(url) function."""
    def enrich(lead: dict) -> dict:
        raw_website = lead.get("website")
        website = raw_website.strip() if isinstance(raw_website, str) else ""
        raw_domain = lead.get("domain")
        lead_domain = ls.normalize_domain(raw_domain) if isinstance(raw_domain, str) else None
        if not website or not lead_domain or ls.is_shared_host(lead_domain):
            return {}
        raw_url = website if re.match(r"^https?://", website, re.I) else "https://" + website
        parts = urlsplit(raw_url)
        host = (parts.hostname or "").lower().rstrip(".")
        if not host:
            return {}
        url = f"{parts.scheme.lower()}://{host}"

        page_html = fetch(url)
        extracted = site_signals(page_html, url, year=year)
        updates: dict = {"signals": extracted["signals"]}
        emails = extracted["emails"]
        if emails:
            chosen = None
            for addr in emails:
                addr_domain = addr.rsplit("@", 1)[-1].lower()
                if addr_domain == lead_domain or addr_domain.endswith("." + lead_domain):
                    chosen = addr
                    break
            if chosen is not None:
                updates["email"] = chosen
                updates["email_source_url"] = url
        return updates

    return enrich


_FORMULA_START_RE = re.compile(r"^[=+\-@]")


def _strip_leading_invisible_and_space(text: str) -> str:
    nfkc = unicodedata.normalize("NFKC", text)
    idx = 0
    while idx < len(nfkc):
        ch = nfkc[idx]
        if ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf"):
            idx += 1
        else:
            break
    return nfkc[idx:]


def _escape_csv_text(text: str) -> str:
    if not text:
        return escape_cell(text)
    if text.startswith(("\t", "\r", "\n")):
        return f"'{text}"
    if unicodedata.category(text[0]) in ("Cc", "Cf"):
        stripped = _strip_leading_invisible_and_space(text)
        if _FORMULA_START_RE.match(stripped):
            return f"'{text}"
    if "\n" in text or "\r" in text:
        for line in re.split(r"[\r\n]+", text)[1:]:
            if _FORMULA_START_RE.match(_strip_leading_invisible_and_space(line)):
                return f"'{text}"
    return escape_cell(text)


def _format_csv_cell(value) -> str:
    if value is None:
        return _escape_csv_text("")
    if isinstance(value, (list, tuple)):
        return _escape_csv_text("; ".join(str(item) for item in value))
    return _escape_csv_text(str(value))


def export_csv(leads, path: Path | str) -> None:
    """Atomically write leads to a UTF-8 CSV file with formula-escaped cells."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    records = leads.values() if isinstance(leads, dict) else leads

    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8-sig",
            newline="",
            dir=out_path.parent,
            prefix="." + out_path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            writer = csv.writer(handle)
            writer.writerow([escape_cell(col) for col in CSV_COLUMNS])
            for lead in records:
                writer.writerow([_format_csv_cell(lead.get(col)) for col in CSV_COLUMNS])
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, out_path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
