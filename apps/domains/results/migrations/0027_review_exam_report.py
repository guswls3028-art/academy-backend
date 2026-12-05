import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("exams", "0029_default_essay_score_marks"), ("results", "0026_weekly_guide")]
    operations = [
        migrations.CreateModel(name="ReviewExamReportProfile", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("enabled", models.BooleanField(default=True)),
            ("version", models.PositiveIntegerField(default=1)),
            ("question_types", models.JSONField(default=dict)),
            ("exam", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                                          related_name="review_report_profile", to="exams.exam")),
        ]),
    ]
