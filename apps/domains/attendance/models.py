# PATH: apps/domains/attendance/models.py

import uuid

from django.conf import settings
from django.db import models
from apps.core.models import Tenant


class ClassAttendanceAlertRule(models.Model):
    lecture = models.OneToOneField("lectures.Lecture", on_delete=models.CASCADE)
    enabled = models.BooleanField(default=False)
    default_time = models.TimeField(null=True)
    activated_at = models.DateTimeField(null=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    version = models.PositiveIntegerField(default=0)


class ClassAttendanceAlertRun(models.Model):
    session = models.ForeignKey("lectures.Session", on_delete=models.CASCADE)
    # Zero is the session date, positive IDs are specific teaching dates.
    schedule_key = models.PositiveBigIntegerField(default=0)
    due_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True)
    error = models.CharField(max_length=250, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("session", "schedule_key"), name="unique_class_alert_run")]


class ClassAttendanceAlertDelivery(models.Model):
    session = models.ForeignKey("lectures.Session", on_delete=models.CASCADE)
    enrollment = models.ForeignKey("enrollment.Enrollment", on_delete=models.CASCADE)
    outbox = models.OneToOneField("messaging.ScheduledNotification", null=True, on_delete=models.SET_NULL)
    status = models.CharField(max_length=20)
    actor_id = models.PositiveBigIntegerField()
    schedule_id = models.PositiveBigIntegerField(null=True)
    automatic = models.BooleanField(default=False)
    current = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("session", "enrollment"), condition=models.Q(current=True),
                                               name="unique_class_alert_delivery")]


# ========================================================
# Attendance
# ========================================================

class Attendance(models.Model):
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="lecture_attendances",  # ✅ 변경 (충돌 방지)
        null=False,  # ✅ NOT NULL로 변경 (프로덕션 준비)
        blank=False,
        db_index=True,  # ✅ tenant_id 인덱스 추가
    )

    enrollment = models.ForeignKey(
        "enrollment.Enrollment",
        on_delete=models.CASCADE,
        related_name="attendances",
    )
    session = models.ForeignKey(
        "lectures.Session",
        on_delete=models.CASCADE,
        related_name="attendances",
    )

    status = models.CharField(
        max_length=20,
        choices=[
            ("UNSET", "미입력"),
            ("PRESENT", "출석"),
            ("LATE", "지각"),
            ("ONLINE", "온라인"),
            ("SUPPLEMENT", "보강"),
            ("EARLY_LEAVE", "조퇴"),
            ("ABSENT", "결석"),
            ("RUNAWAY", "출튀"),
            ("MATERIAL", "자료"),
            ("INACTIVE", "부재"),
            ("SECESSION", "탈퇴"),
        ],
        default="UNSET",
    )

    attended_section = models.ForeignKey(
        "lectures.Section",
        on_delete=models.SET_NULL,
        related_name="attendances",
        null=True,
        blank=True,
        help_text="실제 출석한 반 (section_mode=true). null이면 반 무관.",
    )

    memo = models.TextField(blank=True)
    planned_arrival_date = models.DateField(
        null=True,
        blank=True,
        help_text="보강 학생의 예정 등원 날짜. 값이 있을 때 등원 예정으로 집계한다.",
    )
    planned_arrival_time = models.TimeField(
        null=True,
        blank=True,
        help_text="보강 학생의 예정 등원 시간. 날짜만 정해진 경우 비워둘 수 있다.",
    )
    recorded_at = models.DateTimeField(auto_now_add=True)
    qr_checked_in_at = models.DateTimeField(null=True, blank=True)
    # Only bulk_set_present assigns a batch. Migration 0008 also guards older writers.
    bulk_present_batch = models.UUIDField(null=True, editable=False)

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "recorded_at"]),  # ✅ 복합 인덱스 추가
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "enrollment", "session"],
                name="unique_attendance_per_tenant_session",
            ),
        ]

    def __str__(self):
        return f"{self.enrollment.student.name} / {self.session.title} / {self.status}"


class AttendanceQrPoint(models.Model):
    """Revocable, reusable sign; never embeds student identity or grants membership."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    label = models.CharField(max_length=100)
    kind = models.CharField(max_length=10, choices=[("class", "수업"), ("clinic", "클리닉")])
    lecture = models.ForeignKey("lectures.Lecture", null=True, blank=True, on_delete=models.CASCADE)
    location = models.CharField(max_length=100, blank=True, default="")
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]
        constraints = [
            models.CheckConstraint(
                condition=(models.Q(kind="class", lecture__isnull=False, location="")
                           | models.Q(kind="clinic", lecture__isnull=True)),
                name="attendance_qr_valid_scope",
            ),
        ]
