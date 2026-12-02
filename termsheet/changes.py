"""
What changed between two versions of a calculator config, in plain words for the History tab.

Each change: {"area": "Sheet2" | "Pricing table: LOAN MATRIX" | "Dropdown lists" | ...,
              "what": human description, "old": value or None, "new": value or None}
Rows are matched by key (sections by their title), table rows by row name and columns by column key,
so moving a row or renaming a label is reported as exactly that.
"""

import re

ROW_FIELDS = [
    ("label", "Label"),
    ("formula", "Formula"),
    ("default", "Default"),
    ("type", "Input type"),
    ("format", "Format"),
    ("note", "Note"),
    ("help", "Help text"),
    ("list", "Dropdown"),
    ("hidden", "Hidden"),
]
# Same plain names as the formula editor's boxes (FORMATS / INPUT_TYPES in FormulaEditorPage.jsx).
PLAIN = {
    "format": {"currency": "$ amount", "percent": "Percent", "percent2": "Percent, 2 decimals", "number": "Number",
               "decimal": "Number, 2 decimals", "rate": "Rate (7.5 = 7.5%)", "text": "Text", "date": "Date",
               "status": "QUALIFIES / DQ tag"},
    "type": {"text": "Text", "number": "Number", "currency": "$ amount", "percent": "Percent",
             "select": "Dropdown choice", "checkbox": "Tick box (yes / no)"},
}
KIND_NAMES = {"input": "input", "formula": "formula", "section": "section"}


def _list_name(lst, key):
    """A dropdown list's name for people: its label without the old "(Sheet3 B3:B4)" note."""
    label = re.sub(r"\s*\(Sheet3[^)]*\)\s*$", "", str((lst or {}).get("label") or ""), flags=re.I).strip()
    return label or key.replace("_", " ").title()


def _row_name(row):
    label = row.get("label") or ""
    if label and not str(label).strip().startswith("="):
        return f"{label} ({row['key']})" if row.get("key") else label
    return row.get("key") or "row"


def _rows_by_id(step):
    out = {}
    for row in step.get("rows", []):
        rid = ("section", row.get("label", "")) if row.get("kind") == "section" else ("row", row.get("key"))
        out.setdefault(rid, row)
    return out


def _step_changes(old_step, new_step, title, changes, renames=None, list_names=None):
    if (old_step.get("heading") or "") != (new_step.get("heading") or ""):
        changes.append({"area": title, "what": "Heading", "old": old_step.get("heading"), "new": new_step.get("heading")})
    old_rows, new_rows = _rows_by_id(old_step), _rows_by_id(new_step)
    # A renamed key is the same row: match it under its new key (keeping the row order).
    moved = {}
    for old_key, new_key in (renames or {}).items():
        o, n = ("row", old_key), ("row", new_key)
        if o in old_rows and n in new_rows and o not in new_rows and n not in old_rows:
            moved[o] = n
            changes.append({"area": title, "what": f"Key of “{_row_name(new_rows[n])}” renamed",
                            "old": old_key, "new": new_key})
    if moved:
        old_rows = {moved.get(rid, rid): row for rid, row in old_rows.items()}
    for rid, row in new_rows.items():
        if rid not in old_rows:
            kind = KIND_NAMES.get(row.get("kind"), "row")
            changes.append({"area": title, "what": f"Added {kind} row “{_row_name(row)}”",
                            "old": None, "new": row.get("formula") if row.get("kind") == "formula" else row.get("default")})
    for rid, row in old_rows.items():
        if rid not in new_rows:
            kind = KIND_NAMES.get(row.get("kind"), "row")
            changes.append({"area": title, "what": f"Deleted {kind} row “{_row_name(row)}”",
                            "old": row.get("formula") if row.get("kind") == "formula" else None, "new": None})
    for rid, new in new_rows.items():
        old = old_rows.get(rid)
        if old is None or rid[0] == "section":
            continue
        for field, name in ROW_FIELDS:
            a, b = old.get(field), new.get(field)
            if (a in (None, "") and b in (None, "")) or a == b:
                continue
            if field in PLAIN:
                a, b = PLAIN[field].get(a, a), PLAIN[field].get(b, b)
            elif field == "list":
                a, b = (list_names or {}).get(a, a), (list_names or {}).get(b, b)
            changes.append({"area": title, "what": f"{name} of “{_row_name(new)}”", "old": a, "new": b})
    common_old = [rid for rid in old_rows if rid in new_rows]
    common_new = [rid for rid in new_rows if rid in old_rows]
    if common_old != common_new:
        changes.append({"area": title, "what": "Row order changed", "old": None, "new": None})


