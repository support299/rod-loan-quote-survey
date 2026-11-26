from django.db import migrations, models
from django.utils import timezone


def start_loan_stall_alerts_now(apps, schema_editor):
    """Rod: 01 alerts only for loans that reach 30 days from now on (no backlog flood)."""
    CompanySettings = apps.get_model("dashboard", "CompanySettings")
    CompanySettings.objects.filter(loan_stall_alerts_since__isnull=True).update(loan_stall_alerts_since=timezone.now())


class Migration(migrations.Migration):

    dependencies = [
        ("dashboard", "0005_stall_alerts_deal_edits"),
    ]

    operations = [
        migrations.AddField(
            model_name="companysettings",
            name="loan_stall_alerts_since",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(start_loan_stall_alerts_now, migrations.RunPython.noop),
    ]
