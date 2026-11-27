"""Turn scored lead pains into practical builds with supporting evidence."""

from urllib.parse import urlsplit

from local_scoring import BAD_SITE_SIGNALS


def recommend(item):
    pains = set(item.get("pains") or [])
    signals = item.get("signals") or []
    website = item.get("website") or ""
    result = []

    evidence = []
    if "no website" in pains:
        evidence.append("Google Maps listing has no website")
    if "social page only" in pains:
        parsed = urlsplit(website)
        evidence.append(f"Google Maps listing links only to {parsed.netloc}{parsed.path}")
    if evidence:
        result.append({"build": "website", "evidence": evidence})
    if "bad website" in pains:
        evidence = [reason for signal, _, reason in BAD_SITE_SIGNALS if signal in signals]
        result.append({"build": "website rebuild", "evidence": evidence})
    if "no online booking" in pains:
        result.append({"build": "online booking", "evidence": [f"no booking link found on {website}"]})
    if "no whatsapp chat" in pains:
        result.append({"build": "WhatsApp chat and auto-reply", "evidence": [f"no WhatsApp link found on {website}"]})
    if pains & {"low rating", "few reviews"}:
        rating, reviews = item.get("rating"), item.get("review_count")
        review_word = "review" if reviews == 1 else "reviews"
        evidence = ("no Google reviews yet" if rating is None or reviews is None else
                    f"Google rating {rating} from {reviews} {review_word}")
        result.append({"build": "review request flow", "evidence": [evidence]})
    if item.get("lane") == "law":
        fit = [s[5:] for s in signals if isinstance(s, str) and s.startswith("fit: ") and s[5:]]
        if fit:
            result.append({"build": "medical chronologies", "evidence": [f"site mentions {', '.join(fit)}"]})
    return result
