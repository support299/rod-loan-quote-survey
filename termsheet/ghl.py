"""
Term sheet → GHL opportunity "Termsheet" folder.

FIELDS is the folder's field list (what `termsheet_ghl_fields --apply` creates when missing).
ROWS maps each term sheet row key to the GHL field it fills. A row whose label changes with the
loan type (Cash to Close / Cash to Borrower, As-Is Value / Land Value, ...) picks the field by its
calculated label. Sending writes every field in FIELDS: the ones this term sheet does not fill are
cleared, so GHL always shows exactly the last term sheet sent.
"""
import re

import requests

from documents.ghl_service import GHL_OPPORTUNITIES_BASE, _auth_headers, list_location_custom_fields

CUSTOM_FIELDS_V2 = "https://services.leadconnectorhq.com/custom-fields/object-key/opportunity"
FOLDER_NAMES = ("termsheet", "term sheet")

TEXT, MONEY, NUMBER, DATE = "TEXT", "MONETORY", "NUMERICAL", "DATE"  # GHL's own spelling of MONETORY

# (GHL field name, type used when creating it). The first 24 already exist in GHL.
FIELDS = [
    ("Property Address", TEXT),
    ("Guarantor", TEXT),
    ("FICO", TEXT),
    ("Term", TEXT),
    ("Amortization", TEXT),
    ("Purchase Price", TEXT),
    ("LTV %", TEXT),
    ("DSCR", TEXT),
    ("Total Loan Amount", MONEY),
    ("Down Payment", MONEY),
    ("Interest Rate", TEXT),
    ("Gross Rental Income", MONEY),
    ("Amortizing PI Payment", TEXT),
    ("Monthly Taxes", MONEY),
    ("Monthly Insurance", MONEY),
    ("Monthly HOA", MONEY),
    ("PITIA Monthly Payment", MONEY),
    ("Origination Points", NUMBER),
    ("Origination Fee", MONEY),
    ("Underwriting Fee", MONEY),
    ("Processing Fee", MONEY),
    ("Broker Points", MONEY),
    ("Broker Fee", MONEY),
    ("Cash to Close", MONEY),
    # New fields
    ("Loan Program", TEXT),
    ("Entity", TEXT),
    ("As-Is Value", MONEY),
    ("Land Value", MONEY),
    ("Mortgage Balance", MONEY),
    ("Earnest Money Deposit", MONEY),
    ("ARV", MONEY),
    ("Rehab / Construction Budget", MONEY),
    ("LTC %", TEXT),
    ("Purchase / Refinance Funded %", TEXT),
    ("Rehab Funded %", TEXT),
    ("ARV Limit %", TEXT),
    ("Loan To ARV %", TEXT),
    ("Interest Payment", MONEY),
    ("Prepayment Penalty", TEXT),
    ("Loan Applied to Purchase / Refinance", MONEY),
    ("Rehab / Construction Escrow", MONEY),
    ("Prepay Buydown Fee %", TEXT),
    ("Prepay Buydown Fee", MONEY),
    ("Reserves Required", MONEY),
    ("Rate Buydown Points", NUMBER),
    ("Rate Buydown Fee", MONEY),
    ("Broker Processing Fee", MONEY),
    ("Cash to Borrower", MONEY),
    ("Term Sheet Prepared For", TEXT),
    ("Term Sheet Created By", TEXT),
    ("Term Sheet Date", DATE),
]
FIELD_NAMES = [name for name, _ in FIELDS]


def _by_label(*pairs, default):
    """Pick the field from the row's calculated label: first (word in label, field) that matches."""
    def pick(label):
        low = (label or "").lower()
        for word, field in pairs:
            if word in low:
                return field
        return default
    return pick


