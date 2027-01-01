"""No backfill. The new writer alone gives its attempts an empty record."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("results", "0035_school_report_photo")]

    operations = [
        migrations.AddField(
            model_name="examattempt",
            name="sitting_record",
            field=models.JSONField(null=True, editable=False),
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.AlterField(
                    model_name="examattempt",
                    name="sitting_record",
                    field=models.JSONField(null=True, default=dict, editable=False),
                ),
            ],
        ),
    ]
