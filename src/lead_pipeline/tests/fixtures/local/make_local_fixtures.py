"""Regenerate the local-finder fixtures (places.json, pages.json, gosom-sample.csv).

The Places responses are synthetic: they follow the documented Places API (New) Text Search
response shape (places[].id, displayName.text, rating, userRatingCount, websiteUri,
nationalPhoneNumber, businessStatus, googleMapsUri, nextPageToken) but no live key was used.
Every business, domain and address is invented (.example domains). Run with
`python -I -B make_local_fixtures.py` from this folder; the JSON files are committed.
"""

import csv
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
AREA = "Cheras"

GOOD = (
    "<!doctype html><html><head><meta name='viewport' content='width=device-width'></head>"
    "<body><h1>{name}</h1><a href='https://wa.me/60391000000'>WhatsApp</a>"
    "<a href='/contact'>Contact</a><a href='/book'>Book an appointment</a>{email_html}<footer>&copy; 2026 {name}</footer></body></html>"
)
OLD = (
    "<html><head><title>{name}</title></head><body><h1>{name}</h1>"
    "<a href='/hubungi-kami'>Hubungi Kami</a> <a href='https://webstudio.example/'>Web by Studio</a>"
    "{email_html}<footer>&copy; 2017 {name}. Site by info@webstudio.example</footer></body></html>"
)
PARKED = "<html><body>This domain is for sale. Buy this domain today.</body></html>"

# (slug, name, rating, reviews, site, email)
# site: good | old_http | old_https | parked | none | facebook | closed
# email: home | contact | gmail | none
NICHES = {
    "dental": ("dental clinic", [
        ("senyum", "Klinik Pergigian Senyum", 3.6, 41, "old_http", "contact"),
        ("gigiku", "Gigiku Dental Cheras", 3.9, 22, "old_https", "home"),
        ("mutiara", "Mutiara Dental Surgery", 4.1, 35, "old_https", "contact"),
        ("permata", "Permata Dental Care", 4.0, 12, "old_http", "gmail"),
        ("cahaya", "Cahaya Dental", 4.2, 58, "old_https", "home"),
        ("tulip", "Tulip Dental Studio", 3.4, 9, "old_http", "contact"),
        ("orkid", "Orkid Dental Clinic", 4.4, 18, "good", "contact"),
        ("melur", "Klinik Gigi Melur", 4.6, 7, "good", "home"),
        ("seri", "Seri Dental Centre", 3.8, 140, "good", "contact"),
        ("bunga", "Bunga Raya Dental", 4.5, 25, "parked", "none"),
        ("anggerik", "Anggerik Dental", 4.9, 512, "good", "home"),
        ("delima", "Delima Dental Surgery", 2.9, 31, "old_https", "contact"),
        # page 2
        ("kenanga", "Kenanga Dental", 4.0, 44, "old_https", "home"),
        ("cempaka", "Cempaka Dental Clinic", 3.7, 15, "old_http", "contact"),
        ("dahlia", "Dahlia Dental Care", 4.8, 380, "good", "contact"),
        ("raya", "Klinik Gigi Raya", None, 0, "none", "none"),
        ("teratai", "Teratai Dental", 4.1, 20, "facebook", "none"),
        ("lama", "Lama Dental (closed)", 3.0, 10, "closed", "home"),
        ("kemboja", "Kemboja Dental Surgery", 4.2, 39, "old_https", "gmail"),
    ]),
    "aesthetic": ("aesthetic clinic", [
        ("glow", "Glow Aesthetic Cheras", 3.8, 27, "old_https", "contact"),
        ("lumi", "Lumi Skin Clinic", 4.9, 870, "good", "home"),
        ("baiduri", "Baiduri Aesthetics", 4.1, 14, "good", "home"),
        ("rona", "Rona Beauty Clinic", 4.0, 33, "facebook", "none"),
        ("indah", "Indah Aesthetic Centre", 3.5, 19, "old_http", "gmail"),
    ]),
    "aircon": ("aircon service", [
        ("sejuk", "Sejuk Aircon Services", 3.9, 11, "old_http", "contact"),
        ("dingin", "Dingin Aircon Cheras", 4.7, 15, "none", "none"),
        ("bayu", "Bayu Aircon Repair", 4.8, 260, "good", "home"),
        ("angin", "Angin Cool Aircon", 4.1, 8, "old_https", "home"),
    ]),
    "gym": ("gym", [
        ("kuat", "Kuat Fitness Cheras", 3.7, 64, "old_https", "contact"),
        ("tenaga", "Tenaga Gym", 4.6, 1210, "good", "home"),
        ("cergas", "Cergas 24 Gym", 4.0, 45, "good", "contact"),
    ]),
}


def domain(slug):
    return f"{slug}.example"


def email_html(email_kind, slug, where):
    if email_kind == "home" and where == "home":
        return f"<p>Email: <a href='mailto:hello@{domain(slug)}'>hello@{domain(slug)}</a></p>"
    if email_kind == "contact" and where == "contact":
        return f"<p>Emel: appointments@{domain(slug)}</p>"
    if email_kind == "gmail" and where == "home":
        return f"<p>Email us: {slug}.clinic@gmail.com</p>"
    return ""


