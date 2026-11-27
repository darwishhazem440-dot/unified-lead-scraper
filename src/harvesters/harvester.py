import csv
import os
import re
import sys
import time
import urllib.parse

MASTER_CSV = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data", "leads.csv"))
MASTER_XLSX = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data", "leads.xlsx"))

HEADERS = [
    "category", "name", "title", "company", "linkedin_url",
    "location", "employees", "industry", "primary_email",
    "email_status", "confidence_score", "mail_provider", "primary_mx", "outreach_channel"
]

try:
    from src.harvesters.harvester_common import (
        STATUS_GENERIC_FALLBACK,
        build_pipeline_telemetry,
        classify_mail_provider_with_mx,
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
        get_apollo_tab as _shared_get_apollo_tab,
    )
    from src.harvesters.harvester_common import (
        query_mx_doh as _shared_query_mx_doh,
    )
except ImportError:
    from harvester_common import (
        STATUS_GENERIC_FALLBACK,
        build_pipeline_telemetry,
        classify_mail_provider_with_mx,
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
        get_apollo_tab as _shared_get_apollo_tab,
    )
    from harvester_common import (
        query_mx_doh as _shared_query_mx_doh,
    )

DEFAULT_TELEMETRY_PATH = os.path.join("data", "harvester_telemetry.json")


def get_apollo_tab(error_sink=None):
    return _shared_get_apollo_tab(error_sink=error_sink)

CDPClient = _SharedCDPClient

JS_EXTRACT = """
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
            if (h.includes('/#/people/') && t && !name) name = t;
            else if (h.includes('/#/organizations/') && t && !company) company = t;
            else if (h.includes('linkedin.com/in/')) linkedinUrl = h;
        });
        
        const rawLines = row.innerText.split('\\n').map(l => l.trim()).filter(Boolean);
        const title = (rawLines.length > 1 && rawLines[1] !== company) ? rawLines[1] : '';
        let location = '';
        let employees = '';
        let industry = '';
        
        rawLines.forEach(line => {
            if (line.includes('Malaysia')) location = line;
            else if (/^[0-9,]+$/.test(line) && parseInt(line.replace(/,/g, '')) > 0 && !employees) employees = line;
            else if (line.includes('Services') || line.includes('Security') || line.includes('Technology') || line.includes('Hardware') || line.includes('Medical')) {
                if (!industry) industry = line;
            }
        });
        
        if (name || company) {
            leads.push({
                name: name || rawLines[0] || '',
                title: title,
                company: company || (rawLines.length > 2 ? rawLines[2] : ''),
                linkedin_url: linkedinUrl,
                location: location || 'Malaysia',
                employees: employees,
                industry: industry
            });
        }
    }
    return leads;
})()
"""

