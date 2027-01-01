"""Cross-domain dependency loaders for admin attempt history."""

from __future__ import annotations

from typing import Any


def enrollment_belongs_to_tenant(*, enrollment_id: int, tenant: Any) -> bool:
    from apps.domains.enrollment.models import Enrollment

    return Enrollment.objects.filter(
        id=enrollment_id, tenant=tenant, student__tenant=tenant, lecture__tenant=tenant,
    ).exists()


def sitting_roster(*, tenant, exam_id: int, enrollment_id: int):
    """Load eligible roster dates once per history, without materializing any assignment."""
    from django.db.models import Exists, F, OuterRef, Q, Subquery

    from apps.domains.attendance.models import Attendance
    from apps.domains.enrollment.models import Enrollment, SessionEnrollment
    from apps.domains.exams.models import ExamEnrollment
    from apps.domains.lectures.models import Session

    # A shared exam can be graded against course A after the same student entered
    # from course B. Each option needs its own earlier roster and exam assignment.
    student = Enrollment.objects.filter(
        pk=enrollment_id, tenant=tenant, status="ACTIVE", lecture__tenant=tenant,
        student__tenant=tenant, student__deleted_at__isnull=True,
    ).order_by().values("student_id")
    scope = dict(
        tenant=tenant, session_id=OuterRef("pk"), enrollment_id=OuterRef("candidate_id"),
    )
    roster = SessionEnrollment.objects.filter(**scope).order_by()
    marks = Attendance.objects.filter(**scope).order_by()
    targets = ExamEnrollment.objects.filter(exam_id=exam_id).order_by()
    assigned = targets.filter(enrollment_id=OuterRef("candidate_id"))
    score_target = targets.filter(enrollment_id=enrollment_id)
    return list(
        Session.objects.filter(
            exams__id=exam_id, exams__tenant=tenant, lecture__tenant=tenant, lecture__is_active=True,
            lecture__enrollments__student_id=Subquery(student),
            lecture__enrollments__tenant=tenant, lecture__enrollments__status="ACTIVE",
        ).filter(
            Q(section__isnull=True) | Q(section__tenant=tenant, section__lecture_id=F("lecture_id")),
        ).annotate(
            candidate_id=F("lecture__enrollments__id"),
        ).filter(
            Exists(roster) | Exists(marks),
            ~Exists(marks.filter(status__in=("SECESSION", "ABSENT"))),
            ~Exists(targets) | (Exists(score_target) & Exists(assigned)),
        ).annotate(
            roster_at=Subquery(roster.values("created_at")[:1]),
            attendance_at=Subquery(marks.values("recorded_at")[:1]),
            assigned_at=Subquery(assigned.values("created_at")[:1]),
            score_assigned_at=Subquery(score_target.values("created_at")[:1]),
        ).order_by("id").values(
            "id", "title", "order", "regular_order", "date", "session_type",
            "lecture__title", "section__label", "roster_at", "attendance_at", "assigned_at", "score_assigned_at",
        )
    )


def get_exam_history_models():
    from apps.domains.exams.models import Exam
    from apps.domains.progress.models import ClinicLink
    from apps.domains.results.models import ExamAttempt, Result

    return Exam, ExamAttempt, Result, ClinicLink


def get_homework_history_models():
    from apps.domains.homework.models.homework_policy import HomeworkPolicy
    from apps.domains.homework_results.models.homework import Homework
    from apps.domains.homework_results.models.score import HomeworkScore
    from apps.domains.progress.models import ClinicLink

    return Homework, HomeworkScore, HomeworkPolicy, ClinicLink
