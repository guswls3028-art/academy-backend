from django.conf import settings
from django.db import models


class ResourceFolder(models.Model):
    tenant = models.ForeignKey("core.Tenant", on_delete=models.CASCADE)
    name = models.CharField(max_length=60)
    identity_key = models.CharField(max_length=180)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["tenant", "identity_key"], name="community_folder_name_uniq"),
        ]


class ResourceReader(models.Model):
    # A parent's selected child and the active account are both part of identity.
    student = models.ForeignKey("students.Student", on_delete=models.CASCADE)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    actor_role = models.CharField(max_length=8)

    class Meta:
        abstract = True


class ResourceRead(ResourceReader):
    post = models.ForeignKey("community.PostEntity", on_delete=models.CASCADE)
    read_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["post", "student", "actor", "actor_role"], name="community_resource_read_uniq",
            ),
        ]


class ResourceUse(ResourceReader):
    attachment = models.ForeignKey("community.PostAttachment", on_delete=models.CASCADE)
    preview_count = models.PositiveIntegerField(default=0)
    download_count = models.PositiveIntegerField(default=0)
    last_preview_at = models.DateTimeField(null=True)
    last_download_at = models.DateTimeField(null=True)
    last_at = models.DateTimeField()
    watermark_code = models.CharField(max_length=16, null=True)
    recent_downloads = models.JSONField(default=list)
    unusual = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["attachment", "student", "actor", "actor_role"], name="community_resource_use_uniq",
            ),
        ]
