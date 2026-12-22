import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models

ACADEMY_MIGRATION_PHASE = "expand"
ACADEMY_MIGRATION_REASON = "Add an independent developer mail queue without changing source records."


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0065_owner_recovery'),
    ]

    operations = [
        migrations.CreateModel(
            name='DeveloperMailEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('kind', models.CharField(max_length=64)),
                ('key', models.CharField(max_length=128)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('available_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('claim_id', models.UUIDField(db_index=True, null=True)),
                ('attempts', models.PositiveIntegerField(default=0)),
                ('sent_at', models.DateTimeField(null=True)),
                ('tenant', models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='+', to='core.tenant')),
            ],
            options={
                'indexes': [models.Index(fields=['sent_at', 'available_at', 'id'], name='developer_mail_due')],
                'constraints': [models.UniqueConstraint(fields=('kind', 'key'), name='developer_mail_source')],
            },
        ),
    ]