def build():
    pages = {}
    responses = []
    serial = 0
    for niche, (query, rows) in NICHES.items():
        places = []
        for slug, name, rating, reviews, site, email_kind in rows:
            serial += 1
            place = {
                "id": f"ChIJfixture{serial:04d}",
                "displayName": {"text": name, "languageCode": "en"},
                "formattedAddress": f"{serial} Jalan Fixture, Taman Connaught, 56000 Cheras, Kuala Lumpur",
                "businessStatus": "CLOSED_PERMANENTLY" if site == "closed" else "OPERATIONAL",
                "googleMapsUri": f"https://maps.google.com/?cid={1000000 + serial}",
                "nationalPhoneNumber": f"03-9100 {serial:04d}",
            }
            if rating is not None:
                place["rating"] = rating
            if reviews:
                place["userRatingCount"] = reviews
            host = domain(slug)
            if site == "facebook":
                place["websiteUri"] = f"https://www.facebook.com/{slug}clinic"
            elif site != "none":
                place["websiteUri"] = f"https://{host}/" if site != "old_http" else f"http://{host}/"
            places.append(place)

            if site in ("good", "closed"):
                html = GOOD.format(name=name, email_html=email_html(email_kind, slug, "home"))
                pages[f"https://{host}/"] = html
                pages[f"http://{host}/"] = {"status": 200, "final_url": f"https://{host}/", "body": html}
                pages[f"https://{host}/contact"] = GOOD.format(
                    name=name, email_html=email_html(email_kind, slug, "contact"))
            elif site in ("old_http", "old_https"):
                html = OLD.format(name=name, email_html=email_html(email_kind, slug, "home"))
                contact = OLD.format(name=name, email_html=email_html(email_kind, slug, "contact"))
                scheme = "https" if site == "old_https" else "http"
                pages[f"http://{host}/"] = {"status": 200, "final_url": f"http://{host}/", "body": html}
                pages[f"{scheme}://{host}/hubungi-kami"] = contact
                if site == "old_https":
                    pages[f"https://{host}/"] = html
            elif site == "parked":
                pages[f"https://{host}/"] = PARKED
                pages[f"http://{host}/"] = {"status": 200, "final_url": f"https://{host}/", "body": PARKED}

        text_query = f"{query} in {AREA}"
        if niche == "dental":
            first, second = places[:12], places[12:]
            responses.append({"request": {"textQuery": text_query, "pageToken": None},
                              "response": {"places": first, "nextPageToken": "dental-page-2"}})
            responses.append({"request": {"textQuery": text_query, "pageToken": "dental-page-2"},
                              "response": {"places": second}})
        else:
            responses.append({"request": {"textQuery": text_query, "pageToken": None},
                              "response": {"places": places}})
            if niche == "aircon":
                # second aircon query returns one duplicate and one new place
                responses.append({"request": {"textQuery": f"aircon repair in {AREA}", "pageToken": None},
                                  "response": {"places": [places[0], {
                                      "id": "ChIJfixture9001",
                                      "displayName": {"text": "Salju Aircon Works"},
                                      "rating": 3.8, "userRatingCount": 6,
                                      "websiteUri": "http://salju.example/",
                                      "nationalPhoneNumber": "012-345 9001",
                                      "businessStatus": "OPERATIONAL",
                                      "googleMapsUri": "https://maps.google.com/?cid=9009001"}]}})
                html = OLD.format(name="Salju Aircon Works", email_html="")
                pages["http://salju.example/"] = {"status": 200, "final_url": "http://salju.example/", "body": html}
                pages["http://salju.example/hubungi-kami"] = OLD.format(
                    name="Salju Aircon Works", email_html="<p>sales@salju.example</p>")

    (HERE / "places.json").write_text(json.dumps(responses, indent=1), encoding="utf-8")
    (HERE / "pages.json").write_text(json.dumps(pages, indent=1), encoding="utf-8")

    with open(HERE / "gosom-sample.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["input_id", "link", "title", "category", "address", "website", "phone",
                         "review_count", "review_rating", "place_id", "status", "emails"])
        writer.writerow(["1", "https://www.google.com/maps/place/Gosom+Gym/data=x", "Gosom Gym Cheras", "Gym",
                         "1 Jalan Gosom, Cheras", "https://cergas.example/", "03-9100 7777", "18", "3.9",
                         "ChIJgosom0001", "", "guess@cergas.example"])
        writer.writerow(["2", "https://www.google.com/maps/place/Closed+Gym/data=y", "Closed Gym", "Gym",
                         "2 Jalan Gosom", "", "03-9100 8888", "4", "2.5", "ChIJgosom0002",
                         "Permanently closed", ""])
        writer.writerow(["3", "not a url", "Broken Row", "Gym", "", "", "", "x", "y", "", "", ""])


if __name__ == "__main__":
    build()
