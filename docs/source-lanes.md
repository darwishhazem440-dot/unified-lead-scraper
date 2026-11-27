# Official API source lanes

Run commands from the repository root. These commands collect CSVs only; they never send messages.
Query files contain one query per nonempty line (`#` comments are ignored). HTTP 403/429 stops the
lane for the day and saves rows collected before the block. Do not retry a blocked lane that day.
No lane fetches LinkedIn pages: LinkedIn discovery uses search results and a second API search for
the business's own website. Live API calls disable redirects and environment proxies.

## Brave Search

`python build/search_lane.py --provider brave --mode web --queries data/queries.txt --csv data/source-lanes/brave.csv --max-queries 20`

Output: `data/source-lanes/brave.csv`. The owner must create a Brave Search API key; store it in
`BRAVE_SEARCH_API_KEY` or Windows Credential Manager's generic credential `leads/brave-search-api-key`.
Respect the account's free allowance and rate limit: the legacy Free plan allows 2,000 requests per
month and one request per second. Plan availability and allowances must be checked by the owner before
live use; they were not verified online for this implementation. Searches pause 1.1 seconds between
calls and the cap defaults to 20 per run; repeated runs still consume the monthly allowance.
Exit codes: 0 written, 2 usage/input error, 7 blocked, 8 every search failed or output failed,
10 missing/unusable key.

## Google Programmable Search

`python build/search_lane.py --provider google --mode web --queries data/queries.txt --csv data/source-lanes/google.csv --max-queries 20`

Output: `data/source-lanes/google.csv`. The owner must create the Programmable Search JSON API key and
search engine. Store them in `GOOGLE_CSE_API_KEY` and `GOOGLE_CSE_CX`, or generic credentials
`leads/google-cse-api-key` and `leads/google-cse-cx`. Respect the free allowance of 100 queries per day
across all runs and applications using that project; the run cap alone does not track daily usage.
The owner must confirm current availability, project quota and billing settings before live use
(no online verification was performed here). The key is sent only to Google's API and is omitted from
diagnostics. Exit codes: 0 written, 2 usage/input error, 7 blocked, 8 every search failed or output
failed, 10 missing/unusable key or engine ID.

## LinkedIn company discovery through search

`python build/search_lane.py --provider brave --mode linkedin --queries data/queries.txt --csv data/source-lanes/linkedin.csv --max-queries 20`

Output: `data/source-lanes/linkedin.csv`. Use either `--provider brave` or `--provider google`, with the
owner-created keys stored as described above. There is no LinkedIn login or key. Each company-result
search and each own-website lookup counts toward the same 20-search run cap and the provider's free
allowance; allow for both when planning the day's queries. Exit codes are the search provider's:
0 written, 2 usage/input error, 7 blocked, 8 every search failed or output failed, 10 missing credentials.

## GitHub organisations

`python build/github_lane.py --location "Kuala Lumpur" --location Cheras --csv data/source-lanes/github.csv --max-orgs 30`

Output: `data/source-lanes/github.csv`. `--max-orgs` caps organisation lookups across locations, including
organisations without an own website. A token is optional: store it in `GITHUB_TOKEN` or generic
credential `leads/github-token`; it is sent as a Bearer header and never printed. Unauthenticated
GitHub search allows 10 requests a minute, with a separate core REST allowance (normally 60 requests
an hour unauthenticated). Location searches are spaced at least 6.1 seconds apart; organisation lookups
also consume core requests. Stop on a rate limit. Exit codes: 0 written, 2 usage error, 7 rate limit or
access check, 8 requests/output failed. Confirm current quotas on the account before live use.

## Import into the daily finder

`python build/local_finder.py --lane-csv dental=data/source-lanes/brave.csv --suppression data/local-finder/suppression.txt`

Repeat `--lane-csv NICHE=PATH` to combine lanes. A readable suppression list is required; an empty file
is valid when there are no exclusions. Rows retain their trusted source, HTTP or HTTPS source URL and ISO
collection time; imports never supply Google ratings or review counts. Daily lists and drafts go to
`data/local-finder/<date>/`, and the default workbook is `data/leads.xlsx` with
`leads-qualified.csv` and `leads-unqualified.csv` next to it. Explicit `--out DIR` or fixture runs default
to `DIR/leads.xlsx`; `--workbook PATH` overrides this. Finder exit 9 means the list, drafts and ledger
were saved but the workbook could not be saved.
