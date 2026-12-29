from django.db.models import Count, Exists, OuterRef
from django.shortcuts import get_object_or_404

from academy.adapters.db.django.repositories_enrollment import session_memberships_for_access
from apps.domains.enrollment.models import Enrollment
from apps.domains.exams.models import Exam, ExamEnrollment, ExamQuestion


def regular_exam(tenant, exam_id, *, lock=False):
    linked = Exam.objects.filter(pk=OuterRef("pk"), sessions__lecture__tenant=tenant, sessions__lecture__is_active=True)
    qs = Exam.objects.filter(tenant=tenant, exam_type=Exam.ExamType.REGULAR, is_active=True).filter(Exists(linked))
    return get_object_or_404(qs.select_for_update() if lock else qs, pk=exam_id)


def report_questions(exam):
    return list(ExamQuestion.objects.filter(sheet__exam_id=exam.effective_structure_exam_id,
                                            sheet__exam__tenant_id=exam.tenant_id).order_by("number")
                .values("id", "number", "score"))


def valid_question_structures(tenant, ids):
    return dict(ExamQuestion.objects.filter(pk__in=ids, sheet__exam__tenant=tenant).values_list("id", "sheet__exam_id"))


def report_enrollment(tenant, enrollment_id):
    return get_object_or_404(Enrollment.objects.select_related("lecture", "student"), pk=enrollment_id,
                             tenant=tenant, lecture__tenant=tenant, student__tenant=tenant, student__deleted_at__isnull=True)


def _assigned(tenant, lecture, exam_id, enrollment_id, *, include_attendance):
    explicit = ExamEnrollment.objects.filter(exam_id=exam_id)
    scope = dict(session__lecture=lecture, session__exams=exam_id, enrollment_id=enrollment_id)
    sessions = session_memberships_for_access(tenant_id=tenant.pk).filter(**scope)
    legacy = Exists(sessions)
    if include_attendance:
        # Staff grading can also address an active attendance-only legacy roster.
        from apps.domains.attendance.models import Attendance

        present = Attendance.objects.filter(
            **scope, tenant=tenant, enrollment__tenant=tenant, enrollment__lecture=lecture,
            enrollment__status="ACTIVE", session__lecture__tenant=tenant,
        ).exclude(status="SECESSION")
        legacy = legacy | Exists(present)
    return Exists(explicit.filter(enrollment_id=enrollment_id)) | (~Exists(explicit) & legacy)


def report_series(tenant, target, current, *, student_view):
    exams = Exam.objects.filter(tenant=tenant, exam_type=Exam.ExamType.REGULAR, is_active=True,
                                sessions__lecture=target.lecture, review_report_profile__enabled=True).filter(
        _assigned(tenant, target.lecture, OuterRef("pk"), target.pk, include_attendance=not student_view)
    )
    if student_view:
        exams = exams.filter(student_results_published=True)
    rounds = {}
    for row in exams.values("id", "title", "max_score", "sessions__id", "sessions__order", "sessions__date",
                            "student_rank_published", "student_cohort_size_published", "review_report_profile__question_types",
                            "sheet__id", "template_exam_id").order_by("sessions__order", "id"):
        # An exam reused in two sessions of one lecture has no single attributable round.
        rounds[row["id"]] = None if row["id"] in rounds else row
    chosen = rounds.get(current.pk)
    if not chosen:
        return []
    limit = (chosen["sessions__order"], chosen["id"])
    return [row for row in rounds.values() if row and (row["sessions__order"], row["id"]) <= limit]


def scoped_results(results, tenant, lecture, *, include_attendance=False):
    return results.filter(enrollment__tenant=tenant, enrollment__lecture=lecture, enrollment__student__tenant=tenant,
                          enrollment__student__deleted_at__isnull=True).filter(
        _assigned(tenant, lecture, OuterRef("target_id"), OuterRef("enrollment_id"), include_attendance=include_attendance)
    ).select_related("enrollment__student", "attempt")


def question_counts(tenant, structures):
    return dict(ExamQuestion.objects.filter(sheet__exam_id__in=structures, sheet__exam__tenant=tenant)
                .values("sheet__exam_id").annotate(total=Count("id")).values_list("sheet__exam_id", "total"))
