"""Identify booking, WhatsApp, and visible-text signals on a page."""

import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

NO_BOOKING = "site: no booking link"
NO_WHATSAPP = "site: no whatsapp link"
NOT_READ = "site: not read"

_BOOKING_WORDS = ("book", "booking", "appointment", "reserve", "reservation", "tempah", "tempahan",
                  "temujanji", "janji temu")
_BOOKING_HOSTS = ("calendly.com", "setmore.com", "simplybook.me", "simplybook.it", "fresha.com",
                  "booksy.com", "chope.co", "eatigo.com", "tablecheck.com", "quandoo.com.my",
                  "opentable.com", "squareup.com", "acuityscheduling.com")
_BLOCK_TAGS = frozenset(("address", "article", "aside", "blockquote", "br", "div", "dl", "dt", "dd",
                         "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main",
                         "nav", "ol", "p", "section", "table", "td", "th", "tr", "ul"))
_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
# A heading like "What We Don't Do" or "Areas we do not handle" starts a section the firm does NOT offer.
_NEGATED_HEADING = re.compile(r"\b(?:don't|do not|does not|doesn't|no longer|not (?:offer|handle|accept|practi[cs]e)"
                              r"|tidak)\b")
# Inside one sentence, a fit word after "we do not ..." or "not handle ..." is something they decline.
_NEGATED_SENTENCE = re.compile(r"\b(?:(?:we|kami)\s+(?:don't|do not|no longer|are not|tidak)"
                               r"|not\s+(?:handle|offer|accept|take on|practi[cs]e))\b")


def _plain(text):
    return text.lower().replace("’", "'").replace("‘", "'")


class _PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = 0
        self.text = []  # visible text outside "we don't do" sections; block tags become line breaks
        self.anchors = []
        self.href = None
        self.anchor_text = []
        self.heading = None  # (level, parts) while inside h1-h6
        self.negated_level = None

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        elif not self.hidden:
            if tag in _HEADINGS:
                if self.negated_level is not None and _HEADINGS[tag] <= self.negated_level:
                    self.negated_level = None
                self.heading = (_HEADINGS[tag], [])
            if tag in _BLOCK_TAGS:
                self.text.append("\n")
                if self.href is not None:
                    self.anchor_text.append(" ")
            if tag == "a":
                self.href = dict(attrs).get("href") or ""
                self.anchor_text = []

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1
            return
        if self.hidden:
            return
        if tag in _HEADINGS and self.heading is not None:
            level, parts = self.heading
            self.heading = None
            if self.negated_level is None and _NEGATED_HEADING.search(_plain("".join(parts))):
                self.negated_level = level
        if tag == "a" and self.href is not None:
            self.anchors.append((self.href, "".join(self.anchor_text)))
            self.href = None
        elif tag in _BLOCK_TAGS:
            self.text.append("\n")
            if self.href is not None:
                self.anchor_text.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            if self.negated_level is None:
                self.text.append(data)
            if self.heading is not None:
                self.heading[1].append(data)
            if self.href is not None:
                self.anchor_text.append(data)


def _parse(html):
    parser = _PageParser()
    parser.feed(html)
    parser.close()
    if parser.href is not None:
        parser.anchors.append((parser.href, "".join(parser.anchor_text)))
    return parser


def page_signals(html: str) -> list[str]:
    booking = whatsapp = False
    for href, text in _parse(html).anchors:
        href = href.strip().lower()
        try:
            host = (urlsplit(href).hostname or "").lower()
        except ValueError:
            host = ""
        booking |= (any(word in href or word in text.lower() for word in _BOOKING_WORDS)
                    or any(host == service or host.endswith("." + service) for service in _BOOKING_HOSTS))
        whatsapp |= "wa.me/" in href or "api.whatsapp.com/" in href or href.startswith("whatsapp:")
    # Any WhatsApp mention (widget config in a script, footer text) means we never claim "no WhatsApp".
    lowered = html.lower()
    whatsapp = whatsapp or "whatsapp" in lowered or "wa.me/" in lowered
    return ([NO_BOOKING] if not booking else []) + ([NO_WHATSAPP] if not whatsapp else [])


def fit_hits(html: str, words: tuple[str, ...]) -> list[str]:
    """Fit words in the visible text, skipping "what we don't do" sections and negated sentences."""
    sentences = [" ".join(s.split()) for s in re.split(r"[.!?;\n]", _plain("".join(_parse(html).text)))]
    found = []
    for word in words:
        word_l = _plain(word)
        for sentence in sentences:
            start = sentence.find(word_l)
            while start != -1:
                if not _NEGATED_SENTENCE.search(sentence[:start]):
                    found.append(word)
                    break
                start = sentence.find(word_l, start + 1)
            if word in found:
                break
    return list(dict.fromkeys(found))
