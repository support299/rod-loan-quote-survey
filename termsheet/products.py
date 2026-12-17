"""
Default definitions of the 6 loan calculators, rebuilt from Rod's Excel files.

Each product is a config dict:
  steps:  the pages of the workbook, in order. A step holds rows:
            {"kind": "input",   "key", "label", "type", "default", "options", "note", "help"}
            {"kind": "formula", "key", "label", "formula", "format", "note", "hidden"}
            {"kind": "section", "label"}
          A "document" step is the printable term sheet.
  tables: pricing tables (the LOAN MATRIX), read with TABLE("loan_matrix", row, column).
  lists:  dropdown lists (Sheet3 in the DSCR files).

Labels and notes may themselves be formulas ("=IF(...)"); a label that comes out blank
hides the row, which is how the ENTRY sheet hides fields that do not apply.

These are only the starting point: admins edit formulas, tables and lists in the app,
and every saved change becomes a new version. The formulas deliberately copy the Excel
files as they are, including the quirks listed in source_notes.
"""
import json
from pathlib import Path

_SEED_DIR = Path(__file__).resolve().parent / "seed"


def _matrices():
    with open(_SEED_DIR / "loan_matrices.json", encoding="utf-8") as f:
        return json.load(f)


def inp(key, label, type="text", default=None, options=None, note=None, help=None, list=None):
    row = {"kind": "input", "key": key, "label": label, "type": type}
    if default is not None:
        row["default"] = default
    if options is not None:
        row["options"] = options
    if list is not None:
        row["list"] = list
    if note:
        row["note"] = note
    if help:
        row["help"] = help
    return row


def fx(key, label, formula, format="number", note=None, hidden=False, style=None):
    row = {"kind": "formula", "key": key, "label": label, "formula": formula, "format": format}
    if note:
        row["note"] = note
    if hidden:
        row["hidden"] = True
    if style:
        row["style"] = style
    return row


def sec(label):
    return {"kind": "section", "label": label}


DISCLAIMER = "This is an estimate of costs for a prospective borrower, and does not represent an offer to lend"

# Column "type" only changes how the editor shows a value; the stored numbers are as in the Excel:
# "pct" = whole-number percent (70 means 70%), "percent" = fraction (0.3 means 30%).
MATRIX_COLUMNS = [
    {"key": "min_loan", "label": "Min", "type": "currency"},
    {"key": "max_loan", "label": "Max", "type": "currency"},
    {"key": "ltc1", "label": "LTC/V 1", "type": "pct"},
    {"key": "ltc2", "label": "LTC/V 2", "type": "pct"},
    {"key": "ltc3", "label": "LTC/V 3", "type": "pct"},
    {"key": "ltc4", "label": "LTC/V 4", "type": "pct"},
    {"key": "ltarv1", "label": "LTARV 1", "type": "pct"},
    {"key": "ltarv2", "label": "LTARV 2", "type": "pct"},
    {"key": "ltarv3", "label": "LTARV 3", "type": "pct"},
    {"key": "ltarv4", "label": "LTARV 4", "type": "pct"},
    {"key": "rehab_max", "label": "Rehab Max 1", "type": "percent"},
    {"key": "fico_min", "label": "FICO Min", "type": "number"},
    {"key": "exp1", "label": "EXP 1", "type": "number"},
    {"key": "exp2", "label": "EXP 2", "type": "number"},
    {"key": "exp3", "label": "EXP 3", "type": "number"},
    {"key": "exp4", "label": "EXP 4", "type": "number"},
    {"key": "reserves", "label": "Reserves", "type": "currency"},
    {"key": "ppp", "label": "PPP", "type": "text"},
    {"key": "excluded_states", "label": "No States", "type": "text"},
]


# ====================================================================== DSCR

# Rate buydown (Flip Funding loan programs): each point paid lowers the rate by BUYDOWN_STEP,
# but never below BUYDOWN_MIN_RATE. Points past that limit are not used or charged.
BUYDOWN_STEP = 0.375
BUYDOWN_MIN_RATE = 7.115

# Minimum origination fee (Rod): set per deal; left empty, the standard for the deal type is used.
MIN_FEE_DIRECT = 3500
MIN_FEE_BROKERED = 2500
DEAL_TYPES = ["Direct", "Brokered"]


def _fee_rows():
    """Deal Type and the optional Minimum Fee box (inputs) plus the minimum actually used."""
    return [
        inp("deal_type", "Deal Type", "select", default="Direct", list="deal_type",
            help="Brokered or direct borrower transaction"),
        inp("min_fee_in", "Minimum Fee", "currency",
            note=f'=IF(deal_type="Brokered","Leave empty for the brokered standard: ${MIN_FEE_BROKERED:,}",'
                 f'"Leave empty for the direct standard: ${MIN_FEE_DIRECT:,}")'),
    ]


MIN_FEE_FORMULA = f'=IF(ISNUMBER(min_fee_in),min_fee_in,IF(deal_type="Brokered",{MIN_FEE_BROKERED},{MIN_FEE_DIRECT}))'


