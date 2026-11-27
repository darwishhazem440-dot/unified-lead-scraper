# Source rules for every lead lane (2026-11-17)

Status: working rules for the lead finder and for Scout, written before any live run. The legal summary comes from a Gemini research pass on 2026-11-17 (sources listed per section) and has not been checked by a lawyer. Clause numbers and quotes marked *verify* were reported by Gemini and still need one look at the official page. The finder enforces the rules listed in section 6; the rest are operator rules.

## 1. Google Places API (New)

What Google allows, as reported: the place ID may be stored indefinitely and is our de-duplication key. Latitude and longitude may be cached for up to 30 consecutive days. Other Places content (name, address, phone, website, rating, review count, review text) may not be cached or exported beyond what the terms permit, and a standalone lead database built from it is not allowed (Maps Platform Terms 3.2.3 and the Places caching clause of the Service Specific Terms, *verify* both at https://cloud.google.com/maps-platform/terms and https://cloud.google.com/maps-platform/terms/maps-service-terms). Places content may be shown without a Google map, with "Google Maps" attribution (https://developers.google.com/maps/documentation/places/web-service/policies).

How we work inside that: Places is used only to find businesses and to read a snapshot for the day's list. The contact details we keep come from the business's own website (its printed email and the page it was on). The daily list folder is deleted after 30 days, so Places fields never live longer than that. The offered ledger keeps only identifiers (place ID, domain, email key) and timestamps, never Places fields. Review text is never requested or stored. Requests stay inside the free tier (900 a month, 30 a day, counted on disk before each request).

**Default from 2026-11-18: Maps search through the scrape browser.** Places billing needs a prepayment the owner cannot make, so the default source is `build/maps_cdp.py` reading Google Maps search results in the dedicated scrape profile, under the limits and the accepted Terms of Service risk in `leads-blueprint-amendment-maps-browser.md` (12 searches a run, 20 results each, 20 to 40 seconds apart, stop at any consent or bot-check page, no clicks, no emails from Maps, window closed before any website is read). Its CSV goes through `--gosom-csv`, so sections 2 to 6 apply unchanged.

## 2. Business websites and robots.txt

robots.txt is not a statute in Malaysia, but ignoring it alongside terms that forbid automated access can support a contract or Computer Crimes Act claim, so we treat it as binding. Good practice per RFC 9309 (https://www.rfc-editor.org/rfc/rfc9309.html): an honest user agent, robots.txt read before any page, Disallow honoured, a slow pace, and no logins, paywalls or bot checks.

We read at most the homepage and three same-site contact, about, team or booking pages per business, through the public-URL guard (no private or internal addresses, also after redirects). A robots.txt that cannot be read because of a server error or a network failure counts as "do not crawl".

## 3. Job boards (internship lane)

JobStreet (SEEK), Hiredly, LinkedIn and Indeed all forbid scraping, bots and automated collection in their terms (https://my.jobstreet.com/terms, https://my.hiredly.com/terms-and-conditions, LinkedIn User Agreement 8.2 at https://www.linkedin.com/legal/user-agreement, https://www.indeed.com/legal). Maukerja's terms could not be read (*verify*). The allowed route is the owner's own job-alert emails from these boards, read by sender and subject filter only, plus company career pages that allow crawling. The existing `hiredly_leads.py` reads a page the owner saved; it must not be scheduled as an automated crawler of Hiredly.

## 4. Malaysian PDPA (Act 709, amended by Act A1727)

The Act covers personal data of living individuals in commercial transactions (s.4). A company's generic address (info@, hello@, enquiry@) and its office phone are not personal data; a named person's work email or mobile is (https://www.pdp.gov.my/en/faq/). The seven principles apply to anything personal: consent (s.6), notice and choice (s.7), disclosure (s.8), security (s.9), retention (s.10), integrity (s.11) and access (s.12). Act A1727 (in force in stages from 1 January to 1 June 2025, P.U.(B) 519/2024, *verify*) added processor duties, breach notification, data portability, DPO appointment and fines up to RM1,000,000. Section 43 lets a person stop direct marketing by written notice.

Our rules: business contact details only (generic role inboxes first; a named person's address only when the business itself printed it as its contact); no staff, owner or reviewer details; review text never stored; every row carries its source, source URL and collection date; lead data kept 90 days unless the business becomes a client; a suppression request is honoured the same day and forever after; every draft says where the address was found and carries a one-step opt-out.

## 5. Commercial email

Malaysia has no anti-spam statute in force (an MCMC consultation on unsolicited commercial messages from August 2025 is a proposal, *verify*). Section 233 of the Communications and Multimedia Act covers offensive or harassing messages, including repeated ones meant to annoy, so a business that opted out is never contacted again. A cold email names the sender honestly, has a truthful subject, says where the address was found, makes one specific true point and gives a free opt-out. Nothing is sent without the owner's daily /ok batch approval.

## 6. Enforced in code

| Rule | Where |
|---|---|
| Places requests counted before sending; 900 a month, 30 a day; a cap above 1,000 refused | `places_source.RequestBudget` |
| Only identifiers and timestamps in the offered ledger | `local_finder.find_daily` |
| Daily lists (which hold Places fields) deleted after 30 days | `retention.sweep_lists`, called on every run |
| `mail:` keys pruned after 90 days; place IDs kept | `retention.prune_ledger` |
| robots.txt obeyed per host; server error means no crawl; at most one request a second per host | `robots.RobotsGuard`, `robots.guarded_fetch` (live runs) |
| Public-URL guard on every fetch and redirect | `leads_run.check_public_url` via `site_health.make_live_fetch` |
| Email only when printed on the business's own page, with that page cited; no-reply, jobs, HR, privacy and similar mailboxes skipped; no guessing | `site_email.find_published_email` |
| A contact shared by 3 or more businesses (agency, directory) dropped | `local_finder.find_daily` |
| A row is listed only with source, source URL, collection date and email source | `local_finder.find_daily` |
| Real data never listed without a readable suppression list | `local_finder.main` |
| Drafts carry a source line and an opt-out; nothing is sent | `local_drafts.draft_for`, `drafts.json` with `sent: 0` |
| Maps browser lane: at most 12 searches a run, paced, stops at consent or bot-check pages, no emails from Maps, DevTools only on 127.0.0.1 | `maps_cdp.run_queries`, `maps_cdp.MapsBrowser` |
| Every listed lead names the build it needs and the evidence for it | `build_needed.recommend` via `local_finder.find_daily` |

Not yet enforced: a "Google Maps" attribution line on lists that show Places fields; the 30-day Places refresh for leads kept longer (not needed while lists are deleted at 30 days); client data past 90 days (client records live outside this repo).