# Term sheet row key -> GHL field name (or a function of the row's calculated label).
# DSCR calculators use ts_*, Bridge calculators t_*.
ROWS = {
    "ts_property": "Property Address", "t_property": "Property Address",
    "ts_guarantor": "Guarantor", "t_guarantor": "Guarantor",
    "t_entity": "Entity",
    "ts_fico": "FICO", "t_fico": "FICO",
    "ts_term": "Term", "t_term": "Term",
    "ts_amortization": "Amortization",
    "ts_purchase_price": "Purchase Price", "t_purchase_price": "Purchase Price",
    "ts_as_is_value": "As-Is Value",
    "t_as_is_value": _by_label(("land", "Land Value"), default="As-Is Value"),
    "t_arv": "ARV",
    "t_rehab_budget": "Rehab / Construction Budget",
    "ts_ltv": "LTV %",
    "t_ltc": _by_label(("ltv", "LTV %"), default="LTC %"),  # the LTV Pricer labels this row "LTV %"
    "t_funded_pct": "Purchase / Refinance Funded %",
    "t_rehab_funded": "Rehab Funded %",
    "t_arv_limit": "ARV Limit %",
    "t_loan_to_arv": "Loan To ARV %",
    "ts_dscr": "DSCR",
    "ts_loan_amount": "Total Loan Amount", "t_total_loan": "Total Loan Amount",
    "ts_down_payment": "Down Payment", "t_down_payment": "Down Payment",
    "ts_mortgage_balance": "Mortgage Balance",
    "t_emd_or_mortgage": _by_label(("earnest", "Earnest Money Deposit"), default="Mortgage Balance"),
    "ts_interest_rate": "Interest Rate", "t_interest_rate": "Interest Rate",
    "t_interest_payment": "Interest Payment",
    "t_prepay": "Prepayment Penalty",
    "t_loan_applied": "Loan Applied to Purchase / Refinance",
    "t_rehab_escrow": "Rehab / Construction Escrow",
    "ts_rental_income": "Gross Rental Income",
    "ts_pi_payment": "Amortizing PI Payment",
    "ts_taxes": "Monthly Taxes",
    "ts_insurance": "Monthly Insurance",
    "ts_hoa": "Monthly HOA",
    "ts_pitia": "PITIA Monthly Payment",
    "ts_orig_points": "Origination Points", "t_orig_points": "Origination Points",
    "ts_orig_fee": "Origination Fee", "t_orig_fee": "Origination Fee",
    "ts_underwriting_fee": "Underwriting Fee",
    "ts_prepay_pct": "Prepay Buydown Fee %",
    "ts_prepay_fee": "Prepay Buydown Fee",
    "ts_processing_fee": "Processing Fee", "t_processing_fee": "Processing Fee",
    "ts_broker_points": "Broker Points", "t_broker_points": "Broker Points",
    "ts_broker_fee": "Broker Fee", "t_broker_fee": "Broker Fee",
    "ts_reserves": "Reserves Required",
    "ts_buydown_points": "Rate Buydown Points",
    "ts_buydown_fee": "Rate Buydown Fee",
    "ts_broker_processing_fee": "Broker Processing Fee", "t_broker_processing_fee": "Broker Processing Fee",
    "ts_cash": _by_label(("borrower", "Cash to Borrower"), default="Cash to Close"),
    "t_cash": _by_label(("borrower", "Cash to Borrower"), default="Cash to Close"),
    "ts_for": "Term Sheet Prepared For", "t_for": "Term Sheet Prepared For",
    "ts_created_by": "Term Sheet Created By", "t_created_by": "Term Sheet Created By",
    "ts_date": "Term Sheet Date", "t_date": "Term Sheet Date",
}


class GHLSyncError(Exception):
    """A problem to show the user as is."""


LOGIN_EXPIRED = ("GHL refused the connection (login expired). Try again in a few minutes; "
                 "if it keeps failing, reconnect the GHL account.")


def norm(name):
    """'  Purchase Price $' and 'Purchase Price' are the same field."""
    return re.sub(r"[^a-z0-9%]+", " ", (name or "").lower()).strip()


def _blank(v):
    return v is None or (isinstance(v, str) and not v.strip())


def format_text(value, fmt):
    """Same text the term sheet shows (frontend formatValue)."""
    if _blank(value):
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if not isinstance(value, (int, float)):
        return str(value).strip()
    if fmt == "currency":
        return f"-${abs(value):,.2f}" if value < 0 else f"${value:,.2f}"
    if fmt == "percent":
        return f"{_trim(value * 100, 2)}%"
    if fmt == "percent2":
        return f"{value * 100:.2f}%"
    if fmt == "rate":
        return f"{_trim(value, 4)}%"
    if fmt == "decimal":
        return f"{value:.2f}"
    return _trim(value, 4)