def _dscr(*, key, name, refi, prepay, min_fee, processing_fee, sheet2_title, ts_title,
          term_text, created_by, amortization_options, amortization_label, sample, rate_buydown=True,
          fee_options=True):
    loan_base = "as_is_value" if refi else "purchase_price"
    rate = "note_rate" if rate_buydown else "interest_rate"  # the rate the payments use
    max_pts = f"MAX(0,ROUND((interest_rate-{BUYDOWN_MIN_RATE})/{BUYDOWN_STEP},6))"
    over = f"AND(buydown_points>0,interest_rate>0,buydown_points>{max_pts})"  # no note before a rate is typed
    if fee_options:
        # The Excel sample used this calculator's old fixed minimum: keep it so the sample still matches.
        sample = {**sample, "inputs": {"min_fee_in": min_fee, **sample["inputs"]}}
        min_fee = "min_fee"  # from the Deal Type / Minimum Fee boxes instead of a fixed amount
    fee_if = f"IF(orig_points*loan_amount/100<{min_fee}, {min_fee}, loan_amount*orig_points/100)"

    calc = [
        sec("Borrower & Property"),
        inp("property_address", "Property Address"),
        inp("borrower", "Borrower"),
        inp("fico", "FICO", "number"),
        inp("ltv", "LTV", "percent"),
    ]
    if refi:
        calc += [
            inp("as_is_value", "As-is Value", "currency"),
            inp("mortgage_balance", "Mortgage Balance", "currency"),
        ]
    else:
        calc += [
            inp("purchase_price", "Purchase Price", "currency"),
            fx("down_payment", "Down Payment", "=purchase_price-loan_amount", "currency"),
        ]
    calc += [
        sec("Fees"),
        inp("orig_points", "Origination Points", "number"),
        *(_fee_rows() if fee_options else []),
        *([fx("min_fee", "Minimum Fee used", MIN_FEE_FORMULA, "currency")] if fee_options else []),
        (fx("orig_fee", "Origination Fee", "=" + fee_if, "currency") if fee_options else
         fx("orig_fee", "Origination Fee", "=" + fee_if, "currency", note=f"Minimum ${min_fee:,}")),
    ]
    if prepay and not refi:
        calc.append(inp("prepay_pct", "Prepay Buydown Fee %", "percent", default=0.015))
    else:
        calc.append(inp("underwriting_fee", "Underwriting Fee", "currency"))
    calc += [
        inp("processing_fee", "Processing Fee", "currency", default=processing_fee),
        *([inp("broker_processing_fee", "Broker Processing Fee", "currency",
               note="not required; added on top of ours")] if fee_options else []),
        inp("broker_points", "Broker Points", "number"),
        fx("broker_fee", "Broker Fee", "=broker_points/100*loan_amount", "currency"),
        sec("Amount"),
        fx("loan_amount", "Loan Amount", f"={loan_base}*ltv", "currency"),
        inp("interest_rate", "Interest Rate", "number", help="Enter as a number, e.g. 6.5 for 6.5%"),
    ]
    if rate_buydown:
        calc += [
            inp("buydown_points", "Rate Buydown Points", "number", default=0,
                help=f"1 point = {BUYDOWN_STEP}% lower rate. Minimum rate {BUYDOWN_MIN_RATE}%."),
            fx("buydown_warning", f'=IF({over},"Note"," ")',
               f'=IF(NOT({over}),"",IF({max_pts}=0,"Minimum rate is {BUYDOWN_MIN_RATE}%, so this rate cannot be '
               f'bought down. No buydown fee is charged.","Minimum rate is {BUYDOWN_MIN_RATE}%. At this rate at most "'
               f'&ROUND({max_pts},4)&" points lower the rate; only those are charged."))',
               "text", style="warning"),
            fx("buydown_used", "Rate Buydown Points used", f"=MIN(MAX(buydown_points,0),{max_pts})", "number",
               hidden=True),
            fx("note_rate", '=IF(buydown_used>0,"Interest Rate after Buydown"," ")',
               f"=IF(buydown_used>0,MAX(interest_rate-buydown_used*{BUYDOWN_STEP},{BUYDOWN_MIN_RATE}),interest_rate)",
               "rate"),
            fx("buydown_fee", '=IF(buydown_used>0,"Rate Buydown Fee"," ")',
               "=ROUND(loan_amount*buydown_used/100,2)", "currency"),
        ]
    calc += [
        inp("amortization", amortization_label, "select", default="Fixed", list="amortization"),
        inp("loan_term", "Loan Term", "number", default=360, help="Months"),
        inp("io_term", "Interest Only Term", "number", default=0, list="io_term"),
        inp("monthly_taxes", "Monthly Taxes", "currency"),
        inp("monthly_insurance", "Monthly Insurance", "currency"),
        inp("monthly_hoa", "Monthly HOA, if applicable", "currency"),
        sec("Payment & DSCR"),
        fx("total_pitia", "Total PITIA",
           f'=IF(io_term=120," ",PMT({rate}/100/12,loan_term,loan_amount,0)*-1'
           "+SUM(monthly_taxes,monthly_insurance,monthly_hoa))", "currency"),
        fx("total_io_pitia", "Total IO PITIA",
           f'=IF(io_term=0," ",loan_amount*{rate}/12/100+SUM(monthly_taxes,monthly_insurance,monthly_hoa))',
           "currency"),
        fx("qualifying_payment", "Qualifying Payment", "=MAX(total_io_pitia,total_pitia)", "currency"),
        inp("rental_income", "Rental Income", "currency"),
        fx("dscr", "DSCR", "=rental_income/(qualifying_payment)", "decimal"),
    ]
    if prepay and refi:
        calc += [
            sec("Term Sheet Inputs"),
            inp("prepay_pct", "Prepay Buydown %", "percent", default=0.015,
                help="Typed directly on the Termsheet in the Excel file"),
        ]
    else:
        calc.append(sec("Term Sheet Inputs"))
    calc += [
        inp("term_text", "Term (shown on term sheet)", "text", default=term_text),
        inp("created_by", "Created by", "text", default=created_by),
    ]

    ts_min = f'=IF(orig_points*ts_loan_amount/100<{min_fee},"Minimum Fee",orig_points)'
    buydown_rows = [
        fx("ts_buydown_points", '=IF(buydown_used>0,"Rate Buydown Points"," ")', "=buydown_used", "number"),
        fx("ts_buydown_fee", '=IF(buydown_used>0,"Rate Buydown Fee"," ")', "=buydown_fee", "currency"),
    ] if rate_buydown else []
    buydown_add = "+ts_buydown_fee" if rate_buydown else ""
    buydown_sub = "-ts_buydown_fee" if rate_buydown else ""
    bpf = [fx("ts_broker_processing_fee", '=IF(broker_processing_fee>0,"Broker Processing Fee"," ")',
              "=broker_processing_fee", "currency")] if fee_options else []
    bpf_add = "+ts_broker_processing_fee" if fee_options else ""
    bpf_sub = "-ts_broker_processing_fee" if fee_options else ""
    doc = [
        fx("ts_property", "Property Address", "=property_address", "text"),
        fx("ts_guarantor", "Guarantor", "=borrower", "text"),
        fx("ts_fico", "FICO", "=fico", "number"),
        fx("ts_term", "Term", "=term_text", "text"),
        fx("ts_amortization", "Amortization", "=amortization", "text"),
    ]
    if refi:
        doc.append(fx("ts_as_is_value", "As-Is Value", "=as_is_value", "currency"))
    else:
        doc.append(fx("ts_purchase_price", "Purchase Price", "=purchase_price", "currency"))
    doc += [
        fx("ts_ltv", "LTV %", "=ltv", "percent"),
        fx("ts_dscr", "DSCR", "=dscr", "decimal"),
        fx("ts_loan_amount", "Total Loan Amount", "=loan_amount", "currency"),
    ]
    if refi:
        doc.append(fx("ts_mortgage_balance", "Mortgage Balance", "=mortgage_balance", "currency"))
    else:
        doc.append(fx("ts_down_payment", "Down Payment", "=down_payment", "currency"))
    doc += [
        fx("ts_interest_rate", "Interest Rate", f"={rate}", "rate"),
        fx("ts_rental_income", "Gross Rental Income", "=rental_income", "currency"),
        fx("ts_pi_payment", "Amortizing PI Payment", '=""', "currency"),
        fx("ts_taxes", "Monthly Taxes", "=monthly_taxes", "currency"),
        fx("ts_insurance", "Monthly Insurance", "=monthly_insurance", "currency"),
        fx("ts_hoa", "Monthly HOA", "=monthly_hoa", "currency"),
        fx("ts_pitia", "PITIA Monthly Payment", "=total_pitia", "currency"),
        fx("ts_orig_points", "Origination Points", ts_min, "number"),
        fx("ts_orig_fee", "Origination Fee", "=orig_fee", "currency"),
    ]
    if not refi:
        net = f"(ts_loan_amount-ts_orig_fee-ts_broker_fee-ts_processing_fee-ts_down_payment{bpf_sub}{buydown_sub})"
        note = f'=IF({net}>0, "Minus Tax, Title, and Daily Interest to End of Month","Plus Tax, Title, and Daily Interest to End of Month")'
        if prepay:
            doc += [
                fx("ts_prepay_pct", "Prepay Buydown Fee %", "=prepay_pct", "percent2"),
                fx("ts_prepay_fee", "Prepay Buydown Fee", "=ts_loan_amount*ts_prepay_pct", "currency"),
                fx("ts_processing_fee", "Processing Fee", "=processing_fee", "currency"),
                fx("ts_broker_points", "Broker Points", "=broker_points", "number"),
                fx("ts_broker_fee", "Broker Fee", "=broker_fee", "currency"),
                *bpf,
                *buydown_rows,
                fx("ts_cash", "Cash to Close",
                   "=ts_down_payment+ts_orig_fee+ts_prepay_fee+ts_processing_fee+ts_broker_fee" + bpf_add + buydown_add,
                   "currency", note=note, style="total"),
            ]
        else:
            doc += [
                fx("ts_underwriting_fee", "Underwriting Fee", "=underwriting_fee", "currency"),
                fx("ts_processing_fee", "Processing Fee", "=processing_fee", "currency"),
                fx("ts_broker_points", "Broker Points", "=broker_points", "number"),
                fx("ts_broker_fee", "Broker Fee", "=broker_fee", "currency"),
                *bpf,
                *buydown_rows,
                fx("ts_cash", "Cash to Close",
                   "=ts_down_payment+ts_orig_fee+ts_underwriting_fee+ts_processing_fee+ts_broker_fee" + bpf_add + buydown_add,
                   "currency", note=note, style="total"),
            ]
    else:
        base = "ts_loan_amount-ts_orig_fee-ts_broker_fee-ts_processing_fee-ts_mortgage_balance" + bpf_sub
        if prepay:
            doc += [
                fx("ts_prepay_pct", "Prepay Buydown %", "=prepay_pct", "percent2"),
                fx("ts_processing_fee", "Processing Fee", "=processing_fee", "currency"),
                fx("ts_broker_points", "Broker Points", "=broker_points", "number"),
                fx("ts_broker_fee", "Broker Fee", "=broker_fee", "currency"),
                *bpf,
                fx("ts_prepay_fee", "Prepay Buydown $", "=ts_loan_amount*ts_prepay_pct", "currency"),
            ]
            extra = "ts_prepay_fee"
        else:
            doc += [
                fx("ts_underwriting_fee", "Underwriting Fee", "=underwriting_fee", "currency"),
                fx("ts_processing_fee", "Processing Fee", "=processing_fee", "currency"),
                fx("ts_broker_points", "Broker Points", "=broker_points", "number"),
                fx("ts_broker_fee", "Broker Fee", "=broker_fee", "currency"),
                *bpf,
                fx("ts_reserves", "Reserves Required", '=""', "currency"),
            ]
            extra = "ts_underwriting_fee"
        doc += buydown_rows
        # Excel decides Cash to Borrower / Cash to Close before the underwriting or prepay fee. With a rate
        # buydown the fee can flip the sign, so then the label and note follow the amount actually shown.
        test = f"({base})"
        if rate_buydown:
            extra += "-ts_buydown_fee"
            test = f"IF(buydown_used>0,{base}-{extra},{base})"
        label = f'=IF({test}>0, "Cash to Borrower","Cash to Close")'
        note = f'=IF({test}>0, "Minus Tax, Title, and Daily Interest to End of Month","Plus Tax, Title, and Daily Interest to End of Month")'
        doc.append(fx("ts_cash", label,
                      f"=IF({base}-{extra}>0,{base}-{extra}, -1*({base}-{extra}))",
                      "currency", note=note, style="total"))
    doc += [
        fx("ts_disclaimer", "", f'="{DISCLAIMER}"', "text", style="disclaimer"),
        fx("ts_created_by", "Created by:", "=created_by", "text", style="signature"),
        fx("ts_for", "For:", "=ts_guarantor", "text", style="signature"),
        fx("ts_date", "Date:", "=TODAY()", "date", style="signature"),
    ]

    return {
        "key": key,
        "name": name,
        "family": "DSCR",
        "description": ("DSCR refinance" if refi else "DSCR purchase") + (" with prepay buydown" if prepay else ""),
        "source_file": sample["file"],
        "config": {
            "steps": [
                {"key": "sheet2", "title": "Sheet2", "subtitle": "Calculator", "heading": sheet2_title, "rows": calc},
                {"key": "termsheet", "title": "Termsheet", "subtitle": "Term sheet", "kind": "document",
                 "heading": ts_title, "rows": doc},
            ],
            "lists": {
                "amortization": {"label": "Fixed or ARM", "options": amortization_options},
                "io_term": {"label": "Interest Only Term", "options": [120, 0]},
                **({"deal_type": {"label": "Deal Type", "options": DEAL_TYPES}} if fee_options else {}),
            },
            "tables": {},
            "constants": {},
        },
        "sample": sample,
    }


