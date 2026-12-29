"""Originals are evidence, never inferred grade records."""

import uuid

from django.db import models

from apps.core.db import TenantQuerySet


class ReportScope(models.Model):
    tenant = models.ForeignKey("core.Tenant", on_delete=models.CASCADE)
    student = models.ForeignKey("students.Student", on_delete=models.CASCADE)
    academic_year = models.PositiveSmallIntegerField()
    semester = models.PositiveSmallIntegerField()
    exam_round = models.CharField(max_length=10)
    created_at = models.DateTimeField(auto_now_add=True)
    objects = TenantQuerySet.as_manager()

    class Meta:
        abstract = True


class ReportPhotoGrant(ReportScope):
    # Only the provider gets the bearer credential. Never store it in the outbox.
    digest = models.CharField(max_length=64, unique=True, editable=False)
    business_key = models.CharField(max_length=255, unique=True)
    recipient_user_id = models.PositiveBigIntegerField()
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True)


class SchoolReportPhoto(ReportScope):
    evidence_file = models.OneToOneField("inventory.InventoryFile", on_delete=models.CASCADE)
    origin = models.CharField(max_length=12)
    ocr_attempt = models.UUIDField(default=uuid.uuid4)
    ocr_requested_at = models.DateTimeField(auto_now_add=True)
    ocr_status = models.CharField(max_length=10, default="pending")
    ocr_text = models.TextField(default="", blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "student", "academic_year", "semester", "exam_round"],
                name="unique_student_report_photo",
            ),
        ]
