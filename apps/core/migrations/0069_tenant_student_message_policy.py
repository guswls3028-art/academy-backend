from django.db import migrations, models


ACADEMY_MIGRATION_PHASE = "expand"
ACADEMY_MIGRATION_REASON = "Keep student chat permissions private. Existing tenants and old writers retain the default."


class Migration(migrations.Migration):
    dependencies = [("core", "0068_program_uses_legacy_contract_price")]
    operations = [
        migrations.AddField(
            model_name="tenant",
            name="student_message_policy",
            field=models.JSONField(blank=True, db_default={}, default=dict, editable=False),
        ),
    ]
