"""Rule-based lead scoring with human-readable point reasons."""

import lead_schema as ls

TARGET_INDUSTRIES = (
    "clinic",
    "dental",
    "cafe",
    "restaurant",
    "bakery",
    "tuition",
    "workshop",
    "construction",
    "retail",
    "salon",
)

_SITE_SIGNAL_RULES = (
    ("site: http only", 15, "+15 site does not use https"),
    ("site: no mobile viewport", 20, "+20 site not set up for phones"),
    ("site: no whatsapp link", 10, "+10 no WhatsApp chat link on site"),
    ("site: old copyright", 10, "+10 site looks out of date (old copyright year)"),
    ("health: domain does not resolve", 20, "+20 website domain does not load (expired or misconfigured)"),
    ("health: parked or expired page", 20, "+20 website shows a parked or expired page"),
    ("health: homepage shows an error", 25, "+25 homepage shows an error to visitors"),
    ("health: invalid https certificate", 15, "+15 browsers show a security warning (bad https certificate)"),
    ("health: outdated site software", 10, "+10 site runs outdated software"),
    ("health: slow homepage", 10, "+10 homepage is slow to load"),
)


def score_lead(lead: dict) -> tuple[int, list[str]]:
    """Compute a clamped 0..100 score and ordered list of '+N reason' strings."""
    points = 0
    reasons: list[str] = []
    signals = lead.get("signals") or []

    website = lead.get("website")
    domain = lead.get("domain") or (ls.normalize_domain(website) if website else None)
    if not website or not domain or ls.is_shared_host(domain):
        if any(isinstance(s, str) and s.startswith((
            "import domain (unverified): ", "import domain not confirmed: "
        )) for s in signals):
            reasons.append("+0 website not confirmed (imported domain)")
        else:
            points += 30
            reasons.append("+30 no website on record")
    else:
        signal_set = {s for s in signals if isinstance(s, str)}
        for signal_name, weight, reason_text in _SITE_SIGNAL_RULES:
            if signal_name in signal_set:
                points += weight
                reasons.append(reason_text)

    if "signal: boutique_no_hr" in signals:
        points += 10
        reasons.append("+10 small boutique firm (no HR gatekeeper)")

    for sig in signals:
        if isinstance(sig, str) and sig.startswith("hiring: "):
            title = sig[len("hiring: "):].strip()
            if title:
                points += 15
                reasons.append(f"+15 hiring for manual work: {title}")
                break

    for sig in signals:
        if isinstance(sig, str) and sig.startswith("social-intent: "):
            detail = sig[len("social-intent: "):].strip()
            if detail:
                points += 15
                reasons.append(f"+15 public social intent post: {detail}")
                break

    industry = (lead.get("industry") or "").strip().lower()
    if industry in TARGET_INDUSTRIES:
        points += 15
        reasons.append(f"+15 target industry: {industry}")

    if lead.get("email"):
        points += 10
        reasons.append("+10 email printed on own site")
    elif lead.get("phone"):
        points += 5
        reasons.append("+5 phone number listed")
    else:
        reasons.append("+0 no contact route found")

    clamped = max(0, min(100, points))
    return clamped, reasons
