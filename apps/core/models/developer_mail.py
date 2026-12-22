from django.db import models
from django.utils import timezone


class DeveloperMailEvent(models.Model):
    """One durable delivery per source event. Never store customer text here."""

    tenant = models.ForeignKey("core.Tenant", on_delete=models.CASCADE, null=True, related_name="+")
    kind = models.CharField(max_length=64)
    key = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)
    available_at = models.DateTimeField(default=timezone.now)
    claim_id = models.UUIDField(null=True, db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    sent_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["kind", "key"], name="developer_mail_source"),
        ]
        indexes = [
            models.Index(fields=["sent_at", "available_at", "id"], name="developer_mail_due"),
        ]
