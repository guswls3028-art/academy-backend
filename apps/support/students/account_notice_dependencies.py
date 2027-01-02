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

def students_with_inflight_notices(*, tenant_id: int, student_ids: list[int]) -> set[int]:
    """Do not let an old queued credential arrive after a correction."""
    from apps.domains.enrollment.models import EnrollmentNoticeRecipient
    from apps.domains.messaging.models import ScheduledNotification

    blocked = set(EnrollmentNoticeRecipient.objects.filter(
        registration__tenant_id=tenant_id, student_id__in=student_ids, status="queued",
    ).values_list("student_id", flat=True))
    targets = {f"{role}:{pk}": pk for pk in student_ids for role in ("student", "parent")}
    pending = ScheduledNotification.objects.filter(
        tenant_id=tenant_id,
        trigger__in=("registration_approved_student", "registration_approved_parent",
                     "password_reset_student", "password_reset_parent"),
        status__in=[ScheduledNotification.Status.PENDING, ScheduledNotification.Status.DISPATCHING],
    ).values_list("payload__target_id", flat=True)
    for target in pending:
        key = ":".join(str(target).split(":")[:2])
        if key in targets:
            blocked.add(targets[key])
    return blocked
