from django.db import models


class OwnerRecovery(models.Model):
    """Operator-confirmed contact and at most one unconsumed proof per owner."""

    membership = models.OneToOneField(
        "core.TenantMembership", on_delete=models.CASCADE, primary_key=True,
        related_name="recovery",
    )
    contact_key = models.CharField(max_length=64)
    challenge = models.UUIDField(null=True, unique=True)
    proof = models.CharField(max_length=64, blank=True)
    expires_at = models.DateTimeField(null=True)
    tries_left = models.PositiveSmallIntegerField(default=0)
    sent_at = models.DateTimeField(null=True)
    window_start = models.DateTimeField(null=True)
    window_count = models.PositiveSmallIntegerField(default=0)
