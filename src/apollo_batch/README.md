# Apollo 30-Minute Lead Batch & Live Sheet Pipeline

Automates pulling 30 unseen Apollo leads every 30 minutes into local Excel (`apollo_leads_sheet.xlsx`) and CSV (`apollo_leads_sheet.csv`) sheets, updating real-time telemetry (`live_status.json` and auto-refreshing `live_status.html`), and providing an importable 6-node n8n workflow (`apollo-30min-sheet-workflow.json`).

## Files

* `apollo_batch_runner.py`: Locked incremental collector supporting `--mode dry-run` (batches unseen leads from `data/leads.csv` and `data/overnight_500_leads.csv` without altering source files) and `--mode live-cdp` (attaches to a verified `apollo.io` page tab on Chrome or Brave port `9222` on loopback only, performs DoH MX lookup, never invents missing emails, and fails closed as `BLOCKED_NO_CDP_TAB` or `BLOCKED_EMPTY_DOM`). If Excel holds `apollo_leads_sheet.xlsx` open exclusively during a run, it updates CSV, telemetry, and `apollo_leads_sheet.pending.xlsx` without split-brain state, then syncs the main workbook automatically once Excel closes.
* `apollo-30min-sheet-workflow.json`: 6-node n8n workflow (`Schedule Every 30 Min`, `Run Apollo Batch Pull` with `--n8n-zero-exit`, `Parse Runner Receipt`, `Batch Pull Succeeded?`, `Log Sheet Sync & Live Status`, `Log Blocked / Alert Status`).
* `test_apollo_batch_runner.py`: Offline `unittest` verification suite (12 tests) covering 6-run cumulative deduplication (`180` leads), extended Unicode formula-injection sanitization, strict CDP tab validation and WebSocket framing, fail-closed `live-cdp`, mocked CDP/DoH extraction, Excel lock recovery, XSS-safe HTML escaping, lockfile contention, `--n8n-zero-exit`, and Node.js JS Code-node validation.

## Quick Verification (Before Running Live)

```powershell
python -I automations/apollo-n8n/test_apollo_batch_runner.py -v
python -I automations/n8n/deploy_n8n.py --workflow automations/apollo-n8n/apollo-30min-sheet-workflow.json
```

## Manual Run / Live Telemetry Viewer

Run one 30-lead dry run immediately:

```powershell
python -I automations/apollo-n8n/apollo_batch_runner.py --mode dry-run --batch-size 30
```

Open `automations/apollo-n8n/live_status.html` in any browser to watch live updates automatically refresh every 30 seconds, and open `automations/apollo-n8n/apollo_leads_sheet.xlsx` (after a run finishes) to inspect the `Live Leads` and `Run History & KPIs` tabs.

## Switching to Live Browser CDP or Self-Hosted n8n

1. To switch from `--mode dry-run` to live Apollo tab harvesting, start Brave/Chrome with `--remote-debugging-port=9222`, open your authenticated `app.apollo.io` search table tab, and pass `--mode live-cdp`.
2. In self-hosted n8n v2+, `Execute Command` is excluded by default unless you launch n8n with `NODES_EXCLUDE=[]` (or replace the `Run Apollo Batch Pull` node with a Google Sheets node once OAuth credentials are configured in n8n).
