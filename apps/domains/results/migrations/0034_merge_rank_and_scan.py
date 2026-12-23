"""Join independent score rank fields and the scan publication table."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("results", "0033_reported_score_ranks"),
        ("results", "0033_scan_publication"),
    ]
    operations = []