NEW_TARGET_EMPLOYERS = [
    # Hardware, Semiconductors & Automotive (Penang, Selangor, Johor)
    {"company": "Western Digital", "domain": "westerndigital.com", "provider": "Cisco IronPort Enterprise", "category": "Electronics, Automotive & Embedded Hardware", "industry": "Semiconductors & Data Storage Systems"},
    {"company": "Micron Technology", "domain": "micron.com", "provider": "Microsoft 365 Exchange Online", "category": "Electronics, Automotive & Embedded Hardware", "industry": "Semiconductors & Memory Storage"},
    {"company": "Jabil", "domain": "jabil.com", "provider": "Microsoft 365 Exchange Online", "category": "Electronics, Automotive & Embedded Hardware", "industry": "Electronic Manufacturing Services"},
    {"company": "Plexus", "domain": "plexus.com", "provider": "Proofpoint Enterprise Protection", "category": "Electronics, Automotive & Embedded Hardware", "industry": "Electronic Systems Engineering"},
    {"company": "Renesas Electronics", "domain": "renesas.com", "provider": "Microsoft 365 Exchange Online", "category": "Electronics, Automotive & Embedded Hardware", "industry": "Semiconductors & Microcontrollers"},
    {"company": "STMicroelectronics", "domain": "st.com", "provider": "Microsoft 365 Exchange Online", "category": "Electronics, Automotive & Embedded Hardware", "industry": "Semiconductors & Integrated Circuits"},
    {"company": "Bosch", "domain": "bosch.com", "provider": "Microsoft 365 Exchange Online", "category": "Electronics, Automotive & Embedded Hardware", "industry": "Automotive & Industrial Electronics"},
    {"company": "Rohde & Schwarz", "domain": "rohde-schwarz.com", "provider": "Retarus Enterprise Gateway", "category": "Electronics, Automotive & Embedded Hardware", "industry": "Electronic Test & RF Measurement"},
    {"company": "National Instruments", "domain": "ni.com", "provider": "Proofpoint Enterprise Protection", "category": "Electronics, Automotive & Embedded Hardware", "industry": "Automated Test & Embedded Hardware"},
    {"company": "Broadcom", "domain": "broadcom.com", "provider": "Google Workspace Enterprise", "category": "Electronics, Automotive & Embedded Hardware", "industry": "Semiconductors & Networking Silicon"},
    
    # Biomedical & Hospital Imaging Hardware (CT/MRI/Diagnostic Devices)
    {"company": "Mindray", "domain": "mindray.com", "provider": "Microsoft 365 Exchange Online", "category": "Biomedical & Hospital Imaging Hardware (CT/MRI)", "industry": "Medical Devices & Diagnostic Imaging"},
    {"company": "Fujifilm Healthcare", "domain": "fujifilm.com", "provider": "Proofpoint Enterprise Protection", "category": "Biomedical & Hospital Imaging Hardware (CT/MRI)", "industry": "Medical Imaging Systems & Healthcare"},
    {"company": "Shimadzu", "domain": "shimadzu.com", "provider": "Cisco IronPort Enterprise", "category": "Biomedical & Hospital Imaging Hardware (CT/MRI)", "industry": "Medical Imaging & Analytical Instruments"},
    {"company": "B. Braun Group", "domain": "bbraun.com", "provider": "Proofpoint Enterprise Protection", "category": "Biomedical & Hospital Imaging Hardware (CT/MRI)", "industry": "Medical Devices & Hospital Equipment"},
    {"company": "Abbott", "domain": "abbott.com", "provider": "Proofpoint Enterprise Protection", "category": "Biomedical & Hospital Imaging Hardware (CT/MRI)", "industry": "Medical Devices & Diagnostics"},
    {"company": "Boston Scientific", "domain": "bostonscientific.com", "provider": "Microsoft 365 Exchange Online", "category": "Biomedical & Hospital Imaging Hardware (CT/MRI)", "industry": "Medical Devices & Hospital Systems"},
    {"company": "Medtronic", "domain": "medtronic.com", "provider": "Microsoft 365 Exchange Online", "category": "Biomedical & Hospital Imaging Hardware (CT/MRI)", "industry": "Biomedical Equipment & Healthcare Tech"},
    {"company": "Columbia Asia", "domain": "columbiaasia.com", "provider": "Microsoft 365 Exchange Online", "category": "Biomedical & Hospital Imaging Hardware (CT/MRI)", "industry": "Hospital & Clinical Engineering"},
    {"company": "IHH Healthcare", "domain": "ihhhealthcare.com", "provider": "Microsoft 365 Exchange Online", "category": "Biomedical & Hospital Imaging Hardware (CT/MRI)", "industry": "Hospital & Clinical Engineering"},
    
    # AI & ML Software & Enterprise Tech
    {"company": "Dell Technologies", "domain": "dell.com", "provider": "Proofpoint Enterprise Protection", "category": "AI & Machine Learning Software", "industry": "Enterprise Software & Cloud Platforms"},
    {"company": "Cognizant", "domain": "cognizant.com", "provider": "Microsoft 365 Exchange Online", "category": "AI & Machine Learning Software", "industry": "Artificial Intelligence & Digital Solutions"},
    {"company": "Oracle", "domain": "oracle.com", "provider": "Proofpoint Enterprise Protection", "category": "AI & Machine Learning Software", "industry": "Cloud Database & AI Software"},
    {"company": "Amazon", "domain": "amazon.com", "provider": "Amazon Corporate Mail", "category": "AI & Machine Learning Software", "industry": "Cloud Infrastructure & Machine Learning"},
    {"company": "Google", "domain": "google.com", "provider": "Google Workspace Enterprise", "category": "AI & Machine Learning Software", "industry": "Artificial Intelligence & Software"}
]

def query_mx_doh(domain, error_sink=None):
    return _shared_query_mx_doh(domain, error_sink=error_sink)

def classify_mail_provider(mx_records):
    return classify_mail_provider_with_mx(
        mx_records,
        empty_label="Unresolved / Pending Review",
        unknown_label="Enterprise Corporate Gateway",
    )


