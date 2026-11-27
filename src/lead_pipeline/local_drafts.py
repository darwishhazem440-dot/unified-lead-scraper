"""Short, factual outreach drafts for local business leads.

This module builds local draft dictionaries for owner review only and never transmits messages.
"""

import build_needed
import lead_schema as ls
import local_scoring
import outreach
import site_signals

TEMPLATE = "local-v1"

BANNED = (
    "hope this email finds you",
    "hope you are well",
    "hope you're well",
    "leverage",
    "cutting-edge",
    "cutting edge",
    "game-changer",
    "game changer",
    "revolutionize",
    "revolutionise",
    "seamless",
    "synergy",
    "touch base",
    "circle back",
    "unlock",
    "supercharge",
)

_CURLY_QUOTES = ("\u2018", "\u2019", "\u201c", "\u201d")

PITCH = {
    "clinic": "We set up a WhatsApp receptionist that answers patients at any hour and books them into your calendar.",
    "home": "We set up instant replies to missed calls and WhatsApp enquiries so no job request goes cold.",
    "food": "We set up WhatsApp table bookings and a simple review request after each visit.",
    "fitness": "We set up instant WhatsApp replies and trial bookings for new member enquiries.",
    "law": (
        "We prepare medical chronologies for injury and negligence files, so your team reads one clear timeline "
        "instead of the whole hospital record."
    ),
}

SUBJECT = {
    "clinic": "Patient bookings",
    "home": "Missed job enquiries",
    "food": "Table bookings",
    "fitness": "New member enquiries",
    "law": "Medical chronologies",
}


def style_problems(text: str) -> list[str]:
    """Return banned phrases found in text (case-insensitive) plus 'curly quote' when curly quotes appear."""
    if not isinstance(text, str):
        return []
    lower = text.lower()
    problems = [phrase for phrase in BANNED if phrase in lower]
    if any(ch in text for ch in _CURLY_QUOTES):
        problems.append("curly quote")
    return problems


def hook(lead: dict) -> str | None:
    """Return the first applicable factual hook for lead, or None."""
    niche_name = lead.get("niche") or lead.get("industry")
    if niche_name not in local_scoring.NICHES:
        return None
    niche = local_scoring.NICHES[niche_name]
    signals = [s for s in (lead.get("signals") or []) if isinstance(s, str)]

    if niche.lane == "law":
        fit_words = [s[5:] for s in signals if s.startswith("fit: ") and s[5:]]
        if not fit_words:
            return None
        return f"Your website says your firm handles {' and '.join(fit_words)} cases."

    rating = lead.get("rating")
    review_count = lead.get("review_count")
    review_word = "review" if review_count == 1 else "reviews"
    if rating is not None and rating < niche.low_rating:
        return (
            f"Your Google listing shows {rating} stars from {review_count} {review_word}."
        )

    signal_set = set(signals)
    if site_signals.NO_BOOKING in signal_set and niche.lane in local_scoring.BOOKING_LANES:
        return "I could not find an online booking link on your website."
    if site_signals.NO_WHATSAPP in signal_set and niche.lane in local_scoring.WHATSAPP_LANES:
        return "I could not find a WhatsApp chat link on your website."
    if review_count is not None and review_count < niche.few_reviews:
        return f"Your Google listing has {review_count} {review_word} so far."
    return None


def _compose_body(company: str, lead_hook: str, pitch: str, ask: str, sign_off: str, email_source_url: str) -> str:
    return "\n\n".join([
        f"Hi {company} team,",
        f"{lead_hook} {pitch}",
        ask,
        f"Best,\n{sign_off}",
        f"Source: {email_source_url}\n{outreach.OPT_OUT_LINE}",
    ])


