"""One student's next ordinary sitting across the linked courses of a shared exam."""

from django.db.models import Count, F, Q


IN_PERSON_MESSAGE = "이번 시험은 현장에서 응시해 주세요. 온라인 답안 제출은 제한되어 있습니다."


def active_exam_targets(*, tenant, exam):
    from apps.domains.exams.models import ExamEnrollment

    return ExamEnrollment.objects.filter(
        exam=exam, exam__tenant=tenant, enrollment__tenant=tenant,
        enrollment__student__tenant=tenant, enrollment__student__deleted_at__isnull=True,
        enrollment__status="ACTIVE", enrollment__lecture__tenant=tenant, enrollment__lecture__is_active=True,
        enrollment__session_enrollments__tenant=tenant,
        enrollment__session_enrollments__session__exams=exam,
        enrollment__session_enrollments__session__lecture_id=F("enrollment__lecture_id"),
    )


def sitting_states(*, tenant, exam_ids, student_ids, admission_enrollment_id=None):
    """Count ordinary sittings across re-enrollments, excluding absence and clinic records."""
    from apps.domains.results.models import ExamAttempt, Result
    from apps.domains.submissions.models import Submission
    from apps.domains.submissions.services.lifecycle import IN_PROGRESS_STATUSES

    scope = {
        "enrollment__tenant": tenant,
        "enrollment__student__tenant": tenant,
        "enrollment__student_id__in": student_ids,
    }
    attempts = ExamAttempt.objects.regular().filter(
        Q(meta__status__isnull=True) | ~Q(meta__status="NOT_SUBMITTED"),
        exam_id__in=exam_ids, exam__tenant=tenant, **scope,
    ).order_by().values("exam_id", "enrollment__student_id").annotate(total=Count("pk"))
    counts = {(row["exam_id"], row["enrollment__student_id"]): row["total"] for row in attempts}
    # A legacy result or completed submission only establishes a first sitting.
    for key in Result.objects.filter(
        target_type="exam", target_id__in=exam_ids, attempt__isnull=True, **scope,
    ).values_list("target_id", "enrollment__student_id"):
        counts.setdefault(key, 1)
    pending = set()
    submissions = Submission.objects.filter(
        tenant=tenant, target_type=Submission.TargetType.EXAM, target_id__in=exam_ids,
        status__in=[*IN_PROGRESS_STATUSES, Submission.Status.DONE], **scope,
    ).values_list("target_id", "enrollment__student_id", "status", "enrollment_id")
    for exam_id, student_id, status, enrollment_id in submissions:
        key = exam_id, student_id
        if status == Submission.Status.DONE:
            counts.setdefault(key, 1)
        elif enrollment_id != admission_enrollment_id:
            # Admission's existing lock/recovery handles its own enrollment.
            pending.add(key)
    return counts, pending


def in_person_exam_ids(*, tenant, student, exam_ids):
    from apps.domains.exams.models import ExamOnlineAccess

    restricted = dict(ExamOnlineAccess.objects.filter(
        exam__tenant=tenant, exam_id__in=exam_ids, student__tenant=tenant, student=student,
        online_allowed=False,
    ).values_list("exam_id", "attempt_number"))
    if not restricted:
        return set()
    counts, _ = sitting_states(tenant=tenant, exam_ids=list(restricted), student_ids=[student.pk])
    return {
        exam_id for exam_id, number in restricted.items()
        if number == counts.get((exam_id, student.pk), 0) + 1
    }


def exam_attempt_limit(exam):
    return exam.max_attempts if exam.allow_retake else 1


def online_admission_error(*, tenant, exam, student, enrollment):
    """Called under the grading lock, after replaying already admitted requests."""
    from apps.domains.exams.models import ExamOnlineAccess

    rule = ExamOnlineAccess.objects.filter(
        exam=exam, exam__tenant=tenant, student=student, student__tenant=tenant,
    ).first()
    if not rule:
        return None
    if not active_exam_targets(tenant=tenant, exam=exam).filter(
        enrollment=enrollment, enrollment__student=student,
    ).exists():
        return "해당 시험에 응시할 수 없습니다.", 403, "exam_not_assigned"
    counts, pending = sitting_states(
        tenant=tenant, exam_ids=[exam.pk], student_ids=[student.pk], admission_enrollment_id=enrollment.pk,
    )
    key = exam.pk, student.pk
    completed = counts.get(key, 0)
    if not rule.online_allowed and rule.attempt_number == completed + 1:
        return IN_PERSON_MESSAGE, 403, "exam_in_person_only"
    if completed >= exam_attempt_limit(exam):
        return "응시 가능 횟수를 모두 사용했습니다.", 409, "exam_attempt_limit"
    if key in pending:
        return "이미 처리 중인 답안이 있습니다.", 409, "online_submission_processing"
    return None