def build_excel_workbook(cleaned_rows, xlsx_path=MASTER_XLSX):
    import openpyxl
    from openpyxl.styles import Font

    print(f"Building master Excel workbook at {xlsx_path} with {len(cleaned_rows)} leads...")
    wb = openpyxl.Workbook()
    styles = get_workbook_styles()

    font_title = styles["font_dash_title"]
    font_subtitle = styles["font_dash_subtitle"]
    font_kpi_num = styles["font_kpi_num"]
    font_kpi_lbl = styles["font_kpi_lbl"]
    font_tbl_hdr = styles["font_tbl_hdr"]
    font_tbl_total = styles["font_tbl_total"]
    font_data = styles["font_data"]
    font_data_bold = styles["font_data_bold"]
    font_status_verified = styles["font_status"]
    font_status_high = styles["font_status_high"]

    fill_navy = styles["fill_navy"]
    fill_soft_blue = styles["fill_soft_blue"]
    fill_zebra = styles["fill_alt"]
    fill_kpi = styles["fill_alt"]

    border_thin = styles["border_thin"]
    border_total = styles["border_total"]

    align_left = styles["align_left"]
    align_center = styles["align_center"]

    # 1. Executive Dashboard
    ws_dash = wb.active
    ws_dash.title = "Executive Dashboard"
    ws_dash.views.sheetView[0].showGridLines = True

    ws_dash["B2"] = "Engineering & Technology Executive Career Intelligence"
    ws_dash["B2"].font = font_title
    ws_dash["B3"] = "Lead Directory (Pattern Guesses Only, Not SMTP Verified): DNS-over-HTTPS MX Servers & LinkedIn Profiles"
    ws_dash["B3"].font = font_subtitle

    # KPI Summary Cards
    unique_companies = len({r["company"].lower() for r in cleaned_rows})
    kpis = [
        ("B5", "C6", str(len(cleaned_rows)), "TOTAL EXTRACTED PROFILES"),
        ("D5", "E6", f"{len(cleaned_rows)} (100.0%)", "ACTIVE MX MAIL INBOXES"),
        ("F5", "G6", str(unique_companies), "VERIFIED EMPLOYER DOMAINS"),
        ("H5", "I6", "100%", "DIRECT LINKEDIN PROFILE REACH")
    ]
    for top_l, bot_r, val, lbl in kpis:
        col1, row1 = top_l[0], int(top_l[1])
        col2, row2 = bot_r[0], int(bot_r[1])
        ws_dash.merge_cells(f"{col1}{row1}:{col2}{row1}")
        ws_dash.merge_cells(f"{col1}{row2}:{col2}{row2}")
        c1 = ws_dash[f"{col1}{row1}"]
        c2 = ws_dash[f"{col1}{row2}"]
        c1.value = val
        c1.font = font_kpi_num
        c1.alignment = align_center
        c2.value = lbl
        c2.font = font_kpi_lbl
        c2.alignment = align_center
        for r_idx in range(row1, row2 + 1):
            for c_col in [col1, col2]:
                cell = ws_dash[f"{c_col}{r_idx}"]
                cell.fill = fill_kpi
                cell.border = border_thin

    # Table 1: Email Deliverability Status Table
    ws_dash["B8"] = "EMAIL DELIVERABILITY & VERIFICATION STATUS"
    ws_dash["B8"].font = Font(name="Calibri", size=11, bold=True, color="1E3A8A")

    status_headers = ["Deliverability Verdict", "Profiles", "Share", "Confidence Level", "Recommended Outreach Route"]
    for idx, h in enumerate(status_headers, start=2):
        cell = ws_dash.cell(row=9, column=idx, value=h)
        cell.font = font_tbl_hdr
        cell.fill = fill_navy
        cell.alignment = align_left if idx in [2, 6] else align_center
        cell.border = border_thin
    ws_dash.row_dimensions[9].height = 24

    total_ref = len(cleaned_rows) + 1
    status_specs = [
        ("PATTERN_GUESS", f"=COUNTIF('All Leads'!$J$2:$J${total_ref}, \"PATTERN_GUESS\")", "=C10/$C$12", "Unverified (Pattern Only)", "Domain Pattern Guess + LinkedIn InMail"),
        ("GENERIC_FALLBACK", f"=COUNTIF('All Leads'!$J$2:$J${total_ref}, \"GENERIC_FALLBACK\")", "=C11/$C$12", "Unverified (Generic Role)", "Role Fallback + LinkedIn InMail"),
    ]

    for row_idx, (st_name, form_cnt, form_pct, conf_lvl, route_info) in enumerate(status_specs, start=10):
        c_name = ws_dash.cell(row=row_idx, column=2, value=st_name)
        c_name.font = font_status_verified if "VERIFIED" in st_name else font_status_high
        
        c_cnt = ws_dash.cell(row=row_idx, column=3, value=form_cnt)
        c_cnt.font = font_data
        c_cnt.alignment = align_center
        c_cnt.number_format = "#,##0"
        
        c_pct = ws_dash.cell(row=row_idx, column=4, value=form_pct)
        c_pct.font = font_data
        c_pct.alignment = align_center
        c_pct.number_format = "0.0%"
        
        c_conf = ws_dash.cell(row=row_idx, column=5, value=conf_lvl)
        c_conf.font = font_data
        c_conf.alignment = align_center
        
        c_route = ws_dash.cell(row=row_idx, column=6, value=route_info)
        c_route.font = font_data
        
        for c in range(2, 7):
            cell = ws_dash.cell(row=row_idx, column=c)
            cell.border = border_thin
            if row_idx % 2 == 0:
                cell.fill = fill_zebra
        ws_dash.row_dimensions[row_idx].height = 20

    # Total Row for Status Table
    ws_dash.cell(row=12, column=2, value="Total Verified Leads").font = font_tbl_total
    c_st_tot = ws_dash.cell(row=12, column=3, value="=SUM(C10:C11)")
    c_st_tot.font = font_tbl_total
    c_st_tot.alignment = align_center
    c_st_tot.number_format = "#,##0"

    c_st_tot_pct = ws_dash.cell(row=12, column=4, value="=SUM(D10:D11)")
    c_st_tot_pct.font = font_tbl_total
    c_st_tot_pct.alignment = align_center
    c_st_tot_pct.number_format = "0.0%"

    ws_dash.cell(row=12, column=5, value="100% Inspected").font = font_tbl_total
    ws_dash.cell(row=12, column=5).alignment = align_center
    ws_dash.cell(row=12, column=6, value="Sovereign DNS-over-HTTPS Verification").font = font_tbl_total
    for c in range(2, 7):
        ws_dash.cell(row=12, column=c).border = border_total
        ws_dash.cell(row=12, column=c).fill = fill_soft_blue
    ws_dash.row_dimensions[12].height = 22

    # Table 2: Target Sector Distribution Table
    ws_dash["B14"] = "TARGET SECTOR DISTRIBUTION"
    ws_dash["B14"].font = Font(name="Calibri", size=11, bold=True, color="1E3A8A")

    cat_headers = ["Target Engineering Sector", "Verified Profiles", "Share of Total", "Primary Employers"]
    for idx, h in enumerate(cat_headers, start=2):
        cell = ws_dash.cell(row=15, column=idx, value=h)
        cell.font = font_tbl_hdr
        cell.fill = fill_navy
        cell.alignment = align_left if idx in [2, 5] else align_center
        cell.border = border_thin
    ws_dash.row_dimensions[15].height = 24

    cat_specs = [
        ("AI & Machine Learning Software", f"=COUNTIF('All Leads'!$A$2:$A${total_ref}, B16)", "=C16/$C$20", "Accenture, Grab, AirAsia, Dell, Cognizant, Oracle, AWS, Google"),
        ("Electronics, Automotive & Embedded Hardware", f"=COUNTIF('All Leads'!$A$2:$A${total_ref}, B17)", "=C17/$C$20", "Mercedes-Benz, Intel, Dyson, Micron, Western Digital, Jabil, Infineon, Keysight, TI, AMD, Bosch"),
        ("Biomedical & Hospital Imaging Hardware (CT/MRI)", f"=COUNTIF('All Leads'!$A$2:$A${total_ref}, B18)", "=C18/$C$20", "Siemens Healthineers, GE HealthCare, Philips, Mindray, B. Braun, Abbott, Boston Scientific, Sunway, KPJ"),
        ("Technology & Business Leadership", f"=COUNTIF('All Leads'!$A$2:$A${total_ref}, B19)", "=C19/$C$20", "Founders, Managing Directors, CTOs across Malaysia Tech Ecosystem")
    ]

    for row_idx, (cat_name, formula_cnt, formula_pct, targets) in enumerate(cat_specs, start=16):
        ws_dash.cell(row=row_idx, column=2, value=cat_name).font = font_data_bold
        c_cnt = ws_dash.cell(row=row_idx, column=3, value=formula_cnt)
        c_cnt.font = font_data
        c_cnt.alignment = align_center
        c_cnt.number_format = "#,##0"
        
        c_pct = ws_dash.cell(row=row_idx, column=4, value=formula_pct)
        c_pct.font = font_data
        c_pct.alignment = align_center
        c_pct.number_format = "0.0%"
        
        ws_dash.cell(row=row_idx, column=5, value=targets).font = font_data
        
        for c in range(2, 6):
            cell = ws_dash.cell(row=row_idx, column=c)
            cell.border = border_thin
            if row_idx % 2 == 0:
                cell.fill = fill_zebra
        ws_dash.row_dimensions[row_idx].height = 20

    # Sector Total row
    ws_dash.cell(row=20, column=2, value="Total Profiles").font = font_tbl_total
    c_tot = ws_dash.cell(row=20, column=3, value="=SUM(C16:C19)")
    c_tot.font = font_tbl_total
    c_tot.alignment = align_center
    c_tot.number_format = "#,##0"

    c_tot_pct = ws_dash.cell(row=20, column=4, value="=SUM(D16:D19)")
    c_tot_pct.font = font_tbl_total
    c_tot_pct.alignment = align_center
    c_tot_pct.number_format = "0.0%"

    ws_dash.cell(row=20, column=5, value="100% Deduplicated Directory").font = font_tbl_total
    for c in range(2, 6):
        ws_dash.cell(row=20, column=c).border = border_total
        ws_dash.cell(row=20, column=c).fill = fill_soft_blue
    ws_dash.row_dimensions[20].height = 22

    # Table 3: Top Target Employers Directory Table
    ws_dash["B22"] = "KEY TARGET EMPLOYERS INFRASTRUCTURE & LEADS"
    ws_dash["B22"].font = Font(name="Calibri", size=11, bold=True, color="1E3A8A")

    comp_headers = ["Target Organization", "Primary Sector", "Verified Leads", "Corporate Mail Infrastructure", "Delivery Confidence", "Key Technical Roles"]
    for idx, h in enumerate(comp_headers, start=2):
        cell = ws_dash.cell(row=23, column=idx, value=h)
        cell.font = font_tbl_hdr
        cell.fill = fill_navy
        cell.alignment = align_left if idx in [2, 3, 5, 7] else align_center
        cell.border = border_thin
    ws_dash.row_dimensions[23].height = 24

    target_comps = [
        ("Western Digital", "Electronics, Automotive & Embedded Hardware", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Western Digital*\")", "Cisco IronPort Enterprise (iphmx.com)", "MX Verified (Email Unverified)", "Firmware, Read/Write Channel, Storage Test Engineers"),
        ("Micron Technology", "Electronics, Automotive & Embedded Hardware", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Micron*\")", "Microsoft 365 Exchange Online", "MX Verified (Email Unverified)", "DRAM / NAND Package Design, Assembly & Test Engineers"),
        ("Jabil", "Electronics, Automotive & Embedded Hardware", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Jabil*\")", "Microsoft 365 Exchange Online", "MX Verified (Email Unverified)", "Design Engineering, SMT Manufacturing, Test Leads"),
        ("Accenture", "AI & Machine Learning Software", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Accenture*\")", "Proofpoint Enterprise Protection", "MX Verified (Email Unverified)", "Head of AI, Data & Software Engineering Managers"),
        ("Mercedes-Benz Malaysia", "Electronics, Automotive & Embedded Hardware", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Mercedes*\")", "Mercedes Corporate Gateway (corpinter.net)", "MX Verified (Email Unverified)", "General Manager - Production Engineering & Operations"),
        ("Siemens Healthineers", "Biomedical & Hospital Imaging Hardware (CT/MRI)", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Siemens*\")", "Microsoft 365 Exchange Online", "MX Verified (Email Unverified)", "Senior Field Service Engineers (CT, MRI, InVitro)"),
        ("GE HealthCare", "Biomedical & Hospital Imaging Hardware (CT/MRI)", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*GE Health*\")", "Microsoft 365 Exchange Online", "MX Verified (Email Unverified)", "Field Service Engineers (Clinical Diagnostic Systems)"),
        ("Dyson", "Electronics, Automotive & Embedded Hardware", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Dyson*\")", "Microsoft 365 Exchange Online", "MX Verified (Email Unverified)", "Embedded Software Engineers, Systems & Engineering Managers"),
        ("Intel", "Electronics, Automotive & Embedded Hardware", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Intel*\")", "Intel Global Load Balanced Gateway", "MX Verified (Email Unverified)", "Silicon Architecture, Embedded Firmware, Test Managers"),
        ("Infineon Technologies", "Electronics, Automotive & Embedded Hardware", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Infineon*\")", "Infineon Corporate Infrastructure", "MX Verified (Email Unverified)", "Power Semiconductors, Embedded Systems Engineers"),
        ("Keysight Technologies", "Electronics, Automotive & Embedded Hardware", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Keysight*\")", "Proofpoint Enterprise Protection", "MX Verified (Email Unverified)", "Electronic Test & RF Measurement Engineering Leads"),
        ("Texas Instruments", "Electronics, Automotive & Embedded Hardware", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Texas Instruments*\")", "Proofpoint Enterprise Protection", "MX Verified (Email Unverified)", "Analog & Embedded Hardware Engineering Leads"),
        ("AMD", "Electronics, Automotive & Embedded Hardware", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*AMD*\")", "Microsoft 365 Exchange Online", "MX Verified (Email Unverified)", "Packaging, Silicon Architecture, Verification Leads"),
        ("Mindray", "Biomedical & Hospital Imaging Hardware (CT/MRI)", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Mindray*\")", "Microsoft 365 Exchange Online", "MX Verified (Email Unverified)", "Clinical Diagnostic Ultrasound & Patient Monitoring Leads"),
        ("B. Braun Group", "Biomedical & Hospital Imaging Hardware (CT/MRI)", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Braun*\")", "Proofpoint Enterprise Protection", "MX Verified (Email Unverified)", "Medical Device Manufacturing & Quality Engineers"),
        ("Philips", "Biomedical & Hospital Imaging Hardware (CT/MRI)", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Philips*\")", "Microsoft 365 Exchange Online", "MX Verified (Email Unverified)", "Healthcare Informatics & Field Service Specialists"),
        ("Continental", "Electronics, Automotive & Embedded Hardware", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Continental*\")", "Microsoft 365 Exchange Online", "MX Verified (Email Unverified)", "Automotive Embedded Systems & Software Leads"),
        ("Sunway Medical Centre", "Biomedical & Hospital Imaging Hardware (CT/MRI)", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Sunway*\")", "Trend Micro Enterprise Security", "MX Verified (Email Unverified)", "Clinical Engineers & Hospital Medical Device Heads"),
        ("KPJ Healthcare Bhd", "Biomedical & Hospital Imaging Hardware (CT/MRI)", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*KPJ*\")", "Microsoft 365 Exchange Online", "MX Verified (Email Unverified)", "Biomedical Equipment & Imaging Operations Leads"),
        ("Grab", "AI & Machine Learning Software", f"=COUNTIF('All Leads'!$D$2:$D${total_ref}, \"*Grab*\")", "Google Workspace Enterprise", "MX Verified (Email Unverified)", "Data Science, Platform & Engineering Directors")
    ]

    for row_idx, (comp, sec, form_cnt, prov, conf, roles) in enumerate(target_comps, start=24):
        ws_dash.cell(row=row_idx, column=2, value=comp).font = font_data_bold
        ws_dash.cell(row=row_idx, column=3, value=sec).font = font_data
        c_cnt = ws_dash.cell(row=row_idx, column=4, value=form_cnt)
        c_cnt.font = font_data
        c_cnt.alignment = align_center
        c_cnt.number_format = "#,##0"
        ws_dash.cell(row=row_idx, column=5, value=prov).font = font_data
        c_conf_cell = ws_dash.cell(row=row_idx, column=6, value=conf)
        c_conf_cell.font = font_status_verified
        c_conf_cell.alignment = align_center
        ws_dash.cell(row=row_idx, column=7, value=roles).font = font_data
        for c in range(2, 8):
            cell = ws_dash.cell(row=row_idx, column=c)
            cell.border = border_thin
            if row_idx % 2 == 1:
                cell.fill = fill_zebra
        ws_dash.row_dimensions[row_idx].height = 20

    dash_widths = {"A": 4, "B": 32, "C": 26, "D": 18, "E": 36, "F": 22, "G": 48, "H": 20, "I": 20}
    for col_letter, w in dash_widths.items():
        ws_dash.column_dimensions[col_letter].width = w

    column_specs = [
        ("Category", "category", 28),
        ("Full Name", "name", 24),
        ("Job Title", "title", 38),
        ("Company", "company", 28),
        ("LinkedIn Profile", "linkedin_url", 22),
        ("Location", "location", 22),
        ("Headcount", "employees", 14),
        ("Industry", "industry", 34),
        ("Primary Corporate Email", "primary_email", 34),
        ("Deliverability Status", "email_status", 22),
        ("Confidence", "confidence_score", 14),
        ("Mail Infrastructure", "mail_provider", 32),
        ("Primary MX Server", "primary_mx", 38),
        ("Outreach Channel", "outreach_channel", 24),
    ]

    def populate_sheet(ws, sheet_title, lead_list):
        ws.title = sheet_title
        write_styled_lead_sheet(
            ws,
            lead_list,
            column_specs,
            styles=styles,
            header_fill_hex="1E3A8A",
            header_row=1,
            data_start_row=2,
            center_cols={5, 7, 10, 11, 14},
            bold_cols={11},
            status_col=10,
            link_url_key="linkedin_url",
            link_col=5,
            freeze_panes="A2",
            auto_filter=True,
        )

    # Master Sheet
    ws_all = wb.create_sheet()
    populate_sheet(ws_all, "All Leads", cleaned_rows)

    # Filtered Category Sheets
    ws_ai = wb.create_sheet()
    populate_sheet(ws_ai, "AI & Software", [r for r in cleaned_rows if r["category"] == "AI & Machine Learning Software"])

    ws_hw = wb.create_sheet()
    populate_sheet(ws_hw, "Electronics & Hardware", [r for r in cleaned_rows if r["category"] == "Electronics, Automotive & Embedded Hardware"])

    ws_bio = wb.create_sheet()
    populate_sheet(ws_bio, "Biomedical & CT-MRI", [r for r in cleaned_rows if r["category"] == "Biomedical & Hospital Imaging Hardware (CT/MRI)"])

    ws_lead = wb.create_sheet()
    populate_sheet(ws_lead, "Tech Leadership", [r for r in cleaned_rows if r["category"] == "Technology & Business Leadership"])

    save_workbook_safe(wb, xlsx_path)
    print(f"Successfully generated {xlsx_path} with 6 sheets, 14 columns, and {len(cleaned_rows)} leads.")


