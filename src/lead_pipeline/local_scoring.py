"""Per-niche pain scoring for local businesses found on Google Maps.

A business qualifies when it has at least one pain: a low Google rating for its niche, few reviews,
no website, only a social page, or a broken or dated website. Thresholds are starting assumptions for
Cheras (KL) and should be tuned once real data is in: clinics are usually rated 4.5+ with many reviews,
so a dental or aesthetic clinic under 4.3 stands out; aircon services collect fewer reviews.
"""

from dataclasses import dataclass, field

import lead_schema as ls
import site_signals


@dataclass(frozen=True)
class Niche:
    name: str
    queries: tuple[str, ...]
    low_rating: float
    few_reviews: int
    lane: str = "clinic"
    fit_words: tuple[str, ...] = ()


LAW_FIT_WORDS = (
    "personal injury",
    "running down",
    "road accident",
    "accident claim",
    "medical negligence",
    "clinical negligence",
    "kemalangan jalan raya",
    "tuntutan kecederaan",
)

NICHES = {
    "dental": Niche("dental", ("dental clinic",), 4.3, 60, "clinic"),
    "aesthetic": Niche("aesthetic", ("aesthetic clinic",), 4.3, 60, "clinic"),
    "aircon": Niche("aircon", ("aircon service", "aircon repair"), 4.2, 30, "home"),
    "gym": Niche("gym", ("gym",), 4.2, 80, "fitness"),
    "law": Niche("law", ("personal injury lawyer", "law firm"), 4.5, 40, "law", LAW_FIT_WORDS),
    "plumber": Niche("plumber", ("plumber",), 4.2, 30, "home"),
    "electrician": Niche("electrician", ("electrician",), 4.2, 30, "home"),
    "pest_control": Niche("pest_control", ("pest control",), 4.2, 30, "home"),
    "cleaning": Niche("cleaning", ("cleaning service",), 4.2, 30, "home"),
    "restaurant": Niche("restaurant", ("restaurant",), 4.0, 150, "food"),
}

BOOKING_LANES = frozenset({"clinic", "food", "fitness"})
WHATSAPP_LANES = frozenset({"clinic", "home", "food", "fitness"})
MAPS_SOURCES = frozenset({"google-places", "gosom-maps-csv", "maps-cdp"})

# signal -> (points, reason); together capped at WEBSITE_CAP
BAD_SITE_SIGNALS = (
    ("health: domain does not resolve", 30, "website domain does not load"),
    ("health: parked or expired page", 30, "website shows a parked or expired page"),
    ("health: homepage shows an error", 30, "homepage shows an error"),
    ("health: invalid https certificate", 15, "browsers show a security warning"),
    ("health: not secure in browsers", 15, "browsers mark the site Not secure"),
    ("site: no mobile viewport", 15, "site not set up for phones"),
    ("site: old copyright", 5, "site looks out of date"),
    ("health: outdated site software", 5, "site runs outdated software"),
    ("health: slow homepage", 5, "homepage is slow"),
)
WEBSITE_CAP = 30


@dataclass
class LocalScore:
    score: int
    reasons: list[str] = field(default_factory=list)
    pains: list[str] = field(default_factory=list)

    @property
    def qualifies(self) -> bool:
        return bool(self.pains)


