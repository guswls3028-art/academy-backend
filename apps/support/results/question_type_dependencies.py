"""Scope for teaching staff working with live regular exams and their rosters."""

from django.db.models import Exists, OuterRef
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import NotFound

from academy.adapters.db.django.repositories_enrollment import session_memberships_for_access
from apps.domains.enrollment.models import Enrollment
from apps.domains.exams.models import Exam, ExamEnrollment, ExamQuestion


def type_exam(tenant, exam_id, *, lock=False, lecture_id=None):
    linked = Exam.objects.filter(
        pk=OuterRef("pk"), sessions__lecture__tenant=tenant, sessions__lecture__is_active=True,
        sessions__lecture__is_system=False,
        **({"sessions__lecture_id": lecture_id} if lecture_id is not None else {}),
    )
    exams = Exam.objects.filter(tenant=tenant, exam_type=Exam.ExamType.REGULAR, is_active=True).filter(Exists(linked))
    exam = get_object_or_404(exams.select_for_update() if lock else exams, pk=exam_id)
    if exam.template_exam_id and not Exam.objects.filter(pk=exam.template_exam_id, tenant=tenant).exists():
        raise NotFound()
    return exam


def type_questions(exam, *, lock=False):
    questions = ExamQuestion.objects.filter(
        sheet__exam_id=exam.effective_structure_exam_id, sheet__exam__tenant_id=exam.tenant_id,
    ).order_by("number", "id")
    if lock:
        questions = questions.select_for_update(of=("self",))
    return list(questions.values("id", "number", "updated_at"))


def type_roster(tenant, exam, lecture_id):
    assigned = ExamEnrollment.objects.filter(exam=exam)
    legacy = session_memberships_for_access(tenant_id=tenant.pk).filter(
        session__exams=exam, session__lecture_id=lecture_id, enrollment_id=OuterRef("pk"),
    )
    return Enrollment.objects.filter(
        tenant=tenant, status="ACTIVE", lecture_id=lecture_id,
        lecture__tenant=tenant, student__tenant=tenant, student__deleted_at__isnull=True,
    ).filter(
        Exists(assigned.filter(enrollment_id=OuterRef("pk"))) | (~Exists(assigned) & Exists(legacy))
    )
