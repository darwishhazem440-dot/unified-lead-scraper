"""
Overnight 500-Lead Scraper for AI Engineering Internships and AI Automation Clients.
Harvests candidate leads directly from an authenticated Apollo session via Chrome DevTools Protocol (port 9222),
resolves DNS MX records via Google DNS-over-HTTPS, synthesizes candidate pattern emails (unverified),
and builds an Excel workbook with explicit fail-closed telemetry.
"""

import csv
import os
import sys
import time
import urllib.parse

import openpyxl

try:
    from src.harvesters.harvester_common import (
        STATUS_GENERIC_FALLBACK,
        build_pipeline_telemetry,
        get_workbook_styles,
        normalize_lead_verification,
        read_csv_rows_fail_closed,
        sanitize_lead_row,
        save_workbook_safe,
        synthesize_corporate_email,
        write_styled_lead_sheet,
        write_telemetry,
    )
    from src.harvesters.harvester_common import (
        CDPClient as _SharedCDPClient,
    )
    from src.harvesters.harvester_common import (
        classify_mail_provider as _shared_classify_mail_provider,
    )
    from src.harvesters.harvester_common import (
        format_corporate_email as _shared_format_corporate_email,
    )
    from src.harvesters.harvester_common import (
        get_apollo_tab as _shared_get_apollo_tab,
    )
    from src.harvesters.harvester_common import (
        query_mx_doh as _shared_query_mx_doh,
    )
except ImportError:
    from harvester_common import (
        STATUS_GENERIC_FALLBACK,
        build_pipeline_telemetry,
        get_workbook_styles,
        normalize_lead_verification,
        read_csv_rows_fail_closed,
        sanitize_lead_row,
        save_workbook_safe,
        synthesize_corporate_email,
        write_styled_lead_sheet,
        write_telemetry,
    )
    from harvester_common import (  # type: ignore[no-redef]
        CDPClient as _SharedCDPClient,
    )
    from harvester_common import (
        classify_mail_provider as _shared_classify_mail_provider,
    )
    from harvester_common import (
        format_corporate_email as _shared_format_corporate_email,
    )
    from harvester_common import (
        get_apollo_tab as _shared_get_apollo_tab,
    )
    from harvester_common import (
        query_mx_doh as _shared_query_mx_doh,
    )

OUTPUT_CSV = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data", "overnight_500_leads.csv"))
OUTPUT_XLSX = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data", "overnight_500_leads.xlsx"))
DEFAULT_TELEMETRY_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data", "overnight_500_telemetry.json"))

CDPClient = _SharedCDPClient


def get_apollo_tab(error_sink=None):
    return _shared_get_apollo_tab(error_sink=error_sink)

def wait_for_apollo_table(client, max_wait=22.0):
    start = time.time()
    time.sleep(3.0)  # Initial pause for DOM to initiate transition
    while time.time() - start < max_wait:
        res = client.evaluate("""
        (() => {
            const body = document.body ? document.body.innerText : '';
            const updating = body.includes('Updating results') || body.includes('Loading...');
            const rows = document.querySelectorAll('[role="row"]').length;
            return {
                ready: (!updating && rows > 1),
                rows: rows,
                updating: updating
            };
        })()
        """)
        if res and res.get("ready"):
            return True
        time.sleep(1.8)
    return False

