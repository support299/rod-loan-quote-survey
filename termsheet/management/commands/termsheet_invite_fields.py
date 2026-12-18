from django.core.management.base import BaseCommand

from dashboard.sync import _norm, get_account
from documents.ghl_service import create_location_custom_field, list_location_custom_fields
from termsheet.invites import GHL_CONTACT_FIELDS, KINDS, TERMSHEET_USER_TAG


class Command(BaseCommand):
    help = (
        "List (default) or create (--apply) the GHL contact fields the term sheet invite and "
        "password-reset emails use: Termsheet Invite Link, Termsheet Password Reset Link. "
        "Prints the merge tags the GHL email workflows need."
    )

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Create the missing fields in GHL")

    def handle(self, *args, **options):
        apply = options.get("apply")
        account = get_account()
        existing = list_location_custom_fields(account.location_id, model="contact", access_token=account.access_token)
        by_name = {_norm(f.get("name")): f for f in existing}
        keys = {}
        self.stdout.write("Contact fields:")
        for spec in GHL_CONTACT_FIELDS:
            found = by_name.get(_norm(spec["name"]))
            if found:
                keys[spec["name"]] = found.get("fieldKey")
                self.stdout.write(f"  exists   {spec['name']}  {{{{{found.get('fieldKey')}}}}}")
                continue
            if not apply:
                self.stdout.write(self.style.WARNING(f"  missing  {spec['name']} ({spec['data_type']})"))
                continue
            created = create_location_custom_field(account.location_id, spec["name"], spec["data_type"],
                                                   model="contact", access_token=account.access_token)
            keys[spec["name"]] = created.get("fieldKey")
            self.stdout.write(self.style.SUCCESS(f"  created  {spec['name']}  {{{{{created.get('fieldKey')}}}}}"))

        self.stdout.write("")
        self.stdout.write("For the GHL team (one workflow each):")
        for kind in KINDS.values():
            key = keys.get(kind.field_name)
            tag = f"{{{{{key}}}}}" if key else "(field not created yet)"
            self.stdout.write(f'  Trigger: Contact Tag Added = "{kind.trigger_tag}"  ->  email with the link {tag}')
        self.stdout.write(f'  Staff contacts are tagged "{TERMSHEET_USER_TAG}"; leave them out of lead/marketing workflows.')
        if not apply:
            self.stdout.write("Dry run. Re-run with --apply to create the missing fields.")
