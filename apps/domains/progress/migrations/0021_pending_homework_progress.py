import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models

ACADEMY_MIGRATION_PHASE = "expand"


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0068_program_uses_legacy_contract_price'),
        ('enrollment', '0004_registration_notice_receipts'),
        ('lectures', '0011_lecture_schedule_defaults'),
        ('progress', '0020_cliniclink_booking_prompt'),
    ]

    operations = [
        migrations.CreateModel(
            name='PendingHomeworkProgress',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('revision', models.UUIDField(default=uuid.uuid4, editable=False)),
                ('pending_since', models.DateTimeField(auto_now_add=True)),
                ('due_at', models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ('failures', models.PositiveIntegerField(default=0)),
                ('enrollment', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to='enrollment.enrollment')),
                ('session', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to='lectures.session')),
                ('tenant', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to='core.tenant')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('tenant', 'enrollment', 'session'), name='pending_homework_progress_scope')],
            },
        ),
    ]
