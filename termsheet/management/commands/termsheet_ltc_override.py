"""
Add the typed LTC to the live "FF Bridge Pricing Tool (Non Dutch LTC)": an optional LTC box on ENTRY; left
empty, the Loan Matrix LTC is used as before. Never overwrites edits made in the Formulas editor: see
termsheet/config_merge.py.
"""
from django.core.management.base import BaseCommand

from termsheet.config_merge import run_update
from termsheet.products import bridge_products

NOTE = "Typed LTC: optional LTC box on ENTRY (empty = Loan Matrix LTC)"


class Command(BaseCommand):
    help = ("Add the optional typed LTC to the live Non Dutch LTC bridge calculator. Lists the changes (default); "
            "--apply publishes them as a new formula version.")

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Publish the changes")

    def handle(self, *args, **options):
        run_update(self, old={p["key"]: p["config"] for p in bridge_products(ltc_override=False)},
                   new={p["key"]: p["config"] for p in bridge_products(ltc_override=True)},
                   marker="ltc_override", already="already has the typed LTC", note=NOTE, apply=options["apply"])