def dscr_products(rate_buydown=True, fee_options=True):
    """rate_buydown=False gives the formulas as they were before the rate buydown (termsheet_rate_buydown);
    fee_options=False as they were before the per-deal fees (termsheet_fee_options)."""
    return [
        _dscr(
            rate_buydown=rate_buydown, fee_options=fee_options,
            key="dscr_purchase", name="DSCR – Purchase", refi=False, prepay=False,
            min_fee=1000, processing_fee=1995,
            sheet2_title="FLIP FUNDING DSCR CALCULATOR - Purchase",
            ts_title="FLIP FUNDING DSCR CALCULATOR - PURCHASE",
            term_text="30-Year (5-Year Prepay)", created_by="Leoma Gonzalez",
            amortization_options=["Fixed", "ARM"], amortization_label="Fixed or ARM",
            sample={
                "file": "DSCR-Purchase.xlsx",
                "inputs": {"fico": 800, "ltv": 0.8, "purchase_price": 150000, "orig_points": 1,
                           "processing_fee": 1995, "broker_points": 2, "interest_rate": 6.5,
                           "amortization": "Fixed", "loan_term": 360, "io_term": 0, "monthly_taxes": 98.92,
                           "monthly_insurance": 91.67, "monthly_hoa": 0, "rental_income": 1400},
                "expected": {"loan_amount": 120000, "down_payment": 30000, "orig_fee": 1200, "broker_fee": 2400,
                             "total_pitia": 949.0716282, "qualifying_payment": 949.0716282, "dscr": 1.475125753,
                             "ts_orig_points": 1, "ts_cash": 35595},
            },
        ),
        _dscr(
            rate_buydown=rate_buydown, fee_options=fee_options,
            key="dscr_purchase_prepay", name="DSCR – Purchase (Prepay Buydown)", refi=False, prepay=True,
            min_fee=3500, processing_fee=2995,
            sheet2_title="FLIP FUNDING DSCR CALCULATOR - Purchase",
            ts_title="FLIP FUNDING DSCR CALCULATOR - PURCHASE",
            term_text="30-Year (1-Year Prepay)", created_by="Sheila Masalde",
            amortization_options=["Fixed", "5 year I/O"], amortization_label="Fixed or 5 year I/O",
            sample={
                "file": "Purchase - Prepay Buydown DSCR CALCULATOR.xlsx",
                "inputs": {"property_address": "4051 W 13 Mile Rd, Royal Oak, MI 48073", "fico": 670, "ltv": 0.7,
                           "purchase_price": 600000, "orig_points": 2, "prepay_pct": 0.015, "processing_fee": 2995,
                           "broker_points": 2, "interest_rate": 12.24, "amortization": "Fixed", "loan_term": 360,
                           "io_term": 0, "monthly_taxes": 583.33, "monthly_insurance": 316.67, "rental_income": 10000},
                "expected": {"loan_amount": 420000, "down_payment": 180000, "orig_fee": 8400, "broker_fee": 8400,
                             "total_pitia": 5297.918989, "dscr": 1.887533581, "ts_prepay_fee": 6300,
                             "ts_cash": 206095},
            },
        ),
        _dscr(
            rate_buydown=rate_buydown, fee_options=fee_options,
            key="dscr_refi", name="DSCR – Refinance", refi=True, prepay=False,
            min_fee=2500, processing_fee=1995,
            sheet2_title="FLIP FUNDING DSCR CALCULATOR - Refinance",
            ts_title="FLIP FUNDING LLC - Cashout - Refinance",
            term_text="30-Year (5-Year Prepay)", created_by="Leoma Gonzalez",
            amortization_options=["Fixed", "ARM"], amortization_label="Fixed or ARM",
            sample={
                "file": "Refi - DSCR.xlsx",
                "inputs": {"property_address": "2722 W Girard Ave, Philadelphia, PA 19130", "borrower": "Troy Hartsfield",
                           "fico": 650, "ltv": 0.75, "as_is_value": 700000, "mortgage_balance": 500000,
                           "orig_points": 2.5, "processing_fee": 1995, "interest_rate": 9.125, "amortization": "Fixed",
                           "loan_term": 360, "io_term": 0, "monthly_taxes": 500, "monthly_insurance": 115,
                           "monthly_hoa": 0, "rental_income": 7500},
                "expected": {"loan_amount": 525000, "orig_fee": 13125, "broker_fee": 0, "total_pitia": 4886.573183,
                             "dscr": 1.534817902, "ts_cash": 9880},
                "expected_labels": {"ts_cash": "Cash to Borrower"},
            },
        ),
        _dscr(
            rate_buydown=rate_buydown, fee_options=fee_options,
            key="dscr_refi_prepay", name="DSCR – Refinance (Prepay Buydown)", refi=True, prepay=True,
            min_fee=3500, processing_fee=1995,
            sheet2_title="FLIP FUNDING DSCR CALCULATOR - Refinance",
            ts_title="FLIP FUNDING LLC - Cashout - Refinance",
            term_text="30-Year (1-Year Prepay)", created_by="Leoma Gonzales",
            amortization_options=["Fixed", "ARM"], amortization_label="Fixed or ARM",
            sample={
                "file": "Refinance - Prepay Buy Down DSCR.xlsx",
                "inputs": {"property_address": "2002 Purdue Dr, Glenn Heights, TX 75154", "fico": 611, "ltv": 0.6,
                           "as_is_value": 300000, "mortgage_balance": 201605, "orig_points": 2, "processing_fee": 1995,
                           "broker_points": 1, "interest_rate": 10.865, "amortization": "Fixed", "loan_term": 360,
                           "io_term": 0, "monthly_taxes": 486.75, "monthly_insurance": 83.33, "monthly_hoa": 0,
                           "rental_income": 2576, "prepay_pct": 0.015},
                "expected": {"loan_amount": 180000, "orig_fee": 3600, "broker_fee": 1800, "total_pitia": 2265.925748,
                             "dscr": 1.136842194, "ts_prepay_fee": 2700, "ts_cash": 31700},
                "expected_labels": {"ts_cash": "Cash to Close"},
            },
        ),
    ]