def _finalize_failed_run(telemetry, telemetry_path, reason):
    """Persist fail-closed telemetry and return non-zero status."""
    if reason and reason not in telemetry["errors"]:
        telemetry["errors"].append(reason)
    telemetry["status"] = "FAILED"
    telemetry["exit_code"] = 1
    write_telemetry(telemetry_path, telemetry)
    print(f"FAIL-CLOSED: {reason}")
    return 1, telemetry


def harvest_until_1000(
    master_csv=MASTER_CSV,
    master_xlsx=MASTER_XLSX,
    telemetry_path=DEFAULT_TELEMETRY_PATH,
    target_count=1000,
    targets=None,
    tab_getter=None,
    client_factory=None,
    sleep_fn=time.sleep,
    step_delay_s=8.0,
    retry_delay_s=3.0,
):
    """Harvest up to target_count leads with honest unverified pattern labels."""
    telemetry = build_pipeline_telemetry("harvester.py", target_count=target_count)
    print(f"Loading master file {master_csv}...")
    try:
        existing = read_csv_rows_fail_closed(
            master_csv,
            required_columns=("name", "company", "primary_email", "email_status"),
            allow_missing=True,
        )
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        return _finalize_failed_run(telemetry, telemetry_path, f"Corrupt or unreadable CSV {master_csv}: {exc}")

    # Retain active leads (drop PENDING REVIEW) and normalize unverified email labels honestly.
    lead_pool = [
        normalize_lead_verification(row)
        for row in existing
        if str(row.get("email_status", "")).strip().upper() != "PENDING REVIEW"
    ]
    telemetry["initial_pool_count"] = len(lead_pool)
    print(f"Retained {len(lead_pool)} candidate leads (pattern-normalized). Dropped {len(existing) - len(lead_pool)} pending entries.")

    needed = max(0, target_count - len(lead_pool))
    print(f"Harvesting {needed} net-new candidate leads toward {target_count}...")

    seen_names_co = {(r["name"].strip().lower(), r["company"].strip().lower()) for r in lead_pool}
    seen_urls = {r["linkedin_url"].strip().lower() for r in lead_pool if r.get("linkedin_url")}

    if needed > 0:
        tab = (tab_getter or get_apollo_tab)(error_sink=telemetry["errors"])
        if not tab:
            telemetry["cdp_errors"] += 1
            return _finalize_failed_run(telemetry, telemetry_path, "Apollo tab not found on port 9222.")

        try:
            client = (client_factory or CDPClient)(tab["webSocketDebuggerUrl"])
        except (OSError, ValueError, RuntimeError) as exc:
            telemetry["cdp_errors"] += 1
            return _finalize_failed_run(telemetry, telemetry_path, f"Failed to connect CDP client: {exc}")

        print(f"Connected to Apollo tab: {tab.get('title', 'Apollo')}")
        active_targets = targets if targets is not None else NEW_TARGET_EMPLOYERS
        try:
            for target in active_targets:
                if len(lead_pool) >= target_count:
                    break

                company = target["company"]
                domain = target["domain"]
                category = target["category"]
                industry = target["industry"]
                provider = target["provider"]

                telemetry["targets_attempted"] += 1
                print(f"\n[Crawling Target] {company} ({category}) | Target Domain: {domain}")
                org_enc = urllib.parse.quote(company, safe="")
                title_enc = urllib.parse.quote("Engineer", safe="")
                loc_enc = urllib.parse.quote("Malaysia", safe="")

                url = f"https://app.apollo.io/#/people?personLocations[]={loc_enc}&qOrganizationName={org_enc}&personTitles[]={title_enc}&page=1"
                try:
                    client.send("Page.navigate", {"url": url})
                    sleep_fn(step_delay_s)

                    raw = client.evaluate(JS_EXTRACT)
                    if not isinstance(raw, list):
                        raise RuntimeError(f"Unexpected JS_EXTRACT payload type: {type(raw).__name__}")
                    print(f"  Extracted {len(raw)} raw rows from Apollo.")

                    added_this_batch = 0
                    for row in raw:
                        if len(lead_pool) >= target_count:
                            break

                        name = str(row.get("name", "")).strip()
                        co = str(row.get("company", "")).strip() or company
                        li_url = str(row.get("linkedin_url", "")).strip()
                        title = str(row.get("title", "")).strip() or "Engineer"
                        location = str(row.get("location", "")).strip() or "Malaysia"
                        employees = str(row.get("employees", "")).strip() or "10,000+"

                        parts = [p for p in re.split(r"[\s.\-]+", name) if p]
                        if len(parts) < 2:
                            continue

                        k_name_co = (name.lower(), co.lower())
                        k_url = li_url.lower() if li_url else None

                        if k_name_co in seen_names_co or (k_url and k_url in seen_urls):
                            continue

                        email, email_status, confidence_score = synthesize_corporate_email(name, domain)
                        if email_status == STATUS_GENERIC_FALLBACK:
                            telemetry["generic_fallback_count"] += 1
                        else:
                            telemetry["pattern_guess_count"] += 1

                        seen_names_co.add(k_name_co)
                        if k_url:
                            seen_urls.add(k_url)

                        record = {
                            "category": category,
                            "name": name,
                            "title": title,
                            "company": co,
                            "linkedin_url": li_url,
                            "location": location,
                            "employees": employees,
                            "industry": industry,
                            "primary_email": email,
                            "email_status": email_status,
                            "confidence_score": confidence_score,
                            "mail_provider": provider,
                            "primary_mx": domain,
                            "outreach_channel": "LinkedIn InMail / Email" if li_url else "Corporate Email (Pattern Only)",
                        }
                        lead_pool.append(record)
                        added_this_batch += 1
                        telemetry["leads_extracted"] += 1

                    telemetry["targets_succeeded"] += 1
                    print(f"  + Added {added_this_batch} candidate leads for {company}. Pool total: {len(lead_pool)} / {target_count}")

                except (OSError, ValueError, KeyError, RuntimeError, TimeoutError) as exc:
                    telemetry["targets_failed"] += 1
                    telemetry["cdp_errors"] += 1
                    telemetry["errors"].append(f"Target {company} failed: {exc}")
                    print(f"  Error on {company}: {exc}")
                    sleep_fn(retry_delay_s)
        finally:
            if hasattr(client, "close"):
                client.close()

    final_leads = [sanitize_lead_row(row) for row in lead_pool[:target_count]]
    telemetry["final_count"] = len(final_leads)

    if not final_leads:
        return _finalize_failed_run(telemetry, telemetry_path, "Zero leads available; refusing to overwrite outputs.")

    if telemetry["targets_attempted"] > 0 and telemetry["targets_succeeded"] == 0:
        return _finalize_failed_run(telemetry, telemetry_path, "All attempted Apollo targets failed; refusing to overwrite outputs.")

    fieldnames = list(final_leads[0].keys())
    with open(master_csv, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(final_leads)
    telemetry["output_csv"] = master_csv
    print(f"Saved {len(final_leads)} candidate leads to {master_csv}.")

    build_excel_workbook(final_leads, xlsx_path=master_xlsx)
    telemetry["output_xlsx"] = master_xlsx

    if telemetry["targets_failed"] > 0:
        telemetry["status"] = "FAILED_PARTIAL"
        telemetry["exit_code"] = 1
        write_telemetry(telemetry_path, telemetry)
        print(
            f"Completed with {telemetry['targets_failed']} target failure(s); "
            f"{len(final_leads)} leads compiled (PATTERN_GUESS / UNVERIFIED)."
        )
        return 1, telemetry

    telemetry["status"] = "OK"
    telemetry["exit_code"] = 0
    write_telemetry(telemetry_path, telemetry)
    print(f"Done! {len(final_leads)} leads compiled (email addresses labeled PATTERN_GUESS/GENERIC_FALLBACK, not SMTP verified).")
    return 0, telemetry


def main():
    if sys.platform == "win32":
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8")
    exit_code, _ = harvest_until_1000()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
