from django.conf import settings
from django.db import models

from apps.api.common.models import TimestampModel
from apps.core.db import TenantQuerySet
from apps.core.models import Tenant


class PushSubscription(TimestampModel):
    """Web Push 구독 정보 — 테넌트 사용자 브라우저/PWA별 1건."""

    class AppScope(models.TextChoices):
        TEACHER = "teacher", "Teacher"
        PLATFORM = "platform", "Platform"

    objects = TenantQuerySet.as_manager()

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="push_subscriptions",
        db_index=True,
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_subscriptions",
    )
    endpoint = models.URLField(max_length=500)
    p256dh_key = models.CharField(max_length=200)
    auth_key = models.CharField(max_length=200)
    user_agent = models.CharField(max_length=300, blank=True, default="")
    app_scope = models.CharField(
        max_length=16,
        choices=AppScope.choices,
        default=AppScope.TEACHER,
        db_index=True,
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["tenant", "user"]),
            models.Index(
                fields=["tenant", "app_scope", "is_active"],
                name="teacher_push_scope_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "endpoint"],
                name="uniq_push_sub_user_endpoint",
            ),
        ]

    def __str__(self):
        return f"PushSub({self.user_id}, active={self.is_active})"


class PushNotificationConfig(TimestampModel):
    """선생님별 푸시 알림 수신 설정"""

    objects = TenantQuerySet.as_manager()

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name="push_notification_configs",
        db_index=True,
    )
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_notification_config",
    )
    student_registration = models.BooleanField(default=True)
    qna_new_question = models.BooleanField(default=True)
    exam_submission = models.BooleanField(default=True)
    clinic_booking = models.BooleanField(default=False)
    video_encoding_complete = models.BooleanField(default=True)

    class Meta:
        indexes = [
            models.Index(fields=["tenant", "user"]),
        ]

    def __str__(self):
        return f"PushConfig({self.user_id})"


class StudentPushDevice(TimestampModel):
    """Opt-in is specific to a student, tenant and browser subscription."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    student = models.ForeignKey("students.Student", on_delete=models.CASCADE)
    endpoint = models.URLField(max_length=500, unique=True)
    p256dh_key = models.CharField(max_length=200)
    auth_key = models.CharField(max_length=200)


class ChatPushDevice(models.Model):
    """Explicit opt-in. Students reuse their learning device keys, parents have their own."""

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    endpoint = models.URLField(max_length=500, unique=True)
    learning_device = models.OneToOneField(StudentPushDevice, null=True, on_delete=models.CASCADE)
    p256dh_key = models.CharField(max_length=200, blank=True)
    auth_key = models.CharField(max_length=200, blank=True)


class ChatPushDelivery(models.Model):
    """A pending signal only. Never snapshot message text, recipient names or device keys."""

    device = models.ForeignKey(ChatPushDevice, on_delete=models.CASCADE)
    message_id = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    claimed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["device", "message_id"], name="chat_push_per_device"),
        ]


class StudentReminder(TimestampModel):
    class State(models.TextChoices):
        SCHEDULED = "scheduled"
        RUNNING = "running"
        FINISHED = "finished"
        CANCELLED = "cancelled"
        FAILED = "failed"

    class Kind(models.TextChoices):
        HOMEWORK = "homework"
        EXAM = "exam"
        SURVEY = "survey"
        REPORT = "school-report"

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    # Server-derived object ID or canonical school report period. Never store the recipient roster here.
    target_key = models.CharField(max_length=128)
    teacher = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    send_at = models.DateTimeField(db_index=True)
    state = models.CharField(max_length=16, choices=State.choices, default=State.SCHEDULED)
    attempts = models.PositiveSmallIntegerField(default=0)
    selected_count = models.PositiveSmallIntegerField(null=True, editable=False)
    selection_claimed_at = models.DateTimeField(null=True, editable=False)

    @property
    def public_state(self):
        # Preclaim selected reminders: a legacy scheduler must never expand
        # the audience to the whole activity, or a legacy API replace it.
        if (
            self.state in (self.State.RUNNING, self.State.FINISHED)
            and self.selected_count is not None and self.selection_claimed_at is None
        ):
            if self.state == self.State.FINISHED and (self.attempts or self.deliveries.exists()):
                return self.state
            return self.State.SCHEDULED
        return self.state

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "kind", "target_key", "send_at"], condition=~models.Q(state="cancelled"),
                name="student_reminder_once",
            ),
            models.UniqueConstraint(
                fields=["tenant", "kind", "target_key"], condition=models.Q(state__in=["scheduled", "running"]),
                name="student_reminder_one_pending",
            ),
        ]


class StudentReminderSelection(models.Model):
    """Temporary selection. Delete on cancellation, completion or student archival."""

    reminder = models.ForeignKey(StudentReminder, on_delete=models.CASCADE, related_name="selection")
    student = models.ForeignKey("students.Student", on_delete=models.CASCADE, related_name="reminder_selections")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["reminder", "student"], name="student_reminder_selection_once"),
        ]


class StudentReminderDelivery(TimestampModel):
    """A receipt survives opt-out, without retaining the endpoint or encryption keys."""

    class State(models.TextChoices):
        READY = "ready"
        SENDING = "sending"
        ACCEPTED = "accepted"
        SKIPPED = "skipped"
        FAILED = "failed"

    reminder = models.ForeignKey(StudentReminder, on_delete=models.CASCADE, related_name="deliveries")
    device_id = models.PositiveBigIntegerField()
    state = models.CharField(max_length=12, choices=State.choices, default=State.READY)
    attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["reminder", "device_id"], name="student_reminder_per_device"),
        ]
