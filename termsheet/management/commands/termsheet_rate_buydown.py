"""
Add the rate buydown (1 point = 0.375% lower rate, minimum rate 7.115%) to the live DSCR calculators.

The live formulas are in the database and Rod's team can edit them, so this does not overwrite them with the
defaults. It compares three versions of each calculator: the defaults before the rate buydown, the defaults
with it, and the live formulas. It only adds the new rows and changes a row that is still exactly as it was
in the defaults. If someone edited a row this needs to change, that calculator is left alone and the command
says what to change by hand in the Formulas editor.
"""
import copy

from django.core.management.base import BaseCommand

from termsheet import engine
from termsheet.models import ActivityLog, Product
from termsheet.products import BUYDOWN_MIN_RATE, BUYDOWN_STEP, dscr_products
from termsheet.services import publish

NOTE = f"Rate buydown: 1 point = {BUYDOWN_STEP}% lower rate, minimum rate {BUYDOWN_MIN_RATE}%"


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
        prev = None
        for row in new_step.get("rows", []):
            key = row.get("key")
            if not key:  # section headings: already there
                continue
            if key not in old_rows:  # a new row: goes after the row before it in the defaults
                if key in live_keys:
                    problems.append(f"a row '{key}' already exists")
                else:
                    at = next((i for i, r in enumerate(rows) if r.get("key") == prev), None)
                    if at is None:
                        problems.append(f"cannot place new row '{key}': row '{prev}' is missing")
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
                            changes.append(f"change   {step.get('title')}: {key} {f}: {row.get(f)}")
            prev = key
    return merged, changes, problems


class Command(BaseCommand):
    help = ("Add the rate buydown to the 4 live DSCR calculators. Lists the changes (default); --apply publishes "
            "them as a new formula version.")

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Publish the changes")

    def handle(self, *args, **options):
        old = {p["key"]: p["config"] for p in dscr_products(rate_buydown=False)}
        new = {p["key"]: p["config"] for p in dscr_products(rate_buydown=True)}
        done = 0
        for key in new:
            p = Product.objects.filter(key=key).first()
            if p is None:
                self.stdout.write(f"\n{key}: not in the database, skipped.")
                continue
            self.stdout.write(f"\n{p.name} (now v{p.version})")
            if any(r.get("key") == "buydown_points" for _s, r in engine.iter_rows(p.config)):
                self.stdout.write("  already has the rate buydown, nothing to do.")
                continue
            merged, changes, problems = merge(p.config, old[key], new[key])
            problems += [f"check: {x}" for x in engine.validate_config(merged)] if not problems else []
            for c in changes:
                self.stdout.write(f"  {c}")
            if problems:
                self.stdout.write(self.style.WARNING("  NOT CHANGED, because:"))
                for x in problems:
                    self.stdout.write(self.style.WARNING(f"    - {x}"))
                continue
            if options["apply"]:
                p = publish(p, merged, None, note=NOTE)
                ActivityLog.objects.create(actor=None, actor_name="Server update", action=ActivityLog.FORMULAS_PUBLISHED,
                                           summary=f"Published {p.name} v{p.version}: {NOTE}"[:500],
                                           details={"product": p.key, "product_name": p.name, "version": p.version,
                                                    "changes": len(changes)})
                self.stdout.write(self.style.SUCCESS(f"  published as v{p.version}"))
                done += 1
        if options["apply"]:
            self.stdout.write(f"\nPublished {done} calculator(s).")
        else:
            self.stdout.write("\nDry run, nothing changed. Re-run with --apply to publish.")