EXTRACT_DOM_SCRIPT = """
(() => {
    const rows = document.querySelectorAll('[role="row"]');
    const leads = [];
    for (let i = 1; i < rows.length; i++) {
        const row = rows[i];
        const links = Array.from(row.querySelectorAll('a'));
        let name = '';
        let company = '';
        let linkedinUrl = '';

        links.forEach(a => {
            const h = a.href || '';
            const t = a.innerText.trim();
            const aria = a.getAttribute('aria-label') || '';
            if (h.includes('/#/people/') && t && !name) {
                name = t;
            } else if (h.includes('/#/organizations/') && t && !company) {
                company = t;
            } else if (h.includes('linkedin.com/in/') || aria.includes('linkedin')) {
                linkedinUrl = h;
            }
        });

        const rawText = row.innerText.split('\\n').map(l => l.trim()).filter(Boolean);
        const title = rawText.length > 1 ? rawText[1] : '';
        let location = '';
        let employees = '';
        let industry = '';

        rawText.forEach(line => {
            if (line.includes('Malaysia')) location = line;
            else if (/^[0-9,]+$/.test(line) && parseInt(line.replace(/,/g, '')) > 0 && !employees) employees = line;
            else if (line.includes('Automotive') || line.includes('Services') || line.includes('Technology') || line.includes('Manufacturing') || line.includes('Engineering') || line.includes('Health') || line.includes('Software')) {
                if (!industry) industry = line;
            }
        });

        if (name && (company || linkedinUrl)) {
            leads.push({
                name: name,
                title: title,
                company: company,
                linkedin_url: linkedinUrl,
                location: location || 'Malaysia',
                employees: employees || '500+',
                industry: industry
            });
        }
    }
    return leads;
})()
"""

CLICK_NEXT_SCRIPT = """
(() => {
    const btn = document.querySelector('button[aria-label="Next"]');
    if (btn && !btn.disabled) {
        btn.click();
        return {clicked: true};
    }
    return {clicked: false, disabled: btn ? btn.disabled : true};
})()
"""

def query_mx_doh(domain, error_sink=None):
    return _shared_query_mx_doh(domain, error_sink=error_sink)


def classify_mail_provider(mx_records):
    return _shared_classify_mail_provider(mx_records)

