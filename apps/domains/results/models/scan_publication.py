from django.db import models

from apps.api.common.models import BaseModel


class ScanPublication(BaseModel):
    """One explicit staff decision for one reviewed paper. No duplicate scan or file URL."""

    result = models.OneToOneField("results.Result", on_delete=models.CASCADE, related_name="+")
    reviewed_source = models.CharField(max_length=64)
    revision = models.UUIDField()
    published = models.BooleanField()
    reviewed_by_id = models.PositiveBigIntegerField()

    class Meta:
        db_table = "results_scan_publication"
