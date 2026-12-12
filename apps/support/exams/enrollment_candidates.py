"""Materialize a legacy exam's eligible roster without shrinking it on first use."""

from django.db import transaction
from django.db.models import F


def linked_exam_roster_ids(
    *, tenant, exam_id: int, include_attendance: bool = False, enrollment_id: int | None = None,
) -> set[int]:
    from academy.adapters.db.django.repositories_enrollment import session_memberships_for_access

    if tenant is None:
        return set()
    exam_scope = {
        "session__exams__id": int(exam_id),
        "session__exams__tenant": tenant,
        "enrollment__status": "ACTIVE",
    }
    if enrollment_id is not None:
        exam_scope["enrollment_id"] = int(enrollment_id)
    memberships = session_memberships_for_access(tenant_id=tenant.pk).filter(**exam_scope)
    ids = set(memberships.values_list("enrollment_id", flat=True))
    if include_attendance:
        from apps.domains.attendance.models import Attendance

        eligible_attendance = Attendance.objects.filter(
            **exam_scope, tenant=tenant, session__lecture__tenant=tenant,
            enrollment__tenant=tenant, enrollment__student__tenant=tenant,
            enrollment__student__deleted_at__isnull=True, enrollment__lecture_id=F("session__lecture_id"),
        ).exclude(status="SECESSION")
        ids.update(eligible_attendance.values_list("enrollment_id", flat=True))
    return ids


def is_active_manual_answer_target(*, exam, tenant, enrollment_id: int) -> bool:
    """Check one student without fixing a legacy roster during a read or preview."""
    from apps.domains.exams.models import ExamEnrollment

    if tenant is None or exam.tenant_id != tenant.pk or exam.exam_type != exam.ExamType.REGULAR:
        return False
    targets = ExamEnrollment.objects.filter(exam_id=exam.pk)
    if targets.filter(
        enrollment_id=enrollment_id, enrollment__tenant=tenant, enrollment__status="ACTIVE",
        enrollment__student__tenant=tenant, enrollment__student__deleted_at__isnull=True,
        exam__sessions__lecture_id=F("enrollment__lecture_id"), exam__sessions__lecture__tenant=tenant,
    ).exists():
        return True
    if targets.exists():
        return False  # Never expand a teacher-selected subset.
    return enrollment_id in linked_exam_roster_ids(
        tenant=tenant, exam_id=exam.pk, include_attendance=True, enrollment_id=enrollment_id,
    )


@transaction.atomic
def ensure_legacy_exam_roster_candidate(
    *, tenant, exam_id: int, enrollment_id: int, include_attendance: bool = False,
) -> bool:
    from apps.domains.exams.models import Exam, ExamEnrollment

    if tenant is None:
        return False
    # Share the roster editor's exam lock. Callers that also lock submissions
    # must acquire their Exam -> Session scope before the submission row.
    exam = Exam.objects.select_for_update(no_key=True).filter(
        id=int(exam_id), tenant=tenant,
    ).first()
    if exam is None:
        return False
    targets = ExamEnrollment.objects.filter(exam=exam)
    if targets.exists():
        # A teacher-selected subset is authoritative, even when the requested
        # student is on a linked session roster. Never expand an existing list.
        return targets.filter(
            enrollment_id=int(enrollment_id), enrollment__tenant=tenant,
            enrollment__student__tenant=tenant, enrollment__status="ACTIVE",
            enrollment__student__deleted_at__isnull=True,
        ).exists()

    candidate_ids = linked_exam_roster_ids(
        tenant=tenant, exam_id=int(exam.id), include_attendance=include_attendance,
    )
    if int(enrollment_id) not in candidate_ids:
        return False
    if not include_attendance:
        # OMR's first selected student must satisfy its session-only fallback,
        # but freezing that roster must not remove attendance-only students'
        # existing right to view and enter scores for the same linked exam.
        candidate_ids = linked_exam_roster_ids(
            tenant=tenant, exam_id=int(exam.id), include_attendance=True,
        )
    # Existing attendance/enrollment writers may commit the same eligible pair
    # without taking the Exam lock. Keep their row and insert the rest of the
    # snapshot; a duplicate must not abort this student's OMR transaction.
    ExamEnrollment.objects.bulk_create([
        ExamEnrollment(exam_id=exam.id, enrollment_id=candidate_id)
        for candidate_id in sorted(candidate_ids)
    ], ignore_conflicts=True)
    return True
