"""Resolve reminder scope from the actual student-facing assignment and response records."""

import json
from collections import Counter

from django.db.models import Case, F, When
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from apps.core.models import Tenant
from apps.support.attendance.learning_todo_eligibility import (
    eligible_learning_todo_enrollment_ids, learning_todo_eligible_pairs,
)
from apps.support.exams.online_access import active_exam_targets, sitting_states
from apps.support.messaging.assignment_not_submitted_dependencies import (
    missing_homework_assignments,
    missing_homework_target,
)
from apps.support.results.school_reports import SchoolReportTerm, SchoolReportTermSerializer, outstanding_requests
from apps.support.student_app.exam_dependencies import (
    StudentExamSubmitError, student_exam_queryset, submission_status_map_for_student_exams,
    validate_online_exam_readiness,
)
from apps.support.student_app.learning_todo_policy import lecture_has_current_learning_todos, ongoing_lecture_filter


def _exam(tenant, pk, *, lock=False):
    from apps.domains.exams.models import Exam

    rows = Exam.objects.filter(tenant=tenant, pk=pk, exam_type=Exam.ExamType.REGULAR, is_active=True)
    if lock:
        rows = rows.select_for_update()
    return rows.first()


def _survey(tenant, pk, *, lock=False):
    from apps.domains.surveys.models import Survey

    rows = Survey.objects.filter(tenant=tenant, pk=pk).exclude(status=Survey.Status.DRAFT)
    if lock:
        rows = rows.select_for_update()
    return rows.first()


def resolve_target(tenant, kind, pk, params, *, lock=False):
    """Canonical tenant-scoped identity. Serialize simultaneous first reservations too."""
    if kind == "school-report":
        serializer = SchoolReportTermSerializer(data=params)
        serializer.is_valid(raise_exception=True)
        if lock:
            Tenant.objects.select_for_update(no_key=True).get(pk=tenant.pk, is_active=True)
        return json.dumps(serializer.term().as_dict(), sort_keys=True, separators=(",", ":")), None
    if not pk or not 0 < pk < 2**63:
        raise NotFound()
    if kind == "homework":
        target = missing_homework_target(tenant, pk, lock=lock)
    elif kind == "exam":
        target = _exam(tenant, pk, lock=lock)
    elif kind == "survey":
        target = _survey(tenant, pk, lock=lock)
    else:
        raise NotFound()
    if not target:
        raise NotFound()
    return str(pk), target


def validate_time(kind, target, send_at):
    if kind == "exam":
        if (target.open_at and send_at < target.open_at) or (target.close_at and send_at >= target.close_at):
            raise ValidationError({"detail": "시험 응시 기간 안의 시각을 선택해 주세요."})
    elif kind == "survey":
        if target.status != "open":
            raise ValidationError({"detail": "응답을 받는 설문만 예약할 수 있어요."})
        if (target.opens_at and send_at < target.opens_at) or (target.closes_at and send_at >= target.closes_at):
            raise ValidationError({"detail": "설문 응답 기간 안의 시각을 선택해 주세요."})


def exam_ready(exam):
    from apps.domains.exams.models import Exam

    if exam.template_exam_id and not Exam.objects.filter(pk=exam.template_exam_id, tenant_id=exam.tenant_id).exists():
        return False
    try:
        validate_online_exam_readiness(exam)
    except (StudentExamSubmitError, Http404):
        return False
    return True


def _exam_ids(tenant, exam, student_ids=None):
    from apps.domains.exams.models import ExamOnlineAccess

    if exam.close_at and timezone.now() >= exam.close_at:
        return set()
    roster = active_exam_targets(tenant=tenant, exam=exam).filter(
        ongoing_lecture_filter(today=timezone.localdate(), prefix="enrollment__lecture"),
    )
    if student_ids is not None:
        roster = roster.filter(enrollment__student_id__in=student_ids)
    paired = {
        (eid, sid): student_id for eid, sid, student_id in roster.values_list(
            "enrollment_id", "enrollment__session_enrollments__session_id", "enrollment__student_id",
        )
    }
    eligible = learning_todo_eligible_pairs(tenant=tenant, enrollment_session_pairs=paired)
    ids = {paired[pair] for pair in eligible}
    if not ids:
        return set()
    counts, pending = sitting_states(tenant=tenant, exam_ids=[exam.pk], student_ids=ids)
    # These are first-sitting reminders, never prompts for a retake.
    blocked = set(ExamOnlineAccess.objects.filter(
        exam=exam, exam__tenant=tenant, student__tenant=tenant, student_id__in=ids,
        online_allowed=False, attempt_number=1,
    ).values_list("student_id", flat=True))
    return {pk for pk in ids - blocked if (exam.pk, pk) not in counts and (exam.pk, pk) not in pending}


