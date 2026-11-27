"""Retention sweep for daily local-finder output folders and the offered ledger."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
import shutil

MALAYSIA = timezone(timedelta(hours=8))
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_iso_date(name: str) -> date | None:
    if not isinstance(name, str) or not _DATE_RE.fullmatch(name):
        return None
    try:
        return date.fromisoformat(name)
    except ValueError:
        return None


def sweep_lists(out_dir: Path, today: date, keep_days: int = 30) -> list[str]:
    """Remove direct child YYYY-MM-DD folders older than today minus keep_days and return their names sorted."""
    root = Path(out_dir)
    if not root.exists():
        return []
    cutoff = today - timedelta(days=keep_days)
    removed: list[str] = []
    for child in root.iterdir():
        if not child.is_dir() or child.is_symlink():
            continue
        folder_date = _parse_iso_date(child.name)
        if folder_date is not None and folder_date < cutoff:
            shutil.rmtree(child)
            removed.append(child.name)
    return sorted(removed)


def prune_ledger(ledger: dict, now: datetime, *, mail_days: int = 90, day_days: int = 30) -> int:
    """Prune expired mail: keys and day entries from ledger in place, returning the number of mail: keys removed."""
    mail_cutoff = (now - timedelta(days=mail_days)).timestamp()
    offered = ledger.get("offered")
    pruned = 0
    if isinstance(offered, dict):
        expired_mail = [
            key
            for key, ts in offered.items()
            if isinstance(key, str)
            and key.startswith("mail:")
            and isinstance(ts, (int, float))
            and not isinstance(ts, bool)
            and ts < mail_cutoff
        ]
        for key in expired_mail:
            del offered[key]
        pruned = len(expired_mail)

    days = ledger.get("days")
    if isinstance(days, dict):
        day_cutoff = now.astimezone(MALAYSIA).date() - timedelta(days=day_days)
        expired_days = [
            day_key
            for day_key in days
            if (parsed := _parse_iso_date(day_key)) is not None and parsed < day_cutoff
        ]
        for day_key in expired_days:
            del days[day_key]

    return pruned