# ====================================================================== Bridge

ACQ = '"Acquisition Bridge"'
ACQ_R = '"Acquisition with Rehab"'
REFI = '"Refinance Bridge"'
REFI_R = '"Refinance with Rehab"'
NEWCON = '"New Construction"'
RES = '"Residential"'
MF = '"MultiFamily/Mixed Use"'


def _lt(t):
    return f"loan_type={t}"


def _lt_nc():
    # The Excel's "New Construction" dropdown cell (ENTRY!F9) is =if(C4=G5,"New Construction",""), i.e. blank
    # unless the asset is Residential. Formulas that compare with that cell (not the literal text) use this.
    return "loan_type=newcon_option"


def _row_of(table_row_for_mf_refi):
    """Matrix row for the loan type + asset type, exactly as the CALC IFS chains pick it."""
    pairs = [
        (RES, ACQ, "FF Acq"), (RES, ACQ_R, "FF Acq + Rehab"), (RES, REFI, "FF Refi"),
        (RES, REFI_R, "FF Refi + Rehab"), (RES, NEWCON, "FF New Con"),
        (MF, ACQ, "FF MF Acq"), (MF, ACQ_R, "FF MF Acq + Rehab"), (MF, REFI, table_row_for_mf_refi),
        (MF, REFI_R, "FF MF Refi + Rehab"),
    ]
    parts = [f'AND(asset_type={a},loan_type={t}),"{r}"' for a, t, r in pairs]
    return "=IFS(" + ", ".join(parts) + ")"


