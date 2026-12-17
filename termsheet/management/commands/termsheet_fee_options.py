"""
Per-deal fees on all 6 live calculators (Rod): a Deal Type choice (Direct / Brokered), an optional Minimum Fee
box (empty = $3,500 direct or $2,500 brokered), a typed Processing Fee on the bridge tools (the DSCR ones
already had it) and a Broker Processing Fee added on top. Never overwrites edits made in the Formulas editor:
see termsheet/config_merge.py.
"""
from django.core.management.base import BaseCommand

from termsheet.config_merge import run_update
from termsheet.products import bridge_products, dscr_products

NOTE = "Per-deal fees: Deal Type, Minimum Fee, Processing Fee, Broker Processing Fee"


def _configs(fee_options):
    return {p["key"]: p["config"] for p in dscr_products(fee_options=fee_options) + bridge_products(fee_options=fee_options)}


class Command(BaseCommand):
    help = ("Add the per-deal fee options to the live calculators. Lists the changes (default); "
            "--apply publishes them as a new formula version.")

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Publish the changes")

    def handle(self, *args, **options):
        run_update(self, old=_configs(False), new=_configs(True), marker="min_fee_in",
                   already="already has the per-deal fees", note=NOTE, apply=options["apply"])
