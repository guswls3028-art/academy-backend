from django.db import migrations, models


def bound_postgres_ddl_wait(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("SET LOCAL lock_timeout = '5s'")
        schema_editor.execute("SET LOCAL statement_timeout = '30s'")


class Migration(migrations.Migration):
    dependencies = [("messaging", "0047_notificationlog_provider_reference_kind")]

    operations = [
        migrations.RunPython(bound_postgres_ddl_wait, migrations.RunPython.noop),
        migrations.AddField(
            model_name="schedulednotification", name="clinic_reminder_guard",
            field=models.JSONField(blank=True, null=True),
        ),
    ]