def _table_changes(old, new, tkey, changes):
    area = f"Pricing table: {new.get('label') or old.get('label') or tkey}"
    if (old.get("label") or "") != (new.get("label") or ""):
        changes.append({"area": area, "what": "Table name", "old": old.get("label"), "new": new.get("label")})
    old_cols = {c["key"]: c for c in old.get("columns", [])}
    new_cols = {c["key"]: c for c in new.get("columns", [])}
    for k, c in new_cols.items():
        if k not in old_cols:
            changes.append({"area": area, "what": f"Added column “{c.get('label') or k}”", "old": None, "new": None})
        else:
            o = old_cols[k]
            if (o.get("label") or "") != (c.get("label") or ""):
                changes.append({"area": area, "what": f"Column name ({k})", "old": o.get("label"), "new": c.get("label")})
            if (o.get("type") or "number") != (c.get("type") or "number"):
                changes.append({"area": area, "what": f"Column type of “{c.get('label') or k}”",
                                "old": o.get("type") or "number", "new": c.get("type") or "number"})
    for k, c in old_cols.items():
        if k not in new_cols:
            changes.append({"area": area, "what": f"Deleted column “{c.get('label') or k}”", "old": None, "new": None})
    col_name = {**{k: c.get("label") or k for k, c in old_cols.items()}, **{k: c.get("label") or k for k, c in new_cols.items()}}

    def rows(t):
        out = {}
        for r in t.get("rows", []):
            out.setdefault(str(r.get("key", "")).strip(), r)
        return out

    old_rows, new_rows = rows(old), rows(new)
    for name in new_rows:
        if name not in old_rows:
            changes.append({"area": area, "what": f"Added row “{name}”", "old": None, "new": None})
    for name in old_rows:
        if name not in new_rows:
            changes.append({"area": area, "what": f"Deleted row “{name}”", "old": None, "new": None})
    for name, r in new_rows.items():
        o = old_rows.get(name)
        if o is None:
            continue
        for col in [k for k in new_cols if k in old_cols]:
            a, b = o.get(col), r.get(col)
            if a == b or (a in (None, "") and b in (None, "")):
                continue
            changes.append({"area": area, "what": f"{name} › {col_name.get(col, col)}", "old": a, "new": b})


def diff_configs(old, new):
    """List of changes from config `old` to config `new` (both product configs)."""
    changes = []
    old = old or {}
    new = new or {}
    list_names = {k: _list_name(v, k) for k, v in {**(old.get("lists") or {}), **(new.get("lists") or {})}.items()}
    old_steps = {s.get("key"): s for s in old.get("steps", [])}
    new_steps = {s.get("key"): s for s in new.get("steps", [])}
    for key, step in new_steps.items():
        title = step.get("title") or key
        if key not in old_steps:
            changes.append({"area": title, "what": f"Added tab “{title}”", "old": None, "new": None})
            continue
        if (old_steps[key].get("title") or "") != (step.get("title") or ""):
            changes.append({"area": title, "what": "Tab name", "old": old_steps[key].get("title"), "new": step.get("title")})
        _step_changes(old_steps[key], step, title, changes, new.get("renamed_keys"), list_names)
    for key, step in old_steps.items():
        if key not in new_steps:
            changes.append({"area": step.get("title") or key, "what": "Deleted tab", "old": None, "new": None})

    old_tables, new_tables = old.get("tables") or {}, new.get("tables") or {}
    for tkey, table in new_tables.items():
        if tkey not in old_tables:
            changes.append({"area": f"Pricing table: {table.get('label') or tkey}", "what": "Added table",
                            "old": None, "new": f"{len(table.get('rows', []))} rows, {len(table.get('columns', []))} columns"})
        else:
            _table_changes(old_tables[tkey], table, tkey, changes)
    for tkey, table in old_tables.items():
        if tkey not in new_tables:
            changes.append({"area": f"Pricing table: {table.get('label') or tkey}", "what": "Deleted table", "old": None, "new": None})

    old_lists, new_lists = old.get("lists") or {}, new.get("lists") or {}
    for lkey in sorted(set(old_lists) | set(new_lists)):
        a = (old_lists.get(lkey) or {}).get("options")
        b = (new_lists.get(lkey) or {}).get("options")
        if a != b:
            label = list_names.get(lkey, lkey)
            changes.append({"area": "Dropdown lists", "what": f"Choices of “{label}”",
                            "old": ", ".join(map(str, a or [])) or None, "new": ", ".join(map(str, b or [])) or None})
    return changes
