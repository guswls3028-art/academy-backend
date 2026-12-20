import django.db.models.deletion
from django.db import migrations, models


ACADEMY_MIGRATION_PHASE = "expand"
ACADEMY_MIGRATION_REASON = "Create an independent opt-in mock exam analysis profile table."


def limit_ddl_wait(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '5s'")
            cursor.execute("SET LOCAL statement_timeout = '30s'")


class Migration(migrations.Migration):
    dependencies = [("exams", "0029_default_essay_score_marks"), ("results", "0026_weekly_guide")]
    operations = [
        migrations.RunPython(limit_ddl_wait, migrations.RunPython.noop),
        migrations.CreateModel(name="ReviewExamReportProfile", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("enabled", models.BooleanField(default=True)),
            ("version", models.PositiveIntegerField(default=1)),
            ("question_types", models.JSONField(default=dict)),
            ("exam", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                                          related_name="review_report_profile", to="exams.exam")),
        ]),
    ]
