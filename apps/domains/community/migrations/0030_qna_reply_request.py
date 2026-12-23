from django.db import migrations, models

ACADEMY_MIGRATION_PHASE = "expand"
ACADEMY_MIGRATION_REASON = "Add nullable QnA reply retry digest without rewriting existing replies."


def limit_ddl_wait(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '5s'")
            cursor.execute("SET LOCAL statement_timeout = '30s'")


class Migration(migrations.Migration):
    dependencies = [("community", "0029_resource_library")]

    operations = [
        migrations.RunPython(limit_ddl_wait, migrations.RunPython.noop),
        migrations.AddField(
            model_name="postreply",
            name="qna_request_key",
            field=models.CharField(editable=False, max_length=64, null=True),
        ),
    ]
