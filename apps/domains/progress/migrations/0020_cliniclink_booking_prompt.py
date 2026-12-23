from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("progress", "0019_homework_file_decision_parent_delete")]
    operations = [
        migrations.AddField(
            model_name="cliniclink", name="booking_prompt",
            field=models.JSONField(blank=True, editable=False, null=True),
        ),
    ]
