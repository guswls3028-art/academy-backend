from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models


ACADEMY_MIGRATION_PHASE = "expand"
ACADEMY_MIGRATION_REASON = "Add optional ranks to school report evidence without rewriting existing submissions."


def limit_ddl_wait(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '5s'")
            cursor.execute("SET LOCAL statement_timeout = '30s'")


class Migration(migrations.Migration):
    dependencies = [("results", "0032_question_types")]

    operations = [
        migrations.RunPython(limit_ddl_wait, migrations.RunPython.noop),
        migrations.AddField(
            model_name="studentreportedscore",
            name="subject_rank",
            field=models.PositiveIntegerField(
                blank=True, null=True, validators=[MinValueValidator(1), MaxValueValidator(100000)],
            ),
        ),
        migrations.AddField(
            model_name="studentreportedscore",
            name="school_rank",
            field=models.PositiveIntegerField(
                blank=True, null=True, validators=[MinValueValidator(1), MaxValueValidator(100000)],
            ),
        ),
    ]
