import django.db.models.deletion
from django.db import migrations, models


ACADEMY_MIGRATION_PHASE = "expand"
ACADEMY_MIGRATION_REASON = "Add a separate owner recovery table without changing existing users or memberships."


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0064_clinic_booking_cutoff_and_recipient"),
    ]

    operations = [
        migrations.CreateModel(
            name="OwnerRecovery",
            fields=[
                (
                    "membership",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="recovery",
                        serialize=False,
                        to="core.tenantmembership",
                    ),
                ),
                ("contact_key", models.CharField(max_length=64)),
                ("challenge", models.UUIDField(null=True, unique=True)),
                ("proof", models.CharField(blank=True, max_length=64)),
                ("expires_at", models.DateTimeField(null=True)),
                ("tries_left", models.PositiveSmallIntegerField(default=0)),
                ("sent_at", models.DateTimeField(null=True)),
                ("window_start", models.DateTimeField(null=True)),
                ("window_count", models.PositiveSmallIntegerField(default=0)),
            ],
        ),
    ]
