"""Cross-domain dependencies for deferred student account notices."""

from __future__ import annotations

from typing import Any

from django.db.models import Q


def send_welcome_messages(**kwargs: Any) -> Any:
    from apps.domains.messaging.services import send_welcome_messages as _send

    return _send(**kwargs)


def active_student_enrollment_exists(*, tenant_id: int, student_id: int) -> bool:
    from apps.domains.enrollment.models import Enrollment

    return Enrollment.objects.filter(
        tenant_id=tenant_id, student_id=student_id, student__tenant_id=tenant_id,
        lecture__tenant_id=tenant_id, lecture__is_system=False, status="ACTIVE",
    ).exists()


def active_student_account_outbox_exists(*, tenant_id: int, student_id: int) -> bool:
    from apps.domains.messaging.models import ScheduledNotification

    return (
        ScheduledNotification.objects.filter(
            status__in=[
                ScheduledNotification.Status.PENDING,
                ScheduledNotification.Status.DISPATCHING,
            ],
            payload__target_type="account",
            payload__target_id=f"student:{student_id}",
        )
        .filter(
            Q(payload__source_tenant_id=tenant_id)
            | Q(payload__source_tenant_id=str(tenant_id))
        )
        .exists()
    )


def correction_notice_state(*, tenant_id: int, student_ids: list[int], since):
    """Keep deliberate skips separate from notices that were already admitted."""
    from apps.domains.enrollment.models import EnrollmentNoticeRecipient
    from apps.domains.messaging.models import NotificationLog, ScheduledNotification

    blocked, skipped, admitted = set(), set(), set()
    decisions = EnrollmentNoticeRecipient.objects.filter(
        registration__tenant_id=tenant_id, student_id__in=student_ids,
    ).values_list("student_id", "role", "status")
    for pk, role, status in decisions:
        if status == "queued":
            blocked.add(pk)
        elif status == "skipped":
            skipped.add((pk, role))
        elif status == "admitted":
            admitted.add((pk, role))

    targets = {f"{role}:{pk}": (pk, role) for pk in student_ids for role in ("student", "parent")}
    triggers = ("registration_approved_student", "registration_approved_parent",
                "password_reset_student", "password_reset_parent")
    outboxes = ScheduledNotification.objects.filter(
        tenant_id=tenant_id, trigger__in=triggers, created_at__gte=since,
    ).values_list("payload__target_id", "status")
    logs = NotificationLog.objects.filter(
        source_tenant_id=tenant_id, notification_type__in=triggers, sent_at__gte=since, target_type="account",
    ).values_list("target_id", "status")
    for records in (outboxes, logs):
        for target, status in records:
            # Historical target IDs can carry a suffix. Never return it.
            pair = targets.get(":".join(str(target).split(":")[:2]))
            if pair and status in ("pending", "dispatching", "processing", "sending", "retryable_failed"):
                blocked.add(pair[0])
            if pair and status == "sent":
                admitted.add(pair)
    return blocked, skipped - admitted, admitted