def _trim(x, places):
    s = f"{x:,.{places}f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _field_value(value, fmt, data_type):
    if _blank(value):
        return ""
    if data_type in (MONEY, NUMBER, "MONETARY"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return ""  # text in a number field (e.g. "N/A") would be refused by GHL
        return round(float(value), 4 if data_type == NUMBER else 2)
    if data_type == DATE:
        return str(value)[:10]
    return format_text(value, fmt)


def term_sheet_rows(config):
    """Rows of the term sheet page (the last page of the calculator)."""
    steps = (config or {}).get("steps") or []
    if not steps:
        return []
    doc = next((s for s in steps if s.get("kind") == "document"), steps[-1])
    return [r for r in doc.get("rows", []) if r.get("key") and r.get("kind") != "section"]


def _original_keys(config):
    """Current key -> the key ROWS knows it by (the formula editor may have renamed it since)."""
    renamed = (config or {}).get("renamed_keys") or {}
    back = {}
    for old in renamed:
        new, seen = old, set()
        while new in renamed and new not in seen:
            seen.add(new)
            new = renamed[new]
        back.setdefault(new, old)
    return back


def values_for(product_name, config, result):
    """{GHL field name: (value, row format)} for one calculated term sheet."""
    values = result.get("values", {})
    labels = result.get("labels", {})
    hidden = set(result.get("hidden") or [])
    original = _original_keys(config)
    out = {"Loan Program": (product_name, "text")}
    for row in term_sheet_rows(config):
        key = row["key"]
        target = ROWS.get(key) or ROWS.get(original.get(key, ""))
        if target is None:
            continue
        label = labels.get(key, row.get("label") or "")
        field = target(label) if callable(target) else target
        value = None if key in hidden or row.get("hidden") else values.get(key)
        if field not in out or _blank(out[field][0]):
            out[field] = (value, row.get("format") or "")
    return out


def load_fields(account):
    """(GHL opportunity fields by normalized name, preferring the Termsheet folder, folder id)."""
    try:
        fields = list_location_custom_fields(account.location_id, model="opportunity", access_token=account.access_token)
    except requests.HTTPError as e:
        code = getattr(e.response, "status_code", 0)
        if code in (401, 403):
            raise GHLSyncError(LOGIN_EXPIRED) from e
        raise GHLSyncError(f"Could not read the GHL opportunity fields ({code or 'no answer'}). Try again.") from e
    except requests.RequestException as e:
        raise GHLSyncError("Could not reach GHL. Try again in a minute.") from e
    folder_id = None
    try:
        resp = requests.get(CUSTOM_FIELDS_V2, headers=_auth_headers(account.access_token),
                            params={"locationId": account.location_id}, timeout=30)
        if resp.ok:
            for folder in resp.json().get("folders") or []:
                if norm(folder.get("name")) in FOLDER_NAMES:
                    folder_id = folder.get("id")
    except requests.RequestException:
        pass
    if not folder_id:  # fall back to the folder that holds the long-standing Property Address field
        folder_id = next((f.get("parentId") for f in fields if f.get("fieldKey") == "opportunity.property_address"), None)
    by_name = {}
    for f in fields:
        n = norm(f.get("name"))
        if n not in by_name or (f.get("parentId") == folder_id and by_name[n].get("parentId") != folder_id):
            by_name[n] = f
    return by_name, folder_id


def build_custom_fields(product_name, config, result, ghl_fields):
    """([{id, field_value}], names missing in GHL). Fields this term sheet does not fill are cleared."""
    filled = values_for(product_name, config, result)
    payload, missing = [], []
    for name in FIELD_NAMES:
        field = ghl_fields.get(norm(name))
        if field is None:
            if name in filled and not _blank(filled[name][0]):
                missing.append(name)
            continue
        value, fmt = filled.get(name, (None, ""))
        payload.append({"id": field["id"], "field_value": _field_value(value, fmt, field.get("dataType"))})
    return payload, missing


def send_to_opportunity(account, opportunity_id, custom_fields):
    headers = _auth_headers(account.access_token)
    headers["Content-Type"] = "application/json"
    try:
        resp = requests.put(f"{GHL_OPPORTUNITIES_BASE}/{opportunity_id}", headers=headers,
                            json={"customFields": custom_fields}, timeout=30)
    except requests.RequestException as e:
        raise GHLSyncError("Could not reach GHL. Try again in a minute.") from e
    if resp.status_code in (401, 403):
        raise GHLSyncError(LOGIN_EXPIRED)
    if resp.status_code == 404:
        raise GHLSyncError("That opportunity no longer exists in GHL. Pick the opportunity again.")
    if not resp.ok:
        raise GHLSyncError(f"GHL did not accept the update ({resp.status_code}): {resp.text[:300]}")
    return resp.json() if resp.content else {}
