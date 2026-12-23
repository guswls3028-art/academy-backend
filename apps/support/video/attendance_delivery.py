"""Enrollment, attendance and profile boundaries for general course videos."""

from django.db.models import Q

from academy.adapters.db.django.repositories_enrollment import session_memberships_for_access
from apps.domains.attendance.models import Attendance
from apps.domains.enrollment.models import Enrollment
from apps.domains.students.ordering import student_name_codepoint_ordering


def delivery_statuses():
    return [
        {"value": value, "label": label}
        for value, label in Attendance._meta.get_field("status").choices if value != "SECESSION"
    ]


def delivery_enrollments(tenant, session):
    members = session_memberships_for_access(tenant_id=tenant.pk).filter(session=session)
    return list(Enrollment.objects.filter(
        pk__in=members.values("enrollment_id"), tenant=tenant, status="ACTIVE", lecture=session.lecture,
        student__tenant=tenant, student__deleted_at__isnull=True,
    ).select_related("student").order_by(*student_name_codepoint_ordering(
        ("student__name", "student_id", "id"), name_field="student__name",
    )))


def delivery_attendance(tenant, session_ids, enrollment_ids):
    return {
        (sid, eid): value
        for sid, eid, value in Attendance.objects.filter(
            tenant=tenant, session_id__in=session_ids, enrollment_id__in=enrollment_ids,
        ).values_list("session_id", "enrollment_id", "status")
    }


def valid_override_targets(tenant, video, ids):
    """A preference alone cannot restore a missing session membership."""
    if video.tenant_id != tenant.pk or (video.session and video.session.lecture.tenant_id != tenant.pk):
        return False
    scope = Q(lecture_id=video.session.lecture_id) if video.session else Q(pk__in=[])
    if video.visibility == video.Visibility.PUBLIC:
        scope |= Q(lecture__is_system=True)
    return Enrollment.objects.filter(
        scope, pk__in=ids, tenant=tenant, lecture__tenant=tenant, student__tenant=tenant,
        student__deleted_at__isnull=True,
    ).count() == len(ids)
