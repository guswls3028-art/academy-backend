"""Assignment and material checks for student-entered workbook numbers."""

from collections import defaultdict

from django.db.models import F, Q
from django.utils import timezone

from apps.domains.enrollment.models import Enrollment, SessionEnrollment
from apps.domains.exams.models import Exam, ExamEnrollment, ExamQuestion
from apps.domains.homework.models import HomeworkAssignment
from apps.domains.homework_results.models import Homework
from apps.domains.lectures.models import Lecture, Session
from apps.support.attendance.learning_todo_eligibility import ineligible_learning_todo_pairs


def lock_report_lecture(*, tenant, lecture_id):
    return Lecture.objects.select_for_update().filter(pk=lecture_id, tenant=tenant, is_active=True).first()


def question_revisions(*, tenant, exams):
    """Use structure and revision metadata only. Students never need the stored answers."""
    owners = {exam.effective_structure_exam_id for exam in exams if exam and exam.tenant_id == tenant.pk}
    rows = defaultdict(list)
    for question in ExamQuestion.objects.filter(
        sheet__exam_id__in=owners, sheet__exam__tenant=tenant,
    ).order_by("number").values(
        "sheet__exam_id", "number", "pk", "updated_at", "image_key", "image",
        "sheet__total_questions", "sheet__exam__answer_key__updated_at",
    ):
        rows[question["sheet__exam_id"]].append(question)
    return rows


def student_enrollments(*, tenant, student, enrollment_id=None, lock=False):
    rows = Enrollment.objects.filter(
        tenant=tenant, student=student, student__tenant=tenant, student__deleted_at__isnull=True,
        lecture__tenant=tenant, lecture__is_active=True, status="ACTIVE",
    )
    if enrollment_id is not None:
        rows = rows.filter(pk=enrollment_id)
    if lock:
        rows = rows.select_for_update(of=("self",))
    return {row.pk: row.lecture_id for row in rows}


def assigned_materials(*, tenant, enrollments, sources, session_id=None):
    """An active assignment and the corresponding regular session must both be accessible."""
    exam_ids = {pk for kind, pk in sources if kind == "exam"}
    homework_ids = {pk for kind, pk in sources if kind == "homework"}
    if not enrollments or not (exam_ids or homework_ids):
        return {}
    sessions = SessionEnrollment.objects.filter(
        tenant=tenant, enrollment_id__in=enrollments, session__lecture__tenant=tenant,
        session__lecture__is_active=True,
        session__lecture_id=F("enrollment__lecture_id"), session__session_type=Session.SessionType.REGULAR,
    )
    if session_id is not None:
        sessions = sessions.filter(session_id=session_id)
    else:
        sessions = sessions.filter(
            Q(session__in=Session.objects.filter(lecture__tenant=tenant, exams__in=exam_ids))
            | Q(session__in=Session.objects.filter(lecture__tenant=tenant, homeworks__in=homework_ids))
        )
    orders = {
        (eid, sid): order for eid, sid, order in sessions.values_list(
            "enrollment_id", "session_id", "session__regular_order",
        )
    }
    for pair in ineligible_learning_todo_pairs(tenant=tenant, enrollment_session_pairs=orders):
        orders.pop(pair, None)
    if not orders:
        return {}
    session_ids = {sid for _, sid in orders}
    result = {}
    exams = ExamEnrollment.objects.filter(
        exam_id__in=exam_ids, enrollment_id__in=enrollments, exam__tenant=tenant,
        exam__exam_type=Exam.ExamType.REGULAR, exam__is_active=True, exam__source_homework__isnull=True,
        exam__sessions__id__in=session_ids,
    ).filter(Q(exam__open_at__isnull=True) | Q(exam__open_at__lte=timezone.now()))
    for eid, pk, sid in exams.values_list("enrollment_id", "exam_id", "exam__sessions__id"):
        if (eid, sid) in orders:
            key = (eid, "exam", pk)
            order = orders[eid, sid]
            result[key] = min(result.get(key, order), order)
    homework = HomeworkAssignment.objects.filter(
        tenant=tenant, enrollment_id__in=enrollments, homework_id__in=homework_ids,
        homework__tenant=tenant, homework__homework_type=Homework.HomeworkType.REGULAR,
        session_id=F("homework__session_id"), session_id__in=session_ids, homework__source_exam__tenant=tenant,
    ).exclude(homework__meta__removed_from_session_at__isnull=False)
    for eid, pk, sid in homework.values_list("enrollment_id", "homework_id", "session_id"):
        if (eid, sid) in orders:
            result[eid, "homework", pk] = orders[eid, sid]
    return result
