from django.db import migrations, models

ACADEMY_MIGRATION_PHASE = "expand"
ACADEMY_MIGRATION_REASON = "Allow approved legacy contracts after rollout while old writers retain the default."


class Migration(migrations.Migration):
    dependencies = [("core", "0067_developer_mail_alert_context")]
    operations = [
        migrations.AddField(
            model_name="program",
            name="uses_legacy_contract_price",
            field=models.BooleanField(db_default=False, default=False, editable=False),
        ),
    ]
