from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from termsheet.models import ROLE_CHOICES, TermsheetProfile


class Command(BaseCommand):
    help = "Create (or update) a term sheet app login, e.g. the first admin."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument("password")
        parser.add_argument("--role", default="admin", choices=[r for r, _ in ROLE_CHOICES])
        parser.add_argument("--name", default="")
        parser.add_argument("--email", default="")

    def handle(self, *args, **o):
        if len(o["password"]) < 8:
            raise CommandError("Password must be at least 8 characters.")
        User = get_user_model()
        user = User.objects.filter(username=o["username"]).first()
        if user and not hasattr(user, "termsheet_profile"):
            raise CommandError(f"'{o['username']}' already exists for another app; pick a different username.")
        if user is None:
            user = User.objects.create_user(username=o["username"], email=o["email"])
        user.set_password(o["password"])
        user.save()
        TermsheetProfile.objects.update_or_create(
            user=user, defaults={"role": o["role"], "display_name": o["name"], "is_active": True})
        self.stdout.write(self.style.SUCCESS(f"Term sheet login '{o['username']}' ({o['role']}) is ready."))
