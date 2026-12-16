"""Durable, owner-scoped PDF conversions. The Tools job remains the result authority."""
import uuid

from django.conf import settings
from django.db import models


class PptBatch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey("core.Tenant", on_delete=models.CASCADE)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    request_id = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    check_at = models.DateTimeField(null=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["tenant", "owner", "request_id"], name="ppt_owner_request"),
        ]
        indexes = [
            models.Index(fields=["tenant", "owner", "-created_at"], name="ppt_owner_history"),
        ]


class PptBatchItem(models.Model):
    # Before submission the opaque ID is an upload token, never an arbitrary storage key.
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant = models.ForeignKey("core.Tenant", on_delete=models.CASCADE)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    batch = models.ForeignKey(PptBatch, on_delete=models.CASCADE, null=True, related_name="items")
    position = models.PositiveSmallIntegerField(null=True)
    filename = models.CharField(max_length=255)
    size = models.PositiveIntegerField()
    source_expires_at = models.DateTimeField(null=True, db_index=True)
    options = models.JSONField(default=dict)
    status = models.CharField(max_length=12, default="UPLOADING")
    job_id = models.CharField(max_length=64, blank=True)
    attempt = models.PositiveIntegerField(default=0)
    slide_count = models.PositiveIntegerField(null=True)
    mode = models.CharField(max_length=16, blank=True)

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(fields=["batch", "position"], name="ppt_batch_position"),
            models.UniqueConstraint(fields=["batch"], condition=models.Q(status="RUNNING"), name="ppt_batch_one_active"),
        ]

    @property
    def source_key(self):
        return f"tenants/{self.tenant_id}/tools/ppt/tmp/{self.id.hex}/source.pdf"