# Target Profiles
TARGET_COMPANIES = [
    # Category A: Top Multinational Engineering, AI & Hardware Employers (Malaysia)
    {"category": "AI & Engineering Internships", "name": "Mercedes-Benz", "domain": "mercedes-benz.com", "titles": ["Engineer", "Software", "Manager"], "industry": "Automotive & Software"},
    {"category": "AI & Engineering Internships", "name": "Continental", "domain": "continental.com", "titles": ["Engineer", "Software", "Manager"], "industry": "Automotive Electronics & Autonomous Systems"},
    {"category": "AI & Engineering Internships", "name": "Bosch", "domain": "bosch.com", "titles": ["Engineer", "Software", "Manager"], "industry": "Industrial IoT & Automotive Tech"},
    {"category": "AI & Engineering Internships", "name": "Dyson", "domain": "dyson.com", "titles": ["Engineer", "Firmware", "Software"], "industry": "Consumer Hardware & Embedded Systems"},
    {"category": "AI & Engineering Internships", "name": "Keysight Technologies", "domain": "keysight.com", "titles": ["Engineer", "Software", "Manager"], "industry": "Electronic Measurement & RF Instruments"},
    {"category": "AI & Engineering Internships", "name": "Infineon Technologies", "domain": "infineon.com", "titles": ["Engineer", "Manager", "Silicon"], "industry": "Semiconductors & Power Electronics"},
    {"category": "AI & Engineering Internships", "name": "Western Digital", "domain": "westerndigital.com", "titles": ["Engineer", "Firmware", "Data"], "industry": "Data Storage Systems & Semiconductor"},
    {"category": "AI & Engineering Internships", "name": "Micron Technology", "domain": "micron.com", "titles": ["Engineer", "Manager", "Process"], "industry": "Semiconductors & Smart Manufacturing"},
    {"category": "AI & Engineering Internships", "name": "Intel", "domain": "intel.com", "titles": ["Engineer", "Validation", "Software"], "industry": "Silicon Architecture & Computing Platforms"},
    {"category": "AI & Engineering Internships", "name": "B. Braun Group", "domain": "bbraun.com", "titles": ["Engineer", "Biomedical", "Manager"], "industry": "Medical Devices & Hospital Healthcare Tech"},
    {"category": "AI & Engineering Internships", "name": "Siemens", "domain": "siemens.com", "titles": ["Engineer", "Automation", "Software"], "industry": "Industrial Automation & Digital Enterprise"},
    {"category": "AI & Engineering Internships", "name": "Motorola Solutions", "domain": "motorolasolutions.com", "titles": ["Engineer", "Software", "RF"], "industry": "Mission-Critical Communications & Embedded R&D"},
    {"category": "AI & Engineering Internships", "name": "Renesas Electronics", "domain": "renesas.com", "titles": ["Engineer", "Embedded", "Applications"], "industry": "Semiconductors & Microcontrollers"},
    {"category": "AI & Engineering Internships", "name": "Schneider Electric", "domain": "se.com", "titles": ["Engineer", "IoT", "Digital"], "industry": "Energy Management & Smart Automation"},
    {"category": "AI & Engineering Internships", "name": "National Instruments", "domain": "ni.com", "titles": ["Engineer", "Software", "Test"], "industry": "Automated Test & Hardware Platforms"},
    
    # Category B: High-Intent Prospects for AI Automations & Web Retainers
    {"category": "AI Automation Prospects", "name": "Lion Group", "domain": "lion.com.my", "titles": ["Managing Director", "Director", "General Manager"], "industry": "Industrial Conglomerate & Retail"},
    {"category": "AI Automation Prospects", "name": "Gamuda", "domain": "gamuda.com.my", "titles": ["Director", "Head of Digital", "Project Manager"], "industry": "Infrastructure & Engineering"},
    {"category": "AI Automation Prospects", "name": "Sunway", "domain": "sunway.com.my", "titles": ["Director", "General Manager", "Head of Operations"], "industry": "Healthcare, Hospitality & Real Estate"},
    {"category": "AI Automation Prospects", "name": "KPJ Healthcare", "domain": "kpjhealth.com.my", "titles": ["General Manager", "Director", "Operations"], "industry": "Private Healthcare & Hospitals"},
    {"category": "AI Automation Prospects", "name": "YTL", "domain": "ytl.com", "titles": ["Director", "General Manager", "Operations"], "industry": "Utilities & Infrastructure"},
    {"category": "AI Automation Prospects", "name": "UEM Edgenta", "domain": "uemedgenta.com", "titles": ["Head of Technology", "Director", "Operations"], "industry": "Healthcare Support & Asset Management"},
    {"category": "AI Automation Prospects", "name": "Avery Dennison", "domain": "averydennison.com", "titles": ["Operations Director", "Plant Manager", "General Manager"], "industry": "Manufacturing & Packaging Automation"},
    {"category": "AI Automation Prospects", "name": "Top Glove", "domain": "topglove.com", "titles": ["Director", "General Manager", "Head of Automation"], "industry": "Healthcare Manufacturing"},
    {"category": "AI Automation Prospects", "name": "Hartalega", "domain": "hartalega.com.my", "titles": ["Director", "General Manager", "Operations"], "industry": "Advanced Manufacturing"},
    {"category": "AI Automation Prospects", "name": "Dialog Group", "domain": "dialogasia.com", "titles": ["Director", "General Manager", "Operations"], "industry": "Technical Services & Infrastructure"}
]

def format_corporate_email(name, domain):
    return _shared_format_corporate_email(name, domain)

