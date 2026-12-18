from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('landing_public', '0014_publicvideo_youtube_statistics'),
    ]

    operations = [
        migrations.AddField(
            model_name='publicresourcepost',
            name='article_url',
            field=models.URLField(blank=True, max_length=2048, null=True),
        ),
        # Choices are Django metadata. The varchar(20) column stays unchanged.
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.AlterField(
                    model_name='publicresourcepost',
                    name='category',
                    field=models.CharField(
                        choices=[('matchup', '매치업'), ('analysis', '분석자료'), ('press', '언론 기사')],
                        max_length=20,
                    ),
                ),
            ],
        ),
    ]
