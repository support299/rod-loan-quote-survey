import requests
from django.core.management.base import BaseCommand, CommandError

from documents.ghl_service import GHL_LOCATIONS_BASE, _auth_headers
from documents.survey_opportunity import get_default_ghl_account
from termsheet import ghl


class Command(BaseCommand):
    help = ("List (default) or create (--apply) the opportunity fields of the GHL 'Termsheet' folder that the "
            "term sheet app sends to. Existing fields are never changed.")

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Create the missing fields in the Termsheet folder")

    def handle(self, *args, **options):
        account = get_default_ghl_account()
        if not account:
            raise CommandError("No GHL account is connected.")
        try:
            fields, folder_id = ghl.load_fields(account)
        except ghl.GHLSyncError as e:
            raise CommandError(str(e))
        if not folder_id:
            raise CommandError("Could not find the 'Termsheet' folder on opportunities in GHL.")

        missing = []
        for name, data_type in ghl.FIELDS:
            f = fields.get(ghl.norm(name))
            if f is None:
                missing.append((name, data_type))
                self.stdout.write(f"  MISSING   {name} ({data_type})")
            else:
                where = "" if f.get("parentId") == folder_id else "   <- not in the Termsheet folder"
                self.stdout.write(f"  ok        {name} = '{f.get('name')}' ({f.get('dataType')}){where}")
        self.stdout.write(f"\n{len(ghl.FIELDS) - len(missing)} exist, {len(missing)} missing.")

        if not options["apply"]:
            if missing:
                self.stdout.write("Dry run. Re-run with --apply to create the missing fields.")
            return

        headers = _auth_headers(account.access_token)
        headers["Content-Type"] = "application/json"
        url = f"{GHL_LOCATIONS_BASE}/{account.location_id}/customFields"
        created = 0
        for name, data_type in missing:
            payload = {"name": name, "dataType": data_type, "model": "opportunity", "parentId": folder_id}
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=30)
                if resp.status_code in (400, 422):  # this GHL API may not take a folder: create it, then move it
                    resp = requests.post(url, headers=headers, json={k: v for k, v in payload.items()
                                                                      if k != "parentId"}, timeout=30)
            except requests.RequestException as e:
                self.stdout.write(self.style.ERROR(f"  FAILED    {name}: could not reach GHL ({e.__class__.__name__})"))
                continue
            if resp.ok:
                created += 1
                self.stdout.write(self.style.SUCCESS(f"  created   {name} ({data_type})"))
            else:
                self.stdout.write(self.style.ERROR(f"  FAILED    {name}: {resp.status_code} {resp.text[:200]}"))

        # Check where GHL put them: older GHL APIs may ignore parentId.
        try:
            fields, _ = ghl.load_fields(account)
        except ghl.GHLSyncError as e:
            raise CommandError(f"Created {created} of {len(missing)}, but could not re-check them: {e}")
        outside = [n for n, _t in missing if ghl.norm(n) in fields and fields[ghl.norm(n)].get("parentId") != folder_id]
        self.stdout.write(f"\nCreated {created} of {len(missing)}.")
        if outside:
            self.stdout.write(self.style.WARNING(
                "These were created outside the Termsheet folder; move them into it in GHL "
                "(Settings > Custom Fields > Opportunity). Sending works either way: " + ", ".join(outside)))