def build_excel_workbook(leads_pool, output_path):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    styles = get_workbook_styles()

    column_specs = [
        ("Category", "category", 26),
        ("Full Name", "name", 22),
        ("Job Title", "title", 28),
        ("Company", "company", 24),
        ("Location", "location", 20),
        ("Employees", "employees", 14),
        ("Industry", "industry", 26),
        ("Primary Corporate Email", "primary_email", 32),
        ("Deliverability Status", "email_status", 16),
        ("Confidence", "confidence_score", 12),
        ("Mail Infrastructure", "mail_provider", 28),
        ("Primary MX Host", "primary_mx", 26),
        ("LinkedIn Profile", "linkedin_url", 35),
        ("Outreach Channel", "outreach_channel", 20),
    ]

    intern_leads = [r for r in leads_pool if r.get("category") == "AI & Engineering Internships"]
    automation_leads = [r for r in leads_pool if r.get("category") == "AI Automation Prospects"]
    sheet_specs = [
        ("All 500 Leads", "Master Lead Registry (Candidate Pattern Emails Only)", leads_pool, "1E3A8A"),
        ("Engineering & AI Internships", "Top Engineering, Hardware & AI Internship Targets (Malaysia)", intern_leads, "1E3A8A"),
        ("AI Automation Clients", "High-Intent AI Automation & Modernization Prospects (Malaysia)", automation_leads, "0F766E"),
    ]

    for tab_name, title_text, sheet_leads, hdr_hex in sheet_specs:
        ws = wb.create_sheet(title=tab_name)
        write_styled_lead_sheet(
            ws,
            sheet_leads,
            column_specs,
            styles=styles,
            header_fill_hex=hdr_hex,
            banner_title=f"  {title_text.upper()}",
            banner_subtitle=f"  Pattern-Guessed Candidate Emails (Not SMTP Verified) via Apollo Session & DNS-over-HTTPS MX Lookup  |  Total Records: {len(sheet_leads)}",
            header_row=4,
            data_start_row=5,
            bold_cols={2, 4},
            status_col=9,
        )

    save_workbook_safe(wb, output_path)
    print(f"Saved Excel workbook to: {output_path}")


def _finalize_failed_run(telemetry, telemetry_path, reason):
    """Persist fail-closed telemetry and return non-zero exit code."""
    if reason and reason not in telemetry["errors"]:
        telemetry["errors"].append(reason)
    telemetry["status"] = "FAILED"
    telemetry["exit_code"] = 1
    write_telemetry(telemetry_path, telemetry)
    print(f"FAIL-CLOSED: {reason}")
    return 1, telemetry


def _ingest_leads_batch(
    raw_leads,
    all_harvested,
    seen_keys,
    co_name,
    domain,
    category,
    industry,
    title_kw,
    provider,
    primary_mx,
    telemetry,
):
    """Normalize and append unseen candidate leads from a single scraped page."""
    added = 0
    for row in raw_leads:
        name = str(row.get("name", "")).strip()
        co = str(row.get("company", "")).strip() or co_name
        li = str(row.get("linkedin_url", "")).strip()
        j_title = str(row.get("title", "")).strip() or title_kw
        loc = str(row.get("location", "")).strip() or "Malaysia"
        emp = str(row.get("employees", "")).strip() or "500+"
        ind = str(row.get("industry", "")).strip() or industry

        key = (name.lower(), co.lower())
        if key in seen_keys or len(name) < 2:
            continue
        seen_keys.add(key)

        corp_email, email_status, confidence_score = synthesize_corporate_email(name, domain)
        if email_status == STATUS_GENERIC_FALLBACK:
            telemetry["generic_fallback_count"] += 1
        else:
            telemetry["pattern_guess_count"] += 1

        record = {
            "category": category,
            "name": name,
            "title": j_title,
            "company": co,
            "location": loc,
            "employees": emp,
            "industry": ind,
            "primary_email": corp_email,
            "email_status": email_status,
            "confidence_score": confidence_score,
            "mail_provider": provider,
            "primary_mx": primary_mx,
            "linkedin_url": li,
            "outreach_channel": "LinkedIn InMail / Email" if li else "Corporate Email (Pattern Only)",
        }
        all_harvested.append(record)
        telemetry["leads_extracted"] += 1
        added += 1
    return added


