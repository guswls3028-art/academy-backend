from django.db import migrations, models

ACADEMY_MIGRATION_PHASE = "expand"
ACADEMY_MIGRATION_REASON = "퇴원 보관 안내만 갱신한다. 기존 열의 형식과 데이터는 바꾸지 않는다."


class Migration(migrations.Migration):
    dependencies = [("students", "0022_student_deleted_identifier_storage")]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.AlterField(
                    model_name="student",
                    name="deleted_at",
                    field=models.DateTimeField(
                        blank=True, db_index=True, null=True, help_text="퇴원 보관 일시. 명시적으로 영구 삭제할 때까지 보관",
                    ),
                ),
            ],
        ),
    ]
