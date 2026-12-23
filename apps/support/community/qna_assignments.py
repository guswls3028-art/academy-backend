"""Tenant-local teaching scopes for private student questions."""

from apps.domains.enrollment.models import Enrollment
from apps.domains.lectures.models import Lecture


def routing_lectures(tenant, *, lock=False):
    lectures = Lecture.objects.filter(tenant=tenant, is_active=True, is_system=False).order_by("id")
    if lock:
        lectures = lectures.select_for_update(of=("self",), no_key=True)
    return lectures.values(
        "id", "title", "qna_owner__id", "qna_owner__membership_id", "qna_owner__updated_at",
    )


def active_question_enrollments(tenant):
    return Enrollment.objects.filter(
        tenant=tenant, status="ACTIVE", student__tenant=tenant, student__deleted_at__isnull=True,
        lecture__tenant=tenant, lecture__is_active=True, lecture__is_system=False,
    )