def run_overnight_harvest(
    target_count=520,
    output_csv=OUTPUT_CSV,
    output_xlsx=OUTPUT_XLSX,
    telemetry_path=DEFAULT_TELEMETRY_PATH,
    targets=None,
    tab_getter=None,
    client_factory=None,
    mx_lookup=None,
    table_waiter=None,
    sleep_fn=time.sleep,
    page2_delay_s=6.0,
    retry_delay_s=4.0,
):
    """Run overnight Apollo extraction with honest labels and fail-closed telemetry."""
    telemetry = build_pipeline_telemetry("overnight_harvester_500.py", target_count=target_count)
    all_harvested = []
    seen_keys = set()

    if os.path.exists(output_csv):
        try:
            existing_rows = read_csv_rows_fail_closed(
                output_csv,
                required_columns=("name", "company", "primary_email", "email_status"),
                allow_missing=False,
            )
            for row in existing_rows:
                normalized = normalize_lead_verification(row)
                all_harvested.append(normalized)
                seen_keys.add((normalized.get("name", "").lower().strip(), normalized.get("company", "").lower().strip()))
            telemetry["initial_pool_count"] = len(all_harvested)
            print(f"Loaded {len(all_harvested)} existing candidate leads from {output_csv}.")
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            return _finalize_failed_run(telemetry, telemetry_path, f"Corrupt or unreadable CSV {output_csv}: {exc}")

    if len(all_harvested) < target_count:
        tab = (tab_getter or get_apollo_tab)(error_sink=telemetry["errors"])
        if not tab:
            telemetry["cdp_errors"] += 1
            return _finalize_failed_run(telemetry, telemetry_path, "Apollo tab not found on port 9222!")

        try:
            client = (client_factory or CDPClient)(tab["webSocketDebuggerUrl"])
        except (OSError, ValueError, RuntimeError) as exc:
            telemetry["cdp_errors"] += 1
            return _finalize_failed_run(telemetry, telemetry_path, f"Failed to connect CDP client: {exc}")

        print(f"Connected to Apollo tab: {tab.get('title', 'Apollo')}")
        print(f"\nTargeting at least {target_count} total candidate leads (PATTERN_GUESS / UNVERIFIED)...")
        mx_cache = {}
        active_targets = targets if targets is not None else TARGET_COMPANIES
        resolve_mx = mx_lookup or query_mx_doh
        wait_table = table_waiter or wait_for_apollo_table

        try:
            for t_idx, target in enumerate(active_targets, 1):
                if len(all_harvested) >= target_count:
                    print(f"\nTarget goal reached! Total harvested: {len(all_harvested)}")
                    break

                co_name = target["name"]
                domain = target["domain"]
                category = target["category"]
                industry = target["industry"]
                titles = target.get("titles", ["Engineer"])

                if domain not in mx_cache:
                    try:
                        mx_records = resolve_mx(domain, error_sink=telemetry["errors"])
                    except TypeError:
                        mx_records = resolve_mx(domain)
                    if not mx_records:
                        telemetry["mx_lookup_failures"] += 1
                    provider = classify_mail_provider(mx_records)
                    primary_mx = mx_records[0].split()[-1].strip(".") if mx_records else "Unresolved"
                    mx_cache[domain] = (provider, primary_mx)
                else:
                    provider, primary_mx = mx_cache[domain]

                print(f"\n[{t_idx}/{len(active_targets)}] Searching {co_name} ({category}) | Domain: {domain}")

                for title_kw in titles:
                    if len(all_harvested) >= target_count:
                        break

                    telemetry["targets_attempted"] += 1
                    co_enc = urllib.parse.quote(co_name, safe="")
                    title_enc = urllib.parse.quote(title_kw, safe="")
                    url = f"https://app.apollo.io/#/people?personLocations[]=Malaysia&qOrganizationName={co_enc}&personTitles[]={title_enc}&page=1"

                    try:
                        client.send("Page.navigate", {"url": url})
                        client.evaluate("window.location.reload()")

                        ready = wait_table(client, max_wait=20.0)
                        if not ready:
                            telemetry["table_timeouts"] += 1
                            telemetry["targets_failed"] += 1
                            telemetry["errors"].append(f"Table wait timed out for {co_name} ({title_kw})")
                            print(f"  > Title '{title_kw}': Timed out waiting for table to populate.")
                            continue

                        leads = client.evaluate(EXTRACT_DOM_SCRIPT)
                        if not isinstance(leads, list):
                            raise RuntimeError(f"Unexpected EXTRACT_DOM_SCRIPT payload type: {type(leads).__name__}")
                        print(f"  > Title '{title_kw}': Page 1 extracted {len(leads)} raw rows.")
                        _ingest_leads_batch(
                            leads,
                            all_harvested,
                            seen_keys,
                            co_name,
                            domain,
                            category,
                            industry,
                            title_kw,
                            provider,
                            primary_mx,
                            telemetry,
                        )

                        next_res = client.evaluate(CLICK_NEXT_SCRIPT)
                        if next_res and next_res.get("clicked"):
                            sleep_fn(page2_delay_s)
                            p2_leads = client.evaluate(EXTRACT_DOM_SCRIPT)
                            if not isinstance(p2_leads, list):
                                raise RuntimeError(f"Unexpected page-2 EXTRACT_DOM_SCRIPT payload type: {type(p2_leads).__name__}")
                            print(f"  > Title '{title_kw}': Page 2 extracted {len(p2_leads)} raw rows.")
                            _ingest_leads_batch(
                                p2_leads,
                                all_harvested,
                                seen_keys,
                                co_name,
                                domain,
                                category,
                                industry,
                                title_kw,
                                provider,
                                primary_mx,
                                telemetry,
                            )

                        telemetry["targets_succeeded"] += 1
                        print(f"  Current candidate total: {len(all_harvested)} / {target_count}")

                        if all_harvested:
                            sanitized_rows = [sanitize_lead_row(row) for row in all_harvested]
                            fieldnames = list(sanitized_rows[0].keys())
                            with open(output_csv, "w", encoding="utf-8", newline="") as handle:
                                writer = csv.DictWriter(handle, fieldnames=fieldnames)
                                writer.writeheader()
                                writer.writerows(sanitized_rows)
                            if len(all_harvested) % 50 < 15:
                                build_excel_workbook(sanitized_rows, output_xlsx)

                    except (OSError, ValueError, KeyError, RuntimeError, TimeoutError) as exc:
                        telemetry["targets_failed"] += 1
                        telemetry["cdp_errors"] += 1
                        telemetry["errors"].append(f"Target {co_name} ({title_kw}) failed: {exc}")
                        print(f"  Error on {co_name} ({title_kw}): {exc}")
                        sleep_fn(retry_delay_s)
        finally:
            if hasattr(client, "close"):
                client.close()

    telemetry["final_count"] = len(all_harvested)
    if not all_harvested:
        return _finalize_failed_run(telemetry, telemetry_path, "Zero leads harvested; failing closed without writing workbook.")

    if telemetry["targets_attempted"] > 0 and telemetry["targets_succeeded"] == 0:
        return _finalize_failed_run(telemetry, telemetry_path, "All attempted overnight Apollo queries failed or timed out.")

    sanitized_final = [sanitize_lead_row(row) for row in all_harvested]
    fieldnames = list(sanitized_final[0].keys())
    with open(output_csv, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(sanitized_final)
    telemetry["output_csv"] = output_csv

    build_excel_workbook(sanitized_final, output_xlsx)
    telemetry["output_xlsx"] = output_xlsx
    print(f"\nFinal compilation: {len(sanitized_final)} candidate leads saved to {output_xlsx}.")

    if telemetry["targets_failed"] > 0:
        telemetry["status"] = "FAILED_PARTIAL"
        telemetry["exit_code"] = 1
        write_telemetry(telemetry_path, telemetry)
        return 1, telemetry

    telemetry["status"] = "OK"
    telemetry["exit_code"] = 0
    write_telemetry(telemetry_path, telemetry)
    return 0, telemetry


def main():
    if sys.platform == "win32":
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", line_buffering=True)
    exit_code, _ = run_overnight_harvest(target_count=520)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
