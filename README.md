# Unified Lead Scraper

A modular, test-verified multi-lane web and B2B lead scraping suite combining Google Maps CDP extraction, Apollo CDP scraping, public ATS & GitHub hiring lanes, website health/email/DNS-MX verification, and AI agent extraction playbooks.

## What Is Inside

| Module | Path | Capabilities |
| :--- | :--- | :--- |
| **Multi-Lane Lead Pipeline** | `src/lead_pipeline/` | Orchestrated local & B2B lead collector (`leads_run.py`, `local_finder.py`, `pipeline.py`) with Google Maps CDP (`maps_cdp.py`), Apollo CDP (`apollo_cdp_leads.py`), Hiredly (`hiredly_leads.py`), GitHub hiring signals (`github_lane.py`), public search lanes (`search_lane.py`), Obscura fetcher (`obscura_fetch.py`), website health & signal auditing (`site_health.py`, `site_signals.py`, `site_email.py`), DNS-over-HTTPS MX verification (`mail_dns.py`), `robots.txt` compliance (`robots.py`), deduplication (`csv_dedupe.py`), Excel workbook export (`leads_workbook.py`), and niche scoring (`scoring.py`, `local_scoring.py`). |
| **CDP & Overnight Harvesters** | `src/harvesters/` | Loopback/HTTPS-validated Apollo CDP harvesters (`harvester.py`, `overnight_harvester_500.py`, `harvester_common.py`) with fail-closed error handling, formula-injection sanitization, and explicit `UNVERIFIED` / `PATTERN_GUESS` flagging so guessed emails never masquerade as verified mailboxes. |
| **Client-Finder & Site Auditor** | `src/client_finder/` | Browser-side Google Maps extractor (`maps-extract.js`), concurrent website health & contact scanner (`check_sites.py`), and municipal/public license feed collector (`new_licenses.py`). |
| **Apollo n8n Batch Runner** | `src/apollo_batch/` | Scheduled batch runner (`apollo_batch_runner.py`) with an importable n8n workflow (`apollo-30min-sheet-workflow.json`) and usage notes (`README.md`). |
| **Agent Skills & Playbooks** | `skills/` & `docs/` | All 28 canonical extraction capabilities (`skills/extract-playbook.md`), `forge-extract`, `obscura`, and `competitive-ads-extractor` skill specs, plus architecture & sourcing guardrails (`docs/leads-blueprint.md`, `docs/source-lanes.md`, `docs/source-rules.md`). |

## Quick Start

```bash
git clone https://github.com/darwishhazem440-dot/unified-lead-scraper.git
cd unified-lead-scraper
python -m pip install -r requirements.txt
```

### Run the Multi-Lane Lead Pipeline

```bash
# Offline / dry-run check
python src/lead_pipeline/local_finder.py --help

# Run with Google Maps CDP or public search lanes
python src/lead_pipeline/leads_run.py --help
```

### Run the Site & License Collectors

```bash
python src/client_finder/check_sites.py --help
python src/client_finder/new_licenses.py --help
```

### Run the Harvesters & Apollo Batch Runner

```bash
python src/harvesters/harvester.py --help
python src/apollo_batch/apollo_batch_runner.py --help
```

### Optional: Obscura Headless Browser Engine

`tools/obscura/obscura.exe` (85 MB binary) is excluded from Git. To use Obscura CDP mode (`src/lead_pipeline/obscura_fetch.py` and `skills/obscura/SKILL.md`), download or build `obscura` from [h4ckf0r0day/obscura](https://github.com/h4ckf0r0day/obscura) and place it on your `PATH`.

## Verification

Run the offline test suites, linter, and security scanner:

```bash
python -m pytest src/lead_pipeline/tests -q
python -m pytest src/harvesters/tests -q
python -m pytest src/apollo_batch/test_apollo_batch_runner.py -q
ruff check src/
bandit -c pyproject.toml -r src/ -lll -q
```

## Guardrails & Ethics

- **Public sources & `robots.txt` only:** Respects host `robots.txt` (`src/lead_pipeline/robots.py`), enforces request pacing, and never bypasses CAPTCHAs, login walls, or private groups.
- **Honest verification:** DNS MX checks confirm domain mail-server readiness rather than mailbox existence; unprinted pattern guesses are explicitly flagged as unverified.
- **No bundled secrets or datasets:** Zero credentials, `.env` files, or scraped lead spreadsheets are committed.
