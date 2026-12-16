import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        ("core", "0064_clinic_booking_cutoff_and_recipient"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="PptBatch",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("request_id", models.UUIDField()),
                ("fingerprint", models.CharField(max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("check_at", models.DateTimeField(db_index=True, null=True)),
                (
                    "owner",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "tenant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="core.tenant"
                    ),
                ),
            ],
            options={
                "indexes": [models.Index(fields=["tenant", "owner", "-created_at"], name="ppt_owner_history")],
                "constraints": [
                    models.UniqueConstraint(fields=("tenant", "owner", "request_id"), name="ppt_owner_request"),
                ],
            },
        ),
        migrations.CreateModel(
            name="PptBatchItem",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("position", models.PositiveSmallIntegerField(null=True)),
                ("filename", models.CharField(max_length=255)),
                ("size", models.PositiveIntegerField()),
                ("source_expires_at", models.DateTimeField(db_index=True, null=True)),
                ("options", models.JSONField(default=dict)),
                ("status", models.CharField(default="UPLOADING", max_length=12)),
                ("job_id", models.CharField(blank=True, max_length=64)),
                ("attempt", models.PositiveIntegerField(default=0)),
                ("slide_count", models.PositiveIntegerField(null=True)),
                ("mode", models.CharField(blank=True, max_length=16)),
                (
                    "batch",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="items",
                        to="tools_ppt.pptbatch",
                    ),
                ),
                (
                    "owner",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "tenant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="core.tenant"
                    ),
                ),
            ],
            options={
                "ordering": ["position"],
                "constraints": [
                    models.UniqueConstraint(fields=("batch", "position"), name="ppt_batch_position"),
                    models.UniqueConstraint(
                        condition=models.Q(status="RUNNING"), fields=("batch",), name="ppt_batch_one_active",
                    ),
                ],
            },
        ),
    ]
