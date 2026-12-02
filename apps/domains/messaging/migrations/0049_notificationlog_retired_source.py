from django.db import migrations, models


def bound_postgres_ddl_wait(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("SET LOCAL lock_timeout = '5s'")
        schema_editor.execute("SET LOCAL statement_timeout = '30s'")


class Migration(migrations.Migration):
    dependencies = [("messaging", "0048_schedulednotification_clinic_reminder_guard")]

    operations = [
        migrations.RunPython(bound_postgres_ddl_wait, migrations.RunPython.noop),
        migrations.AddField(
            model_name="notificationlog",
            name="retired_source_tenant_id",
            field=models.BigIntegerField(
                null=True, editable=False, help_text="삭제된 원학원의 대리발송 이력 보존용 ID",
            ),
        ),
    ]
