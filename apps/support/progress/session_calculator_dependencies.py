"""Cross-domain read helpers for session progress calculation."""

from __future__ import annotations


def get_result_attempt_models():
    from apps.domains.results.models import ExamAttempt, Result

    return Result, ExamAttempt


def pending_omr_result_ids(results):
    from apps.domains.results.services.omr_subjective_completion import (
        pending_omr_result_ids as resolve_pending,
    )

    return resolve_pending(results)


def get_exam_model():
    from apps.domains.exams.models import Exam

    return Exam


def get_exam_ids_for_session(session) -> list[int]:
    from apps.domains.results.utils.session_exam import (
        get_exam_ids_for_session as get_ids,
    )

    return get_ids_for_session_as_ints(get_ids(session))


def get_target_exam_ids_for_session_enrollment(*, session, enrollment_id: int) -> list[int]:
    """Return only exams that apply to this enrollment in the session.

    Legacy exams without any explicit ``ExamEnrollment`` rows continue to use
    the session roster. Once an exam has an explicit target list, that list is
    authoritative and non-target students must not inherit the exam merely
    because they attend the same session.
    """
    from apps.domains.exams.models import ExamEnrollment
    from apps.domains.results.utils.session_exam import get_exam_ids_for_session

    exam_ids = get_ids_for_session_as_ints(get_exam_ids_for_session(session))
    if not exam_ids:
        return []

    explicit_rows = list(
        ExamEnrollment.objects.filter(exam_id__in=exam_ids)
        .values_list("exam_id", "enrollment_id")
    )
    return target_exam_ids_from_rows(
        exam_ids=exam_ids, explicit_rows=explicit_rows, enrollment_id=enrollment_id,
    )


def target_exam_ids_from_rows(*, exam_ids, explicit_rows, enrollment_id: int) -> list[int]:
    """Canonical explicit/legacy membership for ORM and bounded snapshot readers."""
    explicitly_targeted_exam_ids = {int(exam_id) for exam_id, _ in explicit_rows}
    enrollment_exam_ids = {
        int(exam_id)
        for exam_id, row_enrollment_id in explicit_rows
        if int(row_enrollment_id) == int(enrollment_id)
    }
    return [
        exam_id
        for exam_id in exam_ids
        if exam_id not in explicitly_targeted_exam_ids
        or exam_id in enrollment_exam_ids
    ]


def get_exam_target_enrollment_pairs_for_session(
    *,
    session,
    enrollment_ids: list[int] | set[int],
) -> set[tuple[int, int]]:
    """Return canonical ``(enrollment_id, exam_id)`` target pairs for a session."""
    from apps.domains.results.utils.session_exam import get_exam_ids_for_session

    exam_ids = get_ids_for_session_as_ints(get_exam_ids_for_session(session))
    return get_exam_target_enrollment_pairs_by_session(
        exam_ids_by_session={session.id: exam_ids},
        enrollment_ids_by_session={session.id: enrollment_ids},
    )[session.id]


def get_exam_target_enrollment_pairs_by_session(*, exam_ids_by_session, enrollment_ids_by_session):
    """Resolve already-scoped live exams without repeating target reads per session.

    Explicit targeting is exam-wide, including assignments outside this child's
    roster. Only exams with no explicit assignments use the session roster.
    """
    from apps.domains.exams.models import ExamEnrollment

    exam_ids = {int(eid) for ids in exam_ids_by_session.values() for eid in ids}
    rosters = {sid: {int(eid) for eid in ids} for sid, ids in enrollment_ids_by_session.items()}
    roster_ids = {eid for ids in rosters.values() for eid in ids}
    if not exam_ids or not roster_ids:
        return {sid: set() for sid in exam_ids_by_session}
    explicit_rows = list(
        ExamEnrollment.objects.filter(
            exam_id__in=exam_ids,
            enrollment_id__in=roster_ids,
        ).values_list("enrollment_id", "exam_id")
    )
    explicitly_targeted_exam_ids = set(
        ExamEnrollment.objects.filter(exam_id__in=exam_ids)
        .values_list("exam_id", flat=True)
        .distinct()
    )
    explicit_by_exam = {}
    for enrollment_id, exam_id in explicit_rows:
        explicit_by_exam.setdefault(int(exam_id), set()).add(int(enrollment_id))
    result = {}
    for sid, ids in exam_ids_by_session.items():
        roster = rosters.get(sid, set())
        pairs = set()
        for exam_id in ids:
            targets = roster.intersection(explicit_by_exam.get(exam_id, ())) if exam_id in explicitly_targeted_exam_ids else roster
            pairs.update((eid, int(exam_id)) for eid in targets)
        result[sid] = pairs
    return result


def get_ids_for_session_as_ints(exam_ids) -> list[int]:
    return [int(exam_id) for exam_id in exam_ids]


