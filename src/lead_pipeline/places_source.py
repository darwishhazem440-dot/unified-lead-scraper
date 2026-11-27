"""Google Places API (New) Text Search source with a hard, persisted free-tier request cap.

One Text Search request returns up to 20 places. Asking for rating, userRatingCount, websiteUri or
nationalPhoneNumber bills the whole request at the Text Search Enterprise SKU, whose free usage cap is
1,000 requests a month (Google pricing page, read 2026-11-16). The budget below refuses any request
beyond DEFAULT_MONTHLY_CAP (900, a 100-request margin) or the daily cap, before the request is sent.
The API key is read from the GOOGLE_PLACES_API_KEY environment variable or from Windows Credential
Manager (generic credential "leads/google-places-api-key"); it is never printed or logged.
"""

import json
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

import lead_schema as ls
import runner_core

ENDPOINT = "https://places.googleapis.com/v1/places:searchText"
KEY_ENV = "GOOGLE_PLACES_API_KEY"
CRED_TARGET = "leads/google-places-api-key"

FREE_ENTERPRISE_MONTHLY = 1000
DEFAULT_MONTHLY_CAP = 900
DEFAULT_DAILY_CAP = 30
PAGE_SIZE = 20

FIELD_MASK = ",".join((
    "places.id",
    "places.displayName",
    "places.formattedAddress",
    "places.businessStatus",
    "places.googleMapsUri",
    "places.rating",
    "places.userRatingCount",
    "places.websiteUri",
    "places.nationalPhoneNumber",
    "nextPageToken",
))

# Google API keys are URL-safe ASCII; anything else (a newline, a space) is refused before it can reach
# an HTTP header, whose error message would otherwise echo the key.
_KEY_RE = re.compile(r"[A-Za-z0-9_-]{20,128}")
_MONTH_RE = re.compile(r"\d{4}-\d{2}")
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_CLOSED = frozenset({"CLOSED_PERMANENTLY", "CLOSED_TEMPORARILY"})
_MAPS_HOSTS = ("google.com", "google.com.my", "goo.gl")


class BudgetExceeded(Exception):
    """Raised before a request that would pass the monthly or daily cap (or when usage is unknown)."""


class PlacesHTTPError(OSError):
    """The Places endpoint answered with an HTTP error; the message holds only the status code."""


@dataclass(frozen=True)
class Area:
    name: str
    lat: float
    lng: float
    radius_m: float


class RequestBudget:
    """Persisted per-month and per-day request counter that fails closed."""

    def __init__(self, path, monthly_cap: int = DEFAULT_MONTHLY_CAP, daily_cap: int = DEFAULT_DAILY_CAP,
                 lock_timeout: float = 10.0):
        for cap in (monthly_cap, daily_cap):
            if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
                raise ValueError("caps must be positive integers")
        if monthly_cap > FREE_ENTERPRISE_MONTHLY:
            raise ValueError(f"monthly cap {monthly_cap} is above the free tier ({FREE_ENTERPRISE_MONTHLY})")
        if daily_cap > monthly_cap:
            raise ValueError("daily cap cannot exceed the monthly cap")
        self.path = Path(path)
        self.monthly_cap = monthly_cap
        self.daily_cap = daily_cap
        self.lock_timeout = lock_timeout

    def _lock(self):
        """Hold the usage-ledger lock for the whole read-check-write, so two runs cannot share the last request."""
        return file_lock(self.path, self.lock_timeout, BudgetExceeded)

    def _state(self, now) -> dict:
        month, day = now.strftime("%Y-%m"), now.strftime("%Y-%m-%d")
        if not self.path.exists():
            return {"month": month, "day": day, "month_count": 0, "day_count": 0}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise BudgetExceeded(f"usage ledger {self.path.name} unreadable ({type(error).__name__}); "
                                 "check usage in the Cloud console before repairing it") from None
        if not isinstance(raw, dict):
            raise BudgetExceeded(f"usage ledger {self.path.name} is not an object")
        month_count, day_count = raw.get("month_count"), raw.get("day_count")
        for count in (month_count, day_count):
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise BudgetExceeded(f"usage ledger {self.path.name} has a missing or invalid count")
        old_month, old_day = raw.get("month"), raw.get("day")
        if not (isinstance(old_month, str) and _MONTH_RE.fullmatch(old_month)
                and isinstance(old_day, str) and _DAY_RE.fullmatch(old_day) and old_day.startswith(old_month)
                and _real_day(old_day)):
            raise BudgetExceeded(f"usage ledger {self.path.name} has a missing or invalid month or day")
        if old_day > day:
            raise BudgetExceeded(f"usage ledger {self.path.name} is dated after today; check the clock")
        if old_month != month:
            month_count = 0
        if old_day != day:
            day_count = 0
        return {"month": month, "day": day, "month_count": month_count, "day_count": day_count}

    def used(self, now) -> dict:
        state = self._state(now)
        return {"day": state["day_count"], "month": state["month_count"]}

    def reserve(self, now) -> None:
        """Count one request before it is sent; raise BudgetExceeded instead if a cap is reached."""
        with self._lock():
            state = self._state(now)
            if state["month_count"] >= self.monthly_cap:
                raise BudgetExceeded(f"monthly Places budget used ({state['month_count']}/{self.monthly_cap})")
            if state["day_count"] >= self.daily_cap:
                raise BudgetExceeded(f"daily Places budget used ({state['day_count']}/{self.daily_cap})")
            state["month_count"] += 1
            state["day_count"] += 1
            runner_core.atomic_write_json(self.path, state)


