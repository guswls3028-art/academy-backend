from django.db import migrations, models

ACADEMY_MIGRATION_PHASE = "expand"
ACADEMY_MIGRATION_REASON = "Keep optional alert measurements and source references for operator mail."


class Migration(migrations.Migration):
    dependencies = [("core", "0066_developer_mail")]
    operations = [
        migrations.AddField(
            model_name="developermailevent",
            name="alert_context",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
