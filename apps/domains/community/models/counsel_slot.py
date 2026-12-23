from uuid import uuid4

from django.conf import settings
from django.db import models


class CounselSlot(models.Model):
    """One immutable teacher interval. Closing and reopening use distinct slots."""

    tenant = models.ForeignKey("core.Tenant", on_delete=models.CASCADE, related_name="+")
    teacher = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    location = models.CharField(max_length=120, blank=True)
    closed_at = models.DateTimeField(null=True)
    version = models.UUIDField(default=uuid4, editable=False)

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "starts_at"], name="counsel_calendar"),
            models.Index(fields=["tenant", "teacher", "starts_at"], name="counsel_teacher_time"),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(ends_at__gt=models.F("starts_at")), name="counsel_positive_time"),
        ]


class CounselBooking(models.Model):
    tenant = models.ForeignKey("core.Tenant", on_delete=models.CASCADE, related_name="+")
    slot = models.ForeignKey(CounselSlot, on_delete=models.CASCADE, related_name="bookings")
    student = models.ForeignKey("students.Student", on_delete=models.CASCADE, related_name="counsel_bookings")
    series_id = models.UUIDField(default=uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    cancelled_at = models.DateTimeField(null=True)
    cancellation_reason = models.CharField(max_length=20, blank=True)

    class Meta:
        indexes = [models.Index(fields=["tenant", "student", "cancelled_at"], name="counsel_student_current")]
        constraints = [
            models.UniqueConstraint(
                fields=["slot"], condition=models.Q(cancelled_at__isnull=True), name="counsel_one_active_booking",
            ),
        ]
