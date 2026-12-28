"""Recheck the stored class, current checked status, consent and parent before provider admission."""

from apps.core.services.jsw_academy import default_recipient
from apps.domains.attendance.models import Attendance, ClassAttendanceAlertDelivery, ClassAttendanceAlertRule
from django.db.models import F
from apps.domains.results.services.weekly_guide_access import guide_membership, weekly_guide_enabled
from apps.domains.enrollment.models import SessionEnrollment
from apps.shared.utils.student_contact import student_contact_phone


def class_attendance_delivery_is_current(data, tenant_id, business_key):
    record = (
        ClassAttendanceAlertDelivery.objects.filter(
            current=True,
            outbox__tenant_id=tenant_id,
            outbox__business_idempotency_key=business_key,
            session__lecture__tenant_id=tenant_id,
            session__lecture__is_active=True,
            session__lecture__is_system=False,
            enrollment__tenant_id=tenant_id,
            enrollment__status="ACTIVE",
            enrollment__student__tenant_id=tenant_id,
            enrollment__student__deleted_at__isnull=True,
        )
        .select_related("session__lecture__tenant", "enrollment__student", "outbox")
        .first()
    )
    if not record:
        return False
    session = record.session
    tenant = session.lecture.tenant
    student = record.enrollment.student
    role = default_recipient(tenant)
    if (
        str(data.get("target_id")) != str(student.pk)
        or record.enrollment.lecture_id != session.lecture_id
        or data.get("origin_type") != "class_attendance_alert"
        or str(data.get("origin_id")) != str(session.pk)
        or data.get("target_type") != role
        or data.get("to") != student_contact_phone(student, role, student_first=role == "student")
        or data.get("event_type") != record.outbox.trigger
        or session.session_type != "REGULAR"
        or (session.section_id and session.section.section_type == "CLINIC")
        or not weekly_guide_enabled(tenant)
        or not guide_membership(tenant, record.actor_id)
    ):
        return False
    if (
        record.automatic
        and not ClassAttendanceAlertRule.objects.filter(
            lecture=session.lecture, enabled=True, actor_id=record.actor_id
        ).exists()
    ):
        return False
    roster = SessionEnrollment.objects.filter(
        tenant=tenant, session=session, enrollment_id=record.enrollment_id, enrollment__lecture=session.lecture
    )
    selected = record.schedule_id
    if selected in (0, "0"):
        roster = roster.filter(schedule_membership__isnull=True)
    elif selected is not None:
        roster = roster.filter(
            schedule_membership__schedule_id=selected, schedule_membership__schedule__session_id=F("session_id")
        )
    if not roster.exists():
        return False
    return Attendance.objects.filter(
        tenant=tenant, enrollment_id=record.enrollment_id, session=session, status=record.status
    ).exists()


def assert_class_attendance_delivery_active(data, tenant_id, business_key):
    if class_attendance_delivery_is_current(data, tenant_id, business_key):
        return
    # This function is called under the worker's delivery claim and before the
    # provider call. Preserve the failed occurrence and permit a new staff preview.
    ClassAttendanceAlertDelivery.objects.filter(
        outbox__tenant_id=tenant_id,
        outbox__business_idempotency_key=business_key,
        current=True,
    ).update(current=False)
    raise ValueError("class_attendance_recipient_changed")
