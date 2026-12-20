import django.db.models.deletion
from django.db import migrations, models


ACADEMY_MIGRATION_PHASE = "expand"
ACADEMY_MIGRATION_REASON = "Create tenant-scoped chat room, message and read cursor tables."


def limit_ddl_wait(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '5s'")
            cursor.execute("SET LOCAL statement_timeout = '30s'")


class Migration(migrations.Migration):

    dependencies = [
        ('community', '0025_school_report_collection'),
        ('core', '0064_clinic_booking_cutoff_and_recipient'),
        ('lectures', '0011_lecture_schedule_defaults'),
    ]

    operations = [
        migrations.RunPython(limit_ddl_wait, migrations.RunPython.noop),
        migrations.CreateModel(
            name='ReviewChatRoom',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('key', models.CharField(max_length=80)),
                ('first', models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='+', to='core.tenantmembership')),
                ('lecture', models.ForeignKey(null=True, on_delete=django.db.models.deletion.RESTRICT, related_name='+', to='lectures.lecture')),
                ('second', models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='+', to='core.tenantmembership')),
                ('section', models.ForeignKey(null=True, on_delete=django.db.models.deletion.RESTRICT, related_name='+', to='lectures.section')),
                ('tenant', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to='core.tenant')),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("tenant", "key"), name="review_chat_room_key")]},
        ),
        migrations.CreateModel(
            name='ReviewChatRead',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('last_read_id', models.PositiveBigIntegerField(default=0)),
                ('member', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to='core.tenantmembership')),
                ('room', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to='community.reviewchatroom')),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("room", "member"), name="review_chat_reader")]},
        ),
        migrations.CreateModel(
            name='ReviewChatMessage',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('client_id', models.UUIDField()),
                ('body', models.TextField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('sender', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to='core.tenantmembership')),
                ('room', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='messages', to='community.reviewchatroom')),
            ],
            options={
                "indexes": [models.Index(fields=["room", "id"], name="review_chat_room_message")],
                "constraints": [models.UniqueConstraint(fields=("room", "sender", "client_id"), name="review_chat_send_once")],
            },
        ),
        migrations.RunPython(migrations.RunPython.noop, limit_ddl_wait),
    ]