def _homework_ids(tenant, homework, student_ids=None):
    if not homework or not lecture_has_current_learning_todos(homework.session.lecture, today=timezone.localdate()):
        return set()
    eligible = eligible_learning_todo_enrollment_ids(tenant=tenant, session=homework.session)
    missing = missing_homework_assignments(tenant=tenant, homework=homework, student_ids=student_ids)
    return {row.enrollment.student_id for row in missing if row.enrollment_id in eligible}


def reminder_candidates(tenant, kind, target, *, student_ids=None, lock=False):
    """Never reveal which browsers are subscribed."""
    from apps.domains.students.selectors import students_for_tenant

    if kind == "exam":
        ids = _exam_ids(tenant, target, student_ids)
    elif kind == "homework":
        ids = _homework_ids(tenant, target, student_ids)
    else:
        raise ValidationError({"detail": "시험과 과제의 미제출 명단만 조회할 수 있습니다."})
    students = students_for_tenant(tenant, deleted="active").filter(
        pk__in=ids, user__is_active=True, user__tenant_memberships__tenant=tenant,
        user__tenant_memberships__is_active=True, user__tenant_memberships__role="student",
    )
    if lock:
        students = students.select_for_update(of=("self",)).order_by("pk")
    else:
        students = students.order_by("name", "pk")
    rows = list(students.annotate(school=Case(
        When(school_type="HIGH", then=F("high_school")),
        When(school_type="ELEMENTARY", then=F("elementary_school")), default=F("middle_school"),
    )).values_list("id", "name", "school", "grade"))
    counts = Counter(row[1] for row in rows)
    return [
        {"student_id": pk, "student_name": name,
         **({"school": school, "grade": grade} if counts[name] > 1 else {})}
        for pk, name, school, grade in rows
    ]


def _pending_exam(tenant, pk, devices, *, before_send):

    exam = _exam(tenant, pk)
    now = timezone.now()
    if not exam or (exam.open_at and now < exam.open_at) or (exam.close_at and now >= exam.close_at):
        return devices.none()
    if not exam_ready(exam):
        return devices.none()
    ids = _exam_ids(tenant, exam, devices.values("student_id"))
    devices = devices.filter(student_id__in=ids)
    if not before_send:
        return devices
    device = devices.select_related("student").first()
    if not device:
        return devices.none()
    # Reuse the dashboard predicates on the actual enrolled student. Exclude recorded
    # attempts, offline scores and online submissions still being graded.
    row = student_exam_queryset(device.student, tenant, include_upcoming_days=7).filter(pk=pk).first()
    if not row or row.recorded_result_attempt_count or (
        not row.learning_todo_eligible and row.has_excluded_linked_attendance
    ):
        return devices.none()
    status = submission_status_map_for_student_exams(
        tenant=tenant, student=device.student, exams=[row], current_courses_only=True,
    ).get(pk, {})
    if (status.get("online_allowed") is False or status.get("has_result")
            or status.get("submission_pending") or status.get("attempt_count")):
        return devices.none()
    return devices


def _unanswered(tenant, pk, devices):
    from apps.domains.surveys.models import SurveyRecipient, SurveyResponse
    from apps.domains.surveys.services import response_unavailable_reason

    survey = _survey(tenant, pk)
    responses = SurveyResponse.objects.filter(tenant=tenant, survey_id=pk)
    if not survey or response_unavailable_reason(survey, responses.count() if survey.response_limit else 0):
        return devices.none()
    recipients = SurveyRecipient.objects.filter(tenant=tenant, survey=survey)
    return devices.filter(student_id__in=recipients.values("student_id")).exclude(
        student_id__in=responses.values("student_id"),
    )


def pending_devices(reminder, devices, *, before_send):
    tenant = reminder.tenant
    key = reminder.target_key
    if reminder.selected_count is not None:
        devices = devices.filter(student_id__in=reminder.selection.filter(
            student__tenant=tenant, student__deleted_at__isnull=True,
        ).values("student_id"))
    if reminder.kind == "school-report":
        from apps.support.results.school_reports import outstanding_student_ids

        term = SchoolReportTerm.from_values(json.loads(key))
        if not term:
            return devices.none()
        if before_send:
            device = devices.select_related("student").first()
            if not device or not any(
                SchoolReportTerm.from_values(item) == term for item in outstanding_requests(tenant, device.student)
            ):
                return devices.none()
            return devices
        return devices.filter(student_id__in=outstanding_student_ids(tenant, term))
    if reminder.kind == "survey":
        return _unanswered(tenant, int(key), devices)
    if reminder.kind == "exam":
        return _pending_exam(tenant, int(key), devices, before_send=before_send)
    if reminder.kind != "homework":
        return devices.none()
    homework = missing_homework_target(tenant, int(key))
    student_ids = list(devices.values_list("student_id", flat=True))
    if not student_ids:
        return devices.none()
    return devices.filter(student_id__in=_homework_ids(tenant, homework, student_ids))