def _real_day(text: str) -> bool:
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return False
    return True


@contextmanager
def file_lock(path, timeout: float, error_cls=OSError):
    """Hold an OS lock on <path>.lock; raise error_cls if another run holds it for longer than timeout.

    The OS releases the lock if the process dies, so a crash never leaves the file blocked."""
    path = Path(path)
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                _lock_file(handle)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise error_cls(f"{path.name} is locked by another run") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            _unlock_file(handle)


def _lock_file(handle) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(handle) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_windows_credential(target: str) -> str | None:
    """Return the password of a generic Windows credential, or None (non-Windows or not stored)."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    cred_read = advapi32.CredReadW
    cred_read.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
    cred_read.restype = wintypes.BOOL
    pointer = ctypes.POINTER(CREDENTIAL)()
    if not cred_read(target, 1, 0, ctypes.byref(pointer)):  # 1 = CRED_TYPE_GENERIC
        return None
    try:
        blob = ctypes.string_at(pointer.contents.CredentialBlob, pointer.contents.CredentialBlobSize)
    finally:
        advapi32.CredFree(pointer)
    if len(blob) % 2 == 0 and blob[1::2].count(0) == len(blob) // 2:
        text = blob.decode("utf-16-le", "replace")  # cmdkey stores UTF-16LE
    else:
        text = blob.decode("utf-8", "replace")
    return text.strip() or None


def load_api_key(env=None, cred_reader=read_windows_credential) -> str | None:
    """Return the Places key from the environment, then Credential Manager, else None."""
    env = os.environ if env is None else env
    value = (env.get(KEY_ENV) or "").strip()
    if not value:
        try:
            stored = cred_reader(CRED_TARGET)
        except (OSError, ValueError, AttributeError):
            return None
        value = stored.strip() if isinstance(stored, str) else ""
    return value if _KEY_RE.fullmatch(value) else None


def live_transport(url: str, headers: dict, body: dict, timeout: float = 20) -> dict:
    """POST body as JSON to the Places endpoint and return the decoded response."""
    import urllib.error
    import urllib.request

    if url != ENDPOINT:
        raise ValueError("live transport only calls the Places Text Search endpoint")
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={**headers, "Content-Type": "application/json"},
    )
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            return json.loads(response.read(2_000_000).decode("utf-8"))
    except urllib.error.HTTPError as error:
        raise PlacesHTTPError(f"Places API returned HTTP {error.code}") from None


def text_search(query: str, area: Area, *, api_key: str, transport, budget: RequestBudget, now,
                page_token: str | None = None) -> dict:
    """Send one Text Search request (one billable request) after reserving it in the budget."""
    body = {
        "textQuery": query,
        "pageSize": PAGE_SIZE,
        "regionCode": "MY",
        "languageCode": "en",
        "locationBias": {"circle": {"center": {"latitude": area.lat, "longitude": area.lng},
                                    "radius": float(area.radius_m)}},
    }
    if page_token:
        body["pageToken"] = page_token
    headers = {"X-Goog-Api-Key": api_key, "X-Goog-FieldMask": FIELD_MASK}
    budget.reserve(now() if callable(now) else now)
    try:
        response = transport(ENDPOINT, headers, body)
    except PlacesHTTPError:
        raise
    except Exception as error:  # noqa: BLE001 - other messages may echo the request headers (the key)
        raise OSError(f"Places request failed ({type(error).__name__})") from None
    if not isinstance(response, dict):
        raise ValueError("Places response is not a JSON object")
    return response


def search_places(query: str, area: Area, *, api_key: str, transport, budget: RequestBudget, now,
                  max_pages: int = 2) -> list[dict]:
    """Follow nextPageToken for up to max_pages pages and return the places found."""
    places: list[dict] = []
    token = None
    for _ in range(max(1, max_pages)):
        response = text_search(query, area, api_key=api_key, transport=transport, budget=budget,
                               now=now, page_token=token)
        page = response.get("places") or []
        places.extend(place for place in page if isinstance(place, dict))
        token = response.get("nextPageToken")
        if not isinstance(token, str) or not token:
            break
    return places


def _maps_url(place: dict, place_id: str) -> str:
    uri = place.get("googleMapsUri")
    if ls.is_http_url(uri):
        host = (urlsplit(uri.strip()).hostname or "").lower()
        if any(host == h or host.endswith("." + h) for h in _MAPS_HOSTS):
            return uri.strip()
    return "https://www.google.com/maps/place/?q=place_id:" + quote(place_id, safe="")


def place_to_raw(place: dict, niche: str, area_name: str) -> dict | None:
    """Map one Places result to a raw lead for make_lead, or None if closed or unusable."""
    if not isinstance(place, dict):
        return None
    place_id = place.get("id")
    display = place.get("displayName")
    name = display.get("text") if isinstance(display, dict) else None
    if not isinstance(place_id, str) or not place_id.strip() or not isinstance(name, str) or not name.strip():
        return None
    if place.get("businessStatus") in _CLOSED:
        return None
    return {
        "company": name,
        "source": "google-places",
        "source_url": _maps_url(place, place_id.strip()),
        "website": place.get("websiteUri"),
        "phone": place.get("nationalPhoneNumber"),
        "industry": niche,
        "rating": place.get("rating"),
        # Places omits userRatingCount for a place with no reviews
        "review_count": place.get("userRatingCount", 0),
        "place_id": place_id,
        "signals": [f"area: {area_name}"],
    }
