"""
Add the rate buydown (1 point = 0.375% lower rate, minimum rate 7.115%) to the live DSCR calculators.
Never overwrites edits made in the Formulas editor: see termsheet/config_merge.py.
"""
from django.core.management.base import BaseCommand

from termsheet.config_merge import merge, run_update  # noqa: F401 - merge kept importable from here
from termsheet.products import BUYDOWN_MIN_RATE, BUYDOWN_STEP, dscr_products

NOTE = f"Rate buydown: 1 point = {BUYDOWN_STEP}% lower rate, minimum rate {BUYDOWN_MIN_RATE}%"


class Command(BaseCommand):
    help = ("Add the rate buydown to the 4 live DSCR calculators. Lists the changes (default); --apply publishes "
            "them as a new formula version.")

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Publish the changes")

    def handle(self, *args, **options):
        run_update(self, old={p["key"]: p["config"] for p in dscr_products(rate_buydown=False)},
                   new={p["key"]: p["config"] for p in dscr_products(rate_buydown=True)},
                   marker="buydown_points", already="already has the rate buydown", note=NOTE, apply=options["apply"])
