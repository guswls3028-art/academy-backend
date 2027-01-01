"""Only the ORM default changes. Never rewrite an existing policy or set a DB default."""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("progress", "0022_pending_progress_parent_delete"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.AlterField(
                    model_name="progresspolicy",
                    name="exam_start_session_order",
                    field=models.PositiveIntegerField(default=1),
                ),
                migrations.AlterField(
                    model_name="progresspolicy",
                    name="homework_start_session_order",
                    field=models.PositiveIntegerField(default=1),
                ),
            ],
        ),
    ]