def _t(row, col):
    return f'TABLE("loan_matrix",{row},"{col}")'


def _tier(row, value_prefix, value_cols=("4", "3", "2", "1"), exp_cols=("4", "3", "2", "1")):
    parts = [f"experience>={_t(row, 'exp' + e)},{_t(row, value_prefix + v)}" for e, v in zip(exp_cols, value_cols)]
    return "IFS(" + ", ".join(parts) + ")"


def _bridge(*, key, name, ltv_mode, matrix, loan_types, asset_types, sample, ltc_override=True, fee_options=True):
    # Per-deal fees: minimum origination fee from Deal Type / Minimum Fee; the processing fee is typed;
    # a broker's own processing fee is added on top. Off = the fixed Excel amounts.
    min_fee = "min_fee" if fee_options else "2500"
    bpf = "+broker_processing_fee" if fee_options else ""
    if fee_options:  # the Excel samples used the old $2,500 minimum
        sample = {**sample, "inputs": {"min_fee_in": 2500, **sample["inputs"]}}
    # The Non Dutch LTC tool takes the LTC from the Loan Matrix; the analyst may type their own instead.
    ltc_override = ltc_override and not ltv_mode
    # Typed LTC (empty = Loan Matrix), with the matrix value as its note and a red note when above it.
    matrix_pct = 'ROUND(matrix_ltc*100,2)&"%"'
    above = "AND(ltc_override>0,ISNUMBER(matrix_ltc),ROUND(ltc_override,6)>ROUND(matrix_ltc,6))"
    ltc_rows = [
        inp("ltc_override", "LTC", "percent",
            note=f'=IFERROR(IF(ltc_override>0,"Loan Matrix: "&{matrix_pct},"Leave empty to use the Loan Matrix: "&{matrix_pct}),'
                 f'"Leave empty to use the Loan Matrix")'),
        fx("ltc_warning", f'=IF({above},"Note"," ")',
           f'=IF({above},"Above the Loan Matrix LTC of "&{matrix_pct}&" for this loan type and EXP. Your LTC is used.","")',
           "text", style="warning"),
    ]
    title_ifs = (
        f'=IFS({_lt(ACQ)},"ESTIMATE OF COSTS: ACQUISITION BRIDGE", {_lt(ACQ_R)},"ESTIMATE OF COSTS: FIX N FLIP", '
        f'{_lt(REFI)},"ESTIMATE OF COSTS: REFINANCE BRIDGE", {_lt(REFI_R)},"ESTIMATE OF COSTS: REFI N REHAB", '
        f'{_lt(NEWCON)},"ESTIMATE OF COSTS: NEW CONSTRUCTION")'
    )
    entry = [
        sec("Loan"),
        inp("loan_type", "Loan Type", "select", default="Acquisition with Rehab", list="loan_type"),
        inp("asset_type", "Asset Type", "select", default="Residential", list="asset_type"),
        fx("newcon_option", "New Construction option (ENTRY!F9: blank unless Residential)",
           f'=IF(asset_type={RES},"New Construction","")', "text", hidden=True),
        # In the Excel, "New Construction" disappears from the Loan Type list unless the asset is Residential.
        fx("combo_warning", f'=IF(AND({_lt(NEWCON)},asset_type<>{RES}),"Note"," ")',
           f'=IF(AND({_lt(NEWCON)},asset_type<>{RES}),"New Construction is only available for Residential","")',
           "text", style="warning"),
        inp("state", "State", "text", help="2-letter state code, e.g. OH"),
        inp("fico", "FICO", "number"),
        inp("experience", "EXP", "number", default=0, help="Number of completed projects"),
        *(ltc_rows if ltc_override else []),
        inp("purchase_price", f"=IF(OR({_lt(ACQ)},{_lt(ACQ_R)},{_lt_nc()}),\"Purchase Price\",\" \")", "currency",
            note=f'=IF({_lt_nc()},"only if purchasing land","")'),
        inp("as_is_value", f'=IF({_lt_nc()},"Land Value","As-Is Value")', "currency",
            note=f'=IF({_lt_nc()},"if land owned","")'),
        inp("rehab_budget", f'=IF(OR({_lt(ACQ_R)},{_lt(REFI_R)}),"Rehab Budget",IF({_lt_nc()},"Construction Budget"," "))',
            "currency"),
        inp("arv", f'=IF(OR({_lt(ACQ_R)},{_lt(REFI_R)},{_lt_nc()}),"ARV"," ")', "currency"),
        inp("interest_rate", "Interest Rate", "percent"),
        inp("orig_points", "Origination Points", "number"),
        *(_fee_rows() if fee_options else []),
        *([inp("processing_fee_in", "Processing Fee", "currency", default=1995)] if fee_options else []),
        inp("broker_points", "Broker Points", "number", note="not required"),
        *([inp("broker_processing_fee", "Broker Processing Fee", "currency",
               note="not required; added on top of ours")] if fee_options else []),
        inp("emd_or_mortgage", f'=IF(OR({_lt(ACQ)},{_lt(ACQ_R)}),"Earnest Money Deposit","Mortgage Balance")', "currency",
            note="not required"),
        inp("borrower_liquidity", f'=IF(AND(OR({_lt(ACQ_R)},{_lt(REFI_R)}),asset_type="Residential"),"Borrower Liquidity"," ")',
            "currency", note="not required"),
    ]
    if ltv_mode:
        entry.append(inp("ltv", "LTV", "percent"))
    checks = ["chk_fico", "chk_exp", "chk_state", "chk_loan_to_arv", "chk_rehab_max", "chk_min_max", "chk_profitable"]
    all_ok = "AND(" + ",".join(f'{c}="QUALIFIES"' for c in checks) + ")"
    entry += [
        fx("available_programs", "Available Programs", f'=IF(ISERROR({all_ok}),"",IF({all_ok}=TRUE,"FF",""))',
           "text", style="highlight"),
        sec("Term Sheet Details"),
        inp("property_address", "Property Address"),
        inp("entity", "Entity"),
        inp("guarantor", "Guarantor"),
        inp("prepared_by", "By", default="Leoma Gonzalez"),
        inp("prepared_for", "For", default="Term Sheet"),
        inp("program", "Program", "select", default="FF", list="program"),
        inp("estimate", "Estimate", "checkbox", default=True,
            help="For an estimate of costs, tick Estimate. For final loan terms, leave it unticked."),
    ]

    if ltv_mode:
        ltc_formula = "=ltv"
        total_formula = "=loan_applied+rehab_escrow"
        applied_formula = "=purchase_price*ltc_pct"
        down_formula = "=purchase_price*(rehab_funded_pct-ltc_pct)"
    else:
        tiers = ", ".join(
            "experience>=" + _t("ltc_row", "exp" + n) + "," + _t("ltc_row", "ltc" + n) for n in "4321"
        )
        ltc_formula = "=IFS(" + tiers + ", TRUE, 0)/100"
        total_formula = (
            f"=IFS(OR({_lt(ACQ)},{_lt(REFI)}),loan_applied, {_lt(ACQ_R)},ltc_pct*(purchase_price+rehab_budget), "
            f"{_lt(REFI_R)},ltc_pct*(as_is_value+rehab_budget), {_lt_nc()},ltc_pct*(purchase_price+rehab_budget))"
        )
        applied_formula = (
            f"=IFS({_lt(ACQ)},purchase_price*ltc_pct, {_lt(REFI)},as_is_value*ltc_pct, "
            f"OR({_lt(ACQ_R)},{_lt_nc()}),(total_loan-rehab_escrow), {_lt(REFI_R)},(total_loan-rehab_escrow))"
        )
        down_formula = (
            f"=IFS({_lt(ACQ)},purchase_price-loan_applied, {_lt(REFI)},MAX(0,mortgage_balance-loan_applied), "
            f"OR({_lt(ACQ_R)},{_lt_nc()}),(purchase_price+rehab_budget)-(ltc_pct*(purchase_price+rehab_budget)), "
            f"{_lt(REFI_R)},MAX(0,(mortgage_balance-(purchase_price+rehab_budget)-(ltc_pct*(purchase_price+rehab_budget)))))"
        )

    rehab_row = (
        f'=IFS(AND(asset_type={RES},{_lt(ACQ_R)}),"FF Acq + Rehab", AND(asset_type={RES},{_lt(REFI_R)}),"FF Refi + Rehab", '
        f'AND(asset_type={RES},{_lt(NEWCON)}),"FF New Con", AND(asset_type={MF},{_lt(ACQ_R)}),"FF MF Acq + Rehab", '
        f'AND(asset_type={MF},{_lt(REFI_R)}),"FF MF Refi + Rehab")'
    )
    # LTARV limit: the Excel tiers are EXP4->LTARV4, EXP3->LTARV3, EXP1->LTARV2, EXP1->LTARV1 (EXP2 is never used).
    ltarv = "=" + _tier("rehab_row", "ltarv", exp_cols=("4", "3", "1", "1")) + "/100"
    # Loan-to-ARV check compares the loan-to-ARV ratio with the LTC/V tier values, as in the Excel.
    lta_check = (
        f'=IF(OR({_lt(ACQ)},{_lt(REFI)}),"QUALIFIES", IFS('
        + ", ".join(
            f'experience>={_t("rehab_row", "exp" + n)},IF(loan_to_arv>{_t("rehab_row", "ltc" + n)},"DQ","QUALIFIES")'
            for n in "4321"
        )
        + "))"
    )
    # REHAB MAX check: same as loan-to-ARV in the Excel, except its 3rd tier; for "FF Refi + Rehab" and
    # "FF MF Acq + Rehab" the Excel compares experience with the LTC/V 2 value instead of EXP 1.
    third = f'IF(OR(rehab_row="FF Refi + Rehab",rehab_row="FF MF Acq + Rehab"),{_t("rehab_row", "ltc2")},{_t("rehab_row", "exp1")})'
    rehab_check = (
        f'=IF(OR({_lt(ACQ)},{_lt(REFI)}),"QUALIFIES", IFS('
        f'experience>={_t("rehab_row", "exp4")},IF(loan_to_arv>{_t("rehab_row", "ltc4")},"DQ","QUALIFIES"), '
        f'experience>={_t("rehab_row", "exp3")},IF(loan_to_arv>{_t("rehab_row", "ltc3")},"DQ","QUALIFIES"), '
        f'experience>={third},IF(loan_to_arv>{_t("rehab_row", "ltc2")},"DQ","QUALIFIES"), '
        f'experience>={_t("rehab_row", "exp1")},IF(loan_to_arv>{_t("rehab_row", "ltc1")},"DQ","QUALIFIES")))'
    )
    exp_check = (
        f'=IF(AND(asset_type={RES},{_lt(ACQ)}), IF(experience>={_t("program_row", "exp1")},"QUALIFIES","DQ"), '
        f'IF(fico>={_t("program_row", "exp1")},"QUALIFIES","DQ"))'
    )

    calc = [
        sec("Matrix lookup"),
        fx("program_row", "Matrix row (checks)", _row_of("FF MF Refi"), "text", hidden=True),
        fx("ltc_row", "Matrix row (LTC/V)", _row_of("FF MF C/O Refi"), "text", hidden=True),
        fx("rehab_row", "Matrix row (rehab)", rehab_row, "text", hidden=True),
        sec("FF"),
        *([fx("matrix_ltc", "LTC/V % (Loan Matrix)", ltc_formula, "percent")] if ltc_override else []),
        fx("ltc_pct", "LTC/V %", "=IF(ltc_override>0,ltc_override,matrix_ltc)" if ltc_override else ltc_formula, "percent"),
        fx("rehab_funded_pct", "Rehab Funded %", "=100%", "percent"),
        fx("ltarv_limit", "LTARV Limit", ltarv, "percent"),
        fx("interest_payment", "Interest Payment", "=interest_rate*loan_applied/12", "currency"),
        fx("interest_reserves", "Interest Reserves", '=""', "currency"),
        fx("total_loan", "Total Loan Amount", total_formula, "currency"),
        fx("loan_applied",
           '=IF(ISNUMBER(SEARCH("Refinance",loan_type)),"Loan Applied to Refinance","Loan Applied To Purchase")',
           applied_formula, "currency"),
        fx("rehab_escrow", "Rehab Escrow", "=rehab_budget", "currency"),
        fx("loan_to_arv", "Loan To ARV", "=total_loan/arv", "percent"),
        fx("down_payment", "Borrower Down Payment", down_formula, "currency"),
        fx("mortgage_balance", "Mortgage Balance",
           f"=IFS({_lt(ACQ)},0, {_lt(ACQ_R)},0, {_lt(REFI)},emd_or_mortgage, {_lt(REFI_R)},emd_or_mortgage, {_lt(NEWCON)},emd_or_mortgage)",
           "currency"),
        *([fx("min_fee", "Minimum Fee used", MIN_FEE_FORMULA, "currency")] if fee_options else []),
        fx("orig_fee", "Origination Fee", f"=MAX(orig_points*total_loan/100,{min_fee})", "currency"),
        fx("processing_fee", "Processing Fee", "=processing_fee_in" if fee_options else "=1995", "currency"),
        fx("broker_fee", "Broker Fee", "=broker_points*total_loan/100", "currency"),
        fx("emd", "Earnest Money Deposit",
           f"=IFS({_lt(REFI)},0, {_lt(REFI_R)},0, {_lt(ACQ)},emd_or_mortgage, {_lt(ACQ_R)},emd_or_mortgage, {_lt(NEWCON)},0)",
           "currency"),
        fx("cash_to_close", '=IF(cash_to_close>0,"Cash Required to Close","Cash to Borrower")',
           f"=IFS({_lt(ACQ)},purchase_price-total_loan-emd+orig_fee+processing_fee+broker_fee{bpf}+interest_reserves, "
           f"{_lt(ACQ_R)},down_payment+orig_fee+processing_fee+broker_fee{bpf}-emd+interest_reserves, "
           f"{_lt(REFI)},mortgage_balance-total_loan+orig_fee+processing_fee+broker_fee{bpf}+interest_reserves, "
           f"{_lt(REFI_R)},mortgage_balance+orig_fee+processing_fee+broker_fee{bpf}-loan_applied, "
           f"{_lt(NEWCON)},down_payment+orig_fee+processing_fee+broker_fee{bpf}-emd+mortgage_balance-as_is_value)",
           "currency", style="total"),
        sec("Qualification"),
        fx("chk_fico", "FICO", f'=IF(fico>={_t("program_row", "fico_min")},"QUALIFIES","DQ")', "status"),
        fx("chk_exp", "EXP", exp_check, "status"),
        # As in the Excel's IFS: no matrix row for the loan / asset type -> #N/A (ISNUMBER alone would hide it).
        fx("chk_state", "STATE",
           f'=IF(ISERROR(program_row),program_row,IF(ISNUMBER(SEARCH(state,{_t("program_row", "excluded_states")})),"DQ","QUALIFIES"))',
           "status"),
        fx("chk_loan_to_arv", "LOAN TO ARV", lta_check, "status"),
        fx("chk_rehab_max", "REHAB MAX", rehab_check, "status"),
        fx("chk_min_max", "MIN MAX",
           f'=IF(AND(total_loan>={_t("program_row", "min_loan")},total_loan<={_t("program_row", "max_loan")}),"QUALIFIES","DQ")',
           "status"),
        fx("chk_profitable", "PROFITABLE", '="QUALIFIES"', "status"),
    ]

    cash_label = '=IF(cash_to_close>0, "Cash to Close", "Cash to Borrower")'
    term = [
        fx("t_property", "Property Address", "=property_address", "text"),
        fx("t_entity", "Entity", "=entity", "text"),
        fx("t_guarantor", "Guarantor", "=guarantor", "text"),
        fx("t_fico", "FICO", "=fico", "number"),
        fx("t_term", "Term", '=IF(program="RESCAP", "9 Months", "12 Months")', "text"),
        fx("t_purchase_price", "Purchase Price", "=purchase_price", "currency"),
        fx("t_as_is_value", f'=IF({_lt_nc()},"Land Value","As-Is Value")', "=as_is_value", "currency",
           note="If land already owned"),
        fx("t_rehab_budget",
           f'=IF(OR({_lt(ACQ_R)},{_lt(REFI_R)}),"Rehab Budget",IF({_lt_nc()},"Construction Budget"," "))',
           "=rehab_budget", "currency"),
        fx("t_arv", "ARV", "=arv", "currency"),
        fx("t_ltc", "LTV %" if ltv_mode else "LTC %", "=ltc_pct", "percent"),
        fx("t_funded_pct",
           '=IF(ISNUMBER(SEARCH("Refinance",loan_type)),"Refinance Funded %","Purchase Funded %")',
           "=t_loan_applied/t_as_is_value", "percent"),
        fx("t_rehab_funded", "Rehab Funded %", "=100%", "percent"),
        fx("t_arv_limit", "ARV Limit %", "=ltarv_limit", "percent"),
        fx("t_interest_rate", "Interest Rate", "=interest_rate", "percent"),
        fx("t_interest_payment", "Interest Payment", "=interest_payment", "currency",
           note="Interest payments adjust based on rehab funds disbursed"),
        fx("t_prepay", "Prepayment Penalty", "None", "text", note="Monthly, Interest-Only Payment"),
        fx("t_total_loan", "Total Loan Amount", "=total_loan", "currency"),
        fx("t_loan_applied",
           '=IF(ISNUMBER(SEARCH("Refinance",loan_type)),"Loan Applied to Refinance","Loan Applied To Purchase")',
           "=loan_applied", "currency", note="Funded at Closing"),
        fx("t_rehab_escrow", f'=IF({_lt_nc()},"Construction Escrow","Rehab Escrow")', "=rehab_escrow", "currency",
           note="Held in Escrow"),
        fx("t_loan_to_arv", "Loan To ARV %", "=t_total_loan/t_arv", "percent"),
        fx("t_down_payment", "Borrower Down Payment", "=down_payment", "currency"),
        fx("t_orig_points", "Origination Points", f'=IF(orig_points*t_total_loan/100<{min_fee},"Minimum Fee",orig_points)',
           "number"),
        fx("t_orig_fee", "Origination Fee", f"=MAX({min_fee},orig_points*t_total_loan/100)", "currency"),
        fx("t_processing_fee", "Processing Fee", "=processing_fee" if fee_options else "=1995", "currency"),
        fx("t_broker_points", "Broker Points", "=broker_points", "number"),
        fx("t_broker_fee", "Broker Fee", "=t_broker_points*t_total_loan/100", "currency"),
        *([fx("t_broker_processing_fee", '=IF(broker_processing_fee>0,"Broker Processing Fee"," ")',
              "=broker_processing_fee", "currency")] if fee_options else []),
        fx("t_emd_or_mortgage", f'=IF(OR({_lt(ACQ)},{_lt(ACQ_R)}),"Earnest Money Deposit","Mortgage Balance")',
           "=emd_or_mortgage", "currency"),
        fx("t_cash", cash_label, "=IF(cash_to_close>0,cash_to_close,cash_to_close*-1)", "currency",
           note='=IF(cash_to_close>0, "Plus Title, Tax, and Daily Interest to End Month", "Minus Title, Tax, and Daily Interest to End Month")',
           style="total"),
        fx("t_disclaimer", "", f'=IF(estimate=TRUE,"{DISCLAIMER}","")', "text", style="disclaimer"),
        fx("t_created_by", "Created By", "=prepared_by", "text", style="signature"),
        fx("t_for", "For", "=prepared_for", "text", style="signature"),
        fx("t_date", "Date", "=TODAY()", "date", style="signature"),
    ]

    return {
        "key": key,
        "name": name,
        "family": "Bridge",
        "description": "Fix & Flip only, LTV entered by hand" if ltv_mode else "Bridge pricing, LTC from the loan matrix by experience",
        "source_file": sample["file"],
        "config": {
            "steps": [
                {"key": "entry", "title": "ENTRY", "subtitle": "Deal entry", "rows": entry},
                {"key": "calc", "title": "CALC", "subtitle": "Calculation & qualification", "rows": calc},
                {"key": "term", "title": "TERM", "subtitle": "Term sheet", "kind": "document", "heading": title_ifs,
                 "rows": term},
            ],
            "lists": {
                "loan_type": {"label": "Loan Type", "options": loan_types},
                "asset_type": {"label": "Asset Type", "options": asset_types},
                "program": {"label": "Program", "options": ["FF"]},
                **({"deal_type": {"label": "Deal Type", "options": DEAL_TYPES}} if fee_options else {}),
            },
            "tables": {
                "loan_matrix": {"label": "LOAN MATRIX", "columns": MATRIX_COLUMNS, "rows": matrix},
            },
            "constants": {},
        },
        "sample": sample,
    }