def current_scored_session(*, tenant_id: int, session_id: int, enrollment_id: int):
    """Identify one current first-score scope for a read-only rollback comparison."""
    from django.db.models import F

    from apps.domains.attendance.models import Attendance
    from apps.domains.homework_results.models import HomeworkScore

    source = HomeworkScore.objects.filter(
        enrollment_id=enrollment_id, session_id=session_id, attempt_index=1,
        session__lecture__tenant_id=tenant_id, enrollment__tenant_id=tenant_id,
        enrollment__lecture_id=F("session__lecture_id"), enrollment__status="ACTIVE",
        enrollment__student__tenant_id=tenant_id, enrollment__student__deleted_at__isnull=True,
        enrollment__session_enrollments__tenant_id=tenant_id,
        enrollment__session_enrollments__session_id=session_id,
        homework__tenant_id=tenant_id, homework__session_id=session_id,
    ).exclude(homework__meta__removed_from_session_at__isnull=False).select_related("session__lecture").only(
        "pk", "session__session_type", "session__regular_order", "session__order", "session__lecture__tenant_id",
    ).order_by("pk").first()
    if source is None or Attendance.objects.filter(
        tenant_id=tenant_id, enrollment_id=enrollment_id, session_id=session_id, status="SECESSION",
    ).exists():
        return None
    return source.session


def homework_score_passed(*, enrollment_id: int, session) -> bool:
    """Every current assignment needs a passing first attempt; keep legacy history usable."""
    pair = (enrollment_id, session.pk)
    return pair not in failed_homework_score_pairs(
        tenant_id=session.lecture.tenant_id, pairs={pair},
    )


def failed_homework_score_pairs(*, tenant_id: int, pairs: set[tuple[int, int]]) -> set[tuple[int, int]]:
    """Read the same first attempts for a single calculation and a pending roster."""
    from collections import defaultdict

    from django.db.models import F

    from apps.domains.homework.models import HomeworkAssignment
    from apps.domains.homework_results.models import HomeworkScore

    if not pairs:
        return set()
    scope = {
        "enrollment_id__in": {eid for eid, _ in pairs},
        "enrollment__tenant_id": tenant_id,
        "enrollment__lecture_id": F("session__lecture_id"),
        "session_id__in": {sid for _, sid in pairs},
        "session__lecture__tenant_id": tenant_id,
        "homework__tenant_id": tenant_id,
        "homework__session_id": F("session_id"),
    }

    def by_pair(rows):
        grouped = defaultdict(set)
        for eid, sid, hid in rows.filter(**scope).exclude(
            homework__meta__removed_from_session_at__isnull=False,
        ).values_list("enrollment_id", "session_id", "homework_id"):
            if (eid, sid) in pairs:
                grouped[eid, sid].add(hid)
        return grouped

    assigned = by_pair(HomeworkAssignment.objects.filter(tenant_id=tenant_id))
    passing = by_pair(HomeworkScore.objects.filter(attempt_index=1, passed=True))
    return {pair for pair in pairs if not passing[pair] or not assigned[pair].issubset(passing[pair])}


def homework_teacher_approval_passed(*, enrollment_id: int, session) -> bool:
    """Read the same teacher decision as the homework inspection UI, without writing scores."""
    from apps.domains.homework.models import HomeworkAssignment
    from apps.domains.homework_results.models import HomeworkScore
    from apps.domains.progress.models import AssessmentCorrection

    tenant_id = session.lecture.tenant_id
    target_scope = {
        "enrollment_id": enrollment_id,
        "enrollment__tenant_id": tenant_id,
        "enrollment__lecture_id": session.lecture_id,
        "session_id": session.id,
        "homework__tenant_id": tenant_id,
        "homework__session_id": session.id,
    }
    assigned_ids = set(
        HomeworkAssignment.objects.filter(tenant_id=tenant_id, **target_scope)
        .exclude(homework__meta__removed_from_session_at__isnull=False)
        .values_list("homework_id", flat=True)
    )
    legacy_approvals = dict(
        HomeworkScore.objects.filter(attempt_index=1, **target_scope)
        .exclude(homework__meta__removed_from_session_at__isnull=False)
        .values_list("homework_id", "teacher_approved")
    )
    # Only current assignments are actionable in the teacher completion UI.
    # With no assignments, retain the legacy any-approved first-attempt contract.
    target_ids = assigned_ids or legacy_approvals.keys()
    if not target_ids:
        return False

    decisions = dict(
        AssessmentCorrection.objects.filter(
            tenant_id=tenant_id,
            enrollment_id=enrollment_id,
            session_id=session.id,
            source_type=AssessmentCorrection.SourceType.HOMEWORK,
            source_id__in=target_ids,
        ).values_list("source_id", "completed")
    )
    # An explicit cancellation must not fall back to an older approval flag.
    # Homework inspection stays valid after score entry; media locks are separate.
    aggregate = all if assigned_ids else any
    return aggregate(
        decisions.get(homework_id, legacy_approvals.get(homework_id, False))
        for homework_id in target_ids
    )


def homework_progress_enrollment_ids(*, tenant_id: int, session_id: int, homework_id: int) -> set[int]:
    """Capture affected assignments/history before removing a homework source."""
    from apps.domains.homework.models import HomeworkAssignment
    from apps.domains.homework_results.models import HomeworkScore

    scope = {
        "homework_id": homework_id,
        "homework__tenant_id": tenant_id,
        "homework__session_id": session_id,
        "session_id": session_id,
        "enrollment__tenant_id": tenant_id,
        "enrollment__lecture__sessions__id": session_id,
    }
    return set(
        HomeworkAssignment.objects.filter(tenant_id=tenant_id, **scope)
        .values_list("enrollment_id", flat=True)
    ) | set(
        HomeworkScore.objects.filter(attempt_index=1, **scope)
        .values_list("enrollment_id", flat=True)
    )
