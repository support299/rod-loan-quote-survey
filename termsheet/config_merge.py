"""
Apply a formula change from products.py to the LIVE calculators without overwriting edits made in the editor.

The live formulas are in the database and Rod's team can edit them. A change is applied by comparing three
versions of each calculator: the defaults before the change, the defaults with it, and the live formulas.
Only new rows are added, and a row is changed only if it is still exactly as it was in the defaults. If someone
edited a row the change needs, that calculator is left alone and the command says what to change by hand.
"""
import copy

from termsheet import engine
from termsheet.models import ActivityLog, Product
from termsheet.services import publish


def _rows_by_key(step):
    return {r.get("key"): r for r in step.get("rows", []) if r.get("key")}


def merge(live, old, new):
    """(merged config, list of changes, list of problems). Problems mean: do not publish."""
    merged = copy.deepcopy(live)
    changes, problems = [], []
    live_keys = {r.get("key") for _s, r in engine.iter_rows(live) if r.get("key")}
    live_steps = {s.get("key"): s for s in merged.get("steps", [])}
    for new_step in new.get("steps", []):
        old_rows = _rows_by_key(next((s for s in old.get("steps", []) if s.get("key") == new_step.get("key")), {}))
        step = live_steps.get(new_step.get("key"))
        if step is None:
            problems.append(f"page '{new_step.get('title')}' is missing")
            continue
        rows = step.setdefault("rows", [])
        prev = None  # the row a new row goes after: ("key", key) or ("section", heading)
        for row in new_step.get("rows", []):
            key = row.get("key")
            if not key:  # section headings: already there, but a new row may go right under one
                prev = ("section", row.get("label"))
                continue
            if key not in old_rows:  # a new row: goes after the row before it in the defaults
                if key in live_keys:
                    problems.append(f"a row '{key}' already exists")
                else:
                    if prev and prev[0] == "section":
                        at = next((i for i, r in enumerate(rows) if r.get("kind") == "section" and r.get("label") == prev[1]), None)
                    else:
                        at = next((i for i, r in enumerate(rows) if prev and r.get("key") == prev[1]), None)
                    if at is None:
                        what = f"section '{prev[1]}'" if prev and prev[0] == "section" else f"row '{prev[1] if prev else ''}'"
                        problems.append(f"cannot place new row '{key}': {what} is missing")
                    else:
                        rows.insert(at + 1, copy.deepcopy(row))
                        changes.append(f"add      {step.get('title')}: {key} ({row.get('label')})")
            elif row != old_rows[key]:  # a changed row: only if the live one is still the old default
                live_row = next((r for r in rows if r.get("key") == key), None)
                fields = [f for f in set(row) | set(old_rows[key]) if row.get(f) != old_rows[key].get(f)]
                if live_row is None:
                    problems.append(f"row '{key}' is missing")
                else:
                    edited = [f for f in fields if live_row.get(f) != old_rows[key].get(f)]
                    if edited:
                        for f in edited:
                            problems.append(f"row '{key}' was edited ({f}); set it by hand to: {row.get(f)}")
                    else:
                        for f in fields:
                            if f in row:
                                live_row[f] = copy.deepcopy(row[f])
                            else:
                                live_row.pop(f, None)
                            changes.append(f"change   {step.get('title')}: {key} {f}: {row[f]}" if f in row else
                                           f"remove   {step.get('title')}: {key} {f}")
            prev = ("key", key)
    # Dropdown lists: add new ones; change one only if it is still exactly as it was in the defaults.
    for name, lst in new.get("lists", {}).items():
        before = old.get("lists", {}).get(name)
        if before == lst:
            continue
        live_lists = merged.setdefault("lists", {})
        current = live_lists.get(name)
        if current == lst:
            continue
        if current is None and before is None:
            live_lists[name] = copy.deepcopy(lst)
            changes.append(f"add      list: {name} ({', '.join(map(str, lst.get('options', [])))})")
        elif current is not None and current == before:
            live_lists[name] = copy.deepcopy(lst)
            changes.append(f"change   list: {name} ({', '.join(map(str, lst.get('options', [])))})")
        else:
            problems.append(f"list '{name}' was edited; set it by hand to: {', '.join(map(str, lst.get('options', [])))}")
    return merged, changes, problems


def run_update(cmd, *, old, new, marker, already, note, apply):
    """Merge new defaults into each live product whose defaults changed. marker = a row key the change adds."""
    done = 0
    for key in new:
        if old.get(key) == new[key]:
            continue  # this calculator is not part of the change
        p = Product.objects.filter(key=key).first()
        if p is None:
            cmd.stdout.write(f"\n{key}: not in the database, skipped.")
            continue
        cmd.stdout.write(f"\n{p.name} (now v{p.version})")
        if any(r.get("key") == marker for _s, r in engine.iter_rows(p.config)):
            cmd.stdout.write(f"  {already}, nothing to do.")
            continue
        merged, changes, problems = merge(p.config, old[key], new[key])
        problems += [f"check: {x}" for x in engine.validate_config(merged)] if not problems else []
        for c in changes:
            cmd.stdout.write(f"  {c}")
        if problems:
            cmd.stdout.write(cmd.style.WARNING("  NOT CHANGED, because:"))
            for x in problems:
                cmd.stdout.write(cmd.style.WARNING(f"    - {x}"))
            continue
        if apply:
            p = publish(p, merged, None, note=note)
            ActivityLog.objects.create(actor=None, actor_name="Server update", action=ActivityLog.FORMULAS_PUBLISHED,
                                       summary=f"Published {p.name} v{p.version}: {note}"[:500],
                                       details={"product": p.key, "product_name": p.name, "version": p.version,
                                                "changes": len(changes)})
            cmd.stdout.write(cmd.style.SUCCESS(f"  published as v{p.version}"))
            done += 1
    if apply:
        cmd.stdout.write(f"\nPublished {done} calculator(s).")
    else:
        cmd.stdout.write("\nDry run, nothing changed. Re-run with --apply to publish.")
