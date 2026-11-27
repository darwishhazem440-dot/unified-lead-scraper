# Client-leads blueprint (spec, 2026-11-02)

Status: **spec only; collectors not built yet.** It reuses the proven internship machinery (`Desktop/Internship/build/night_run.py`: lock, per-source isolation, dedupe with URL identity and a 30-day repost window, rule ranking, paced link checks with blocked-origin latch, run folder + receipt, Obsidian note) rather than copying a second runner. Build it as `Desktop/Leads/build/leads_run.py` that imports a shared runner core once that core is extracted (first task of the build session), with Opus-written tests first.

## Goal

Find small Malaysian businesses that probably need automation (clinics, construction, local services first), score them, and stage short personal draft messages that the user approves one by one. Nothing is sent automatically. Client data stays in this project, never in the Internship project or the vault.

## Nodes

| Node | Type | What | Owner (method) |
|---|---|---|---|
| Schedule | S | Hermes no-agent job, separate from the internship job, e.g. 03:00 | forge-business (`delta.business.blueprint` under `business.schedule`) |
| Hiring-pain signal | S | Hiredly (my.hiredly.com) postings for manual roles: data entry, admin, billing, receptionist, customer service. A business paying someone to type all day is a candidate. Reuses `jobs.parse_hiredly`. | forge-extract (`extract.http`) |
| Directories | S | Existing MDEC / InvestPenang collectors; new public registries only after their terms are checked | forge-extract (`delta.extract.public-registry` under `extract.provenance`) |
| Ad signal | S | Meta Ad Library: advertisers running the same ad 60+ days (budget and a funnel exist; never treated as proof of profit) | forge-extract (`delta.extract.ad-library`), CONDITIONAL: needs a free Meta developer token |
| Reddit intent | S | Official Reddit API (PRAW, read-only): posts asking for booking systems, automation, missed-call help | forge-research (`delta.research.reddit`), CONDITIONAL: user creates the Reddit script app |
| Enrich | S | Company's own website only: booking/chat present or not, site age signals, named decision-makers (`extract.people`), emails only if printed | forge-extract |
| Dedupe | S | Same rules as the internship runner (URL identity, company+title within a run, 30-day repost window) | shared runner core |
| Score | S | fit (industry pack: dental, construction, services) x pain signal x reachability; rule-based with written reasons | forge-business |
| Verify | S | Paced link checks, blocked-origin latch, challenge/login detection (same as internship) | shared runner core |
| Save + report | S | `runs/<ts>/` report, results, errors, receipt; Obsidian note under `AI Workbench/Lead Runs/` (never Daily Summary) | shared runner core |
| Draft outreach | B | A big model drafts one short, specific message per top lead | forge-business (`business.outbox`) |
| Approve + send | H | The user approves each message and sends it from their own mailbox; low volume | user |

## Lead record

`{company, source, source_url, collected_at, signals:[...], industry, score, reasons:[...], website, decision_maker (if printed), email (only if printed on the company's own page), link_status, rating, review_count, place_id}`

rating and review_count come from Google and are business ratings, not personal data; place_id is the Maps identifier used to avoid offering the same business twice.

## Refused (rules)

Guessed or pattern-built emails; SMTP-handshake checks; automated Google Maps scraping by the pipeline itself (Maps data comes from the official Places API within its free tier, or from a CSV the user exported by running a scraper themselves, see Maps sources); emails taken from a scraper's own email column; paid lead databases (Apollo, ZoomInfo, GateLeads, Treg) by default; stealth browsers, proxies or bot-check workarounds; LinkedIn automation; cold-email inbox farms; ringless voicemail; any message sent without the user's per-message approval.

## Maps sources

Added by amendment A1 (approved 2026-11-16, record in `leads-blueprint-amendment-maps.md`).

**Places API (New), Text Search.** The finder may call `places:searchText` with a field mask limited to id, displayName, formattedAddress, businessStatus, googleMapsUri, rating, userRatingCount, websiteUri, nationalPhoneNumber and nextPageToken. Those fields bill at the Text Search Enterprise SKU, which has 1,000 free requests a month. The finder counts every request on disk before sending it and stops at 900 a month and 30 a day by default; it refuses a cap above 1,000 and refuses to run if the counter file cannot be read. The API key is read only from the `GOOGLE_PLACES_API_KEY` environment variable or from the Windows Credential Manager generic credential `leads/google-places-api-key`, which you fill yourself; it is never printed, logged or saved. Set a billing budget alert in the Google Cloud console as a second guard.

**User-run scraper CSV.** You may run gosom/google-maps-scraper (MIT) yourself, at low concurrency, without proxies, with telemetry off (`DISABLE_TELEMETRY=1`), and import its CSV with `--gosom-csv NICHE=PATH`. The finder never launches a scraper. The CSV's emails column is ignored; emails come only from the business's own website as for every other source. Running a scraper against Google is your decision and carries the Terms of Service risk described in the research note.

**Caching.** Google's terms limit how long Places content may be stored. The place ID may be kept indefinitely (it is the de-duplication key). Rating, review count, phone and address taken from Places are treated as a snapshot for the daily list: a lead older than 30 days is refreshed from Places before it is used again, or those fields are cleared. This refresh is not built yet; the current finder only writes a fresh daily list and keeps place IDs in its offered ledger, so it must be added before leads are kept longer than 30 days. (The exact Maps Platform Terms wording could not be read on 2026-11-16 and should be checked before scaling up.)

## Acceptance (for the build session)

Fixture tests per collector; a source failure does not stop the run; no record without `source_url`; no email field unless the address appears verbatim on the cited page; a re-run on the same day reports 0 new leads; drafted messages contain no unfilled placeholders and are never sent by code. Places requests stop at the persisted monthly and daily caps before a request is sent; unit tests make no network calls; a business is offered at most once (keyed by place_id) and each niche is listed at most once per Malaysian calendar day.