def bridge_products(ltc_override=True, fee_options=True):
    """ltc_override=False gives the formulas as they were before the typed LTC (termsheet_ltc_override);
    fee_options=False as they were before the per-deal fees (termsheet_fee_options)."""
    m = _matrices()
    return [
        _bridge(
            ltc_override=ltc_override, fee_options=fee_options,
            key="bridge_ltc", name="FF Bridge Pricing Tool (Non Dutch LTC)", ltv_mode=False, matrix=m["bridge_ltc"],
            loan_types=["Acquisition Bridge", "Acquisition with Rehab", "Refinance Bridge", "Refinance with Rehab",
                        "New Construction"],
            asset_types=["Residential", "MultiFamily/Mixed Use"],
            sample={
                "file": "Non Dutch LTC - FF BRIDGE PRICING TOOL - 22 June 2021 - V3.xlsx",
                "inputs": {"loan_type": "Acquisition with Rehab", "asset_type": "Residential", "state": "OH",
                           "fico": 731, "experience": 0, "purchase_price": 135000, "as_is_value": 135000,
                           "rehab_budget": 99000, "arv": 300000, "interest_rate": 0.105, "orig_points": 2.5,
                           "borrower_liquidity": 35000, "property_address": "2220 Gorman Ave, Waco, TX 76707",
                           "estimate": True},
                "expected": {"ltc_pct": 0.885, "ltarv_limit": 0.7, "interest_payment": 945.7875, "total_loan": 207090,
                             "loan_applied": 108090, "rehab_escrow": 99000, "loan_to_arv": 0.6903, "down_payment": 26910,
                             "orig_fee": 5177.25, "cash_to_close": 34082.25, "chk_fico": "QUALIFIES",
                             "chk_exp": "QUALIFIES", "chk_state": "QUALIFIES", "chk_loan_to_arv": "QUALIFIES",
                             "chk_rehab_max": "QUALIFIES", "chk_min_max": "QUALIFIES", "available_programs": "FF",
                             "t_funded_pct": 0.8006666667, "t_orig_points": 2.5, "t_orig_fee": 5177.25,
                             "t_cash": 34082.25},
                "expected_labels": {"t_cash": "Cash to Close", "t_loan_applied": "Loan Applied To Purchase"},
            },
        ),
        _bridge(
            fee_options=fee_options,
            key="bridge_ltv", name="LTV Pricer – Fix & Flip Only", ltv_mode=True, matrix=m["bridge_ltv"],
            loan_types=["Acquisition with Rehab"],
            asset_types=["Residential"],
            sample={
                "file": "LTV Pricer - Fix & Flip Only.xlsx",
                "inputs": {"loan_type": "Acquisition with Rehab", "asset_type": "Residential", "state": "WA",
                           "fico": 650, "experience": 0, "purchase_price": 500000, "as_is_value": 1000000,
                           "rehab_budget": 500000, "arv": 2600000, "interest_rate": 0.1125, "orig_points": 2.5,
                           "borrower_liquidity": 30000, "ltv": 0.8, "guarantor": "Troy Hartsfield",
                           "property_address": "1634 W Master St, Philadelphia, PA 19121", "estimate": True},
                "expected": {"ltc_pct": 0.8, "ltarv_limit": 0.7, "interest_payment": 3750, "total_loan": 900000,
                             "loan_applied": 400000, "loan_to_arv": 0.3461538462, "down_payment": 100000,
                             "orig_fee": 22500, "cash_to_close": 124495, "available_programs": "FF",
                             "t_funded_pct": 0.4, "t_cash": 124495},
            },
        ),
    ]


SOURCE_NOTES = [
    "Copied as-is from the Excel files, including these quirks to confirm with Rod:",
    "Bridge EXP check compares FICO (not experience) with the EXP 1 minimum, except Residential Acquisition Bridge.",
    "Bridge REHAB MAX check repeats the loan-to-ARV check; the matrix 'Rehab Max' column is unused.",
    "Bridge LTARV limit skips the EXP 2 tier (EXP 1 is checked twice).",
    "Bridge loan-to-ARV check compares a ratio (e.g. 0.69) with LTC/V tier numbers (e.g. 88.5).",
    "ResCap / AlphaFlow / Churchill columns in CALC were broken (#REF!) and are not rebuilt; only program FF.",
    "TERM shows 'If land already owned' next to As-Is Value for every loan type.",
    "DSCR Refi cash-to-borrower subtracts the Underwriting Fee; Refi Prepay label ignores the prepay fee.",
    "'Amortizing PI Payment' and 'Reserves Required' rows have no value in the Excel.",
]


def default_products():
    products = dscr_products() + bridge_products()
    for i, p in enumerate(products):
        p["sort"] = i
    return products
