"""One recovery action per deleted question or answer thread."""

from django.conf import settings
from django.db import models


class VisibleContentManager(models.Manager):
    """Keep trash out of normal reads, reverse FK access and locked writes."""

    def get_queryset(self):
        return super().get_queryset().filter(trash_id__isnull=True)


class QnaTrashEntry(models.Model):
    tenant = models.ForeignKey("core.Tenant", on_delete=models.CASCADE)
    post = models.ForeignKey("community.PostEntity", on_delete=models.CASCADE, related_name="+")
    reply = models.ForeignKey("community.PostReply", null=True, on_delete=models.CASCADE, related_name="+")
    deleted_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    by_staff = models.BooleanField()
    deleted_at = models.DateTimeField(auto_now_add=True)
    restored_at = models.DateTimeField(null=True)
    restored_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        indexes = [
            models.Index(
                fields=["tenant", "by_staff", "-id"],
                condition=models.Q(restored_at__isnull=True), name="community_qna_trash_active",
            ),
        ]
