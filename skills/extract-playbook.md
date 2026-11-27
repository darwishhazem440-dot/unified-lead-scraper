# Extract Playbook (28 Canonical Extraction Capabilities)

Produce source-preserving structured observations from permitted websites, public directories, captures, and documents.

## Core Principles

1. **Free-first waterfall (`delta.extract.waterfall-cache`):** Check the company's own homepage and up to 3 public pages (contact/about/team/booking) first, then free official directories/APIs, then DNS-over-HTTPS MX lookup. Cache verified results with source URL and collection timestamp.
2. **Never fabricate or guess contacts:** Missing fields remain `null` with an explicit reason (`extract.contract`). DNS MX verification proves domain mail-server readiness, not individual mailbox existence.
3. **Public access & `robots.txt` only:** Respect host `robots.txt` (`src/lead_pipeline/robots.py`), enforce rate limits, and never solve CAPTCHAs, bypass login walls, or scrape private groups.

## 28 Canonical Methods

### Web & Browser Crawling
- `extract.http`: Static HTTP fetching before launching a headless browser.
- `extract.javascript`: Bounded JS-rendered escalation when static HTML omits dynamic lists.
- `extract.dom`: Deterministic DOM/CSS selector extraction without shifting missing columns.
- `extract.frontier`: Bounded URL frontier and deduplicated pagination loops.
- `extract.backoff`: Exponential backoff and resumable checkpoints.
- `extract.adaptive`: Candidate selector repair validated against known-good samples.
- `extract.snapshot`: Compact page-state snapshots before action loops.
- `extract.replay`: Deterministic recorded replay with drift assertions.
- `extract.har`: Redacted network-capture inspection (strip tokens/cookies).
- `extract.client`: Typed API clients derived from observed public endpoints.
- `extract.engine`: Qualification gate for headless browser runtimes (e.g., Obscura CDP).

### Leads, Jobs & Business Intelligence
- `extract.ats-feed`: Public unauthenticated ATS job feeds (`boards.greenhouse.io`, `jobs.lever.co`, Ashby, Workable) verified from employer sites.
- `extract.people`: Named decision-makers extracted from a company's own About/Team pages (never guesses emails from names).
- `extract.maps`: Public business-listing enrichment (keeps incomplete listings honest).
- `extract.social-intent`: Public hiring/vendor-need posts with explicitly printed contact routes and `source_url`.
- `extract.provenance`: Field-level source evidence, public registry filings (`delta.extract.public-registry`), ad lifespan tracking (`delta.extract.ad-library`), and cached waterfall enrichment (`delta.extract.waterfall-cache`).
- `extract.domain`: Scoped domain/DNS/WHOIS/MX organization evidence.
- `extract.email`: Contact verification preserving catch-all, timeout, and blocked-SMTP uncertainty.

### Documents, Tables & Vision
- `extract.content`: Boilerplate removal preserving tables and outbound links.
- `extract.tables`: Layout-aware table reconstruction from PDFs and spreadsheets.
- `extract.text`: Local text/metadata extraction with explicit failure records on malformed binaries.
- `extract.ocr`: Deterministic OCR dependency and quality gates.
- `extract.media`: Rights-scoped asset capture skipping existing IDs.
- `extract.vision`: Qualified GUI/vision fallback without blind coordinates.
- `extract.local-vision-cache`: Local OS OCR/vision feature caching keyed by file hash.

### Hygiene & Contracts
- `extract.contract`: Strict union schema retaining missing-field reasons and conflicts.
- `extract.dedupe`: Entity resolution keeping distinct branches separate (`domain` vs physical branch).
- `extract.source-license`: License, star-count, and commercial-source gate before adopting third-party code.
