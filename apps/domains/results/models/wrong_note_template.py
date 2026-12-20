from django.db import models


class WrongNoteTemplate(models.Model):
    """Immutable shared layout, bound to one academy even during asynchronous retries."""

    tenant = models.ForeignKey("core.Tenant", on_delete=models.CASCADE)
    name = models.CharField(max_length=64)
    kind = models.CharField(max_length=8, choices=[("design", "기본 양식"), ("pdf", "PDF"), ("hwpx", "한글")])
    settings = models.JSONField(default=dict)
    file_sha256 = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    archived_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "results_wrong_note_template"
        constraints = [
            models.UniqueConstraint(fields=("tenant", "name"), condition=models.Q(archived_at__isnull=True),
                                    name="unique_active_wrong_note_template"),
        ]

    @property
    def file_key(self):
        if not self.pk or self.kind not in {"pdf", "hwpx"}:
            raise ValueError("등록된 파일이 없습니다.")
        return f"tenants/{self.tenant_id}/results/wrong-notes/forms/{self.pk}-{self.file_sha256}.{self.kind}"