def score_local_lead(lead: dict, niche_name: str) -> LocalScore:
    niche = NICHES[niche_name]
    is_law = niche.lane == "law"
    points = 0
    reasons: list[str] = []
    pains: list[str] = []
    rating, reviews = lead.get("rating"), lead.get("review_count")

    if lead.get("source") not in MAPS_SOURCES:
        pass  # Search lanes provide no Google rating evidence.
    elif rating is None or not reviews:
        points += 25
        reasons.append("+25 no Google rating yet")
        if not is_law:
            pains.append("few reviews")
    else:
        if rating < niche.low_rating:
            weight = 35 if rating < niche.low_rating - 0.5 else 25
            points += weight
            reasons.append(f"+{weight} Google rating {rating} is under {niche.low_rating} (bar for {niche.name})")
            if not is_law:
                pains.append("low rating")
        if reviews < niche.few_reviews:
            points += 15
            reasons.append(f"+15 only {reviews} Google reviews (under {niche.few_reviews} for {niche.name})")
            if not is_law:
                pains.append("few reviews")

    website, domain = lead.get("website"), lead.get("domain")
    if not website or not domain:
        points += 25
        reasons.append("+25 no website")
        if not is_law:
            pains.append("no website")
    elif ls.is_shared_host(domain):
        points += 20
        reasons.append("+20 only a social media page, no own website")
        if not is_law:
            pains.append("social page only")
    else:
        signals = set(lead.get("signals") or [])
        site_points, bad = 0, False
        for name, weight, text in BAD_SITE_SIGNALS:
            if name in signals and site_points < WEBSITE_CAP:
                given = min(weight, WEBSITE_CAP - site_points)
                site_points += given
                reasons.append(f"+{given} {text}")
                bad = bad or weight >= 10
        points += site_points
        if bad and not is_law:
            pains.append("bad website")
        if niche.lane in BOOKING_LANES and site_signals.NO_BOOKING in signals:
            points += 15
            reasons.append("+15 no way to book online on the website")
            pains.append("no online booking")
        if niche.lane in WHATSAPP_LANES and site_signals.NO_WHATSAPP in signals:
            points += 10
            reasons.append("+10 no WhatsApp chat link on the website")
            pains.append("no whatsapp chat")

    if is_law:
        raw_signals = lead.get("signals") or []
        fit = [s[5:] for s in raw_signals if isinstance(s, str) and s.startswith("fit: ") and s[5:]]
        if fit:
            points += 40
            reasons.append(f"+40 site lists {', '.join(fit)} work (ChronoMed fit)")
            pains.append("handles injury or negligence cases")

    if lead.get("email"):
        points += 10
        reasons.append("+10 email printed on own site")
    elif lead.get("phone"):
        points += 5
        reasons.append("+5 phone listed on Google" if lead.get("source") in MAPS_SOURCES else "+5 phone listed")

    return LocalScore(max(0, min(100, points)), reasons, pains)


def fail_reasons(lead: dict, niche_name: str) -> list[str]:
    """Explain checks that did not supply a qualifying pain or niche fit."""
    niche = NICHES[niche_name]
    reasons = []
    rating, reviews = lead.get("rating"), lead.get("review_count")
    if lead.get("source") not in MAPS_SOURCES:
        reasons.append(f"rating not checked (source {lead.get('source')})")
    else:
        if rating is not None and rating >= niche.low_rating:
            reasons.append(f"Google rating {rating} meets the {niche.low_rating} bar")
        if reviews is not None and reviews >= niche.few_reviews:
            reasons.append(f"{reviews} Google reviews (meets the {niche.few_reviews} bar)")
    domain = lead.get("domain")
    signals = set(lead.get("signals") or [])
    if lead.get("website") and domain and not ls.is_shared_host(domain):
        reasons.append("has its own website")
        if site_signals.NOT_READ in signals:
            reasons.append("website could not be read")
        else:
            if not any(name in signals for name, _, _ in BAD_SITE_SIGNALS):
                reasons.append("no website problems found")
            if niche.lane in BOOKING_LANES and site_signals.NO_BOOKING not in signals:
                reasons.append("website has online booking")
            if niche.lane in WHATSAPP_LANES and site_signals.NO_WHATSAPP not in signals:
                reasons.append("website has WhatsApp chat")
    if (niche.lane == "law" and site_signals.NOT_READ not in signals
            and not any(s.startswith("fit: ") and s[5:] for s in signals)):
        reasons.append("site lists no injury or negligence work")
    return reasons