def draft_for(lead: dict, *, sign_off: str) -> dict | None:
    """Build a style-checked draft dict for an emailable lead, or None when ineligible."""
    if not isinstance(lead, dict):
        return None
    to = ls.normalize_email(lead.get("email"))
    email_source_url = ls.clean_text(lead.get("email_source_url") or "")
    if not to or not email_source_url or not ls.is_http_url(email_source_url):
        return None

    lead_hook = hook(lead)
    if not lead_hook:
        return None

    niche_name = lead.get("niche") or lead.get("industry")
    if niche_name not in local_scoring.NICHES:
        return None
    niche = local_scoring.NICHES[niche_name]
    lane = lead.get("lane") or niche.lane
    if lane not in PITCH or lane not in SUBJECT:
        return None

    company = ls.clean_text(lead.get("company") or "")
    clean_sign_off = ls.clean_text(sign_off or "")
    if not company or not clean_sign_off:
        return None

    pains = lead.get("pains")
    if not isinstance(pains, (list, tuple, set)):
        pains = local_scoring.score_local_lead(
            {**lead, "niche": niche_name}, niche_name
        ).pains
    expected = build_needed.recommend({**lead, "lane": lane, "pains": pains})
    expected_names = [
        b["build"] for b in expected
        if isinstance(b, dict) and isinstance(b.get("build"), str)
    ]
    cached = lead.get("builds")
    if (isinstance(cached, (list, tuple)) and cached
            and all(isinstance(b, dict) and isinstance(b.get("build"), str)
                    and b["build"] for b in cached)
            and {b["build"] for b in cached}.issubset(set(expected_names))):
        build_names = [b["build"] for b in cached]
    else:
        build_names = expected_names

    subject, pitch = SUBJECT[lane], PITCH[lane]
    primary = build_names[0] if build_names else None
    if primary == "medical chronologies":
        subject, pitch = "Medical chronologies", PITCH["law"]
    elif primary in ("website", "website rebuild"):
        subject = "Your website"
        pitch = (
            "We build fast mobile sites with a WhatsApp chat button "
            "and clear booking steps."
        )
    elif primary == "online booking":
        subject, pitch = {
            "clinic": ("Patient bookings", "We set up an online booking page and "
                       "WhatsApp receptionist that books patients into your calendar."),
            "food": ("Table bookings", "We set up simple online and WhatsApp table "
                     "bookings for your restaurant."),
            "fitness": ("Class trial bookings", "We set up simple online booking so "
                        "new member enquiries book straight in."),
        }.get(lane, ("Online bookings", "We set up simple online booking steps on "
                     "your website so enquiries book into your calendar."))
    elif primary == "WhatsApp chat and auto-reply":
        subject, pitch = {
            "home": ("Missed job enquiries", PITCH["home"]),
            "clinic": ("WhatsApp patient replies", "We set up a WhatsApp chat link "
                       "and instant replies so patient enquiries never go unanswered."),
            "food": ("WhatsApp enquiries", "We set up a WhatsApp chat button and "
                     "instant replies so customer enquiries never go unanswered."),
            "fitness": ("WhatsApp trial replies", "We set up a WhatsApp chat link "
                        "and instant replies so new member enquiries never wait."),
        }.get(lane, ("WhatsApp chat replies", "We set up a WhatsApp chat button and "
                     "instant replies so enquiries never go unanswered."))
    elif primary == "review request flow":
        subject = "Google reviews"
        occasion, customers = (
            ("job", "customers") if lane == "home" else ("visit", "clients")
        )
        pitch = (
            f"We set up a simple Google review request flow after each {occasion} "
            f"so satisfied {customers} leave reviews."
        )

    long_ask = f"Would a two minute example for {company} be useful?"
    body = _compose_body(company, lead_hook, pitch, long_ask, clean_sign_off, email_source_url)
    if len(body.split()) >= outreach.MAX_BODY_WORDS:
        body = _compose_body(company, lead_hook, pitch, "Would a short example help?", clean_sign_off, email_source_url)

    if outreach.validate_email_style(subject, body) or style_problems(body):
        return None

    return {
        "lead_id": lead.get("lead_id") or "",
        "to": to,
        "subject": subject,
        "body": body,
        "lane": lane,
        "builds": build_names,
        "niche": niche_name,
        "email_source_url": email_source_url,
        "source_url": lead.get("source_url") or "",
        "template": TEMPLATE,
        "status": "draft-needs-approval",
    }
