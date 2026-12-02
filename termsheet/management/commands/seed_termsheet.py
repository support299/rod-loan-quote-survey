from django.core.management.base import BaseCommand

from termsheet.services import seed_products


class Command(BaseCommand):
    help = "Create the 6 term sheet calculators from the Excel defaults (existing ones are kept unless --reset)."

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true",
                            help="Publish the Excel defaults again as a new version of every calculator.")

    def handle(self, *args, **opts):
        created, reset = seed_products(reset=opts["reset"])
        self.stdout.write(self.style.SUCCESS(f"Created: {created or 'none'}; reset: {reset or 'none'}"))
