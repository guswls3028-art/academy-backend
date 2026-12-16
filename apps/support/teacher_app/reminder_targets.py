"""Resolve reminder scope from the actual student-facing assignment and response records."""

import json

from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from apps.core.models import Tenant
from apps.support.attendance.learning_todo_eligibility import eligible_learning_todo_enrollment_ids
from apps.support.messaging.assignment_not_submitted_dependencies import (
    missing_homework_assignments,
    missing_homework_target,
)
from apps.support.results.school_reports import SchoolReportTerm, SchoolReportTermSerializer, outstanding_requests
from apps.support.student_app.exam_dependencies import student_exam_queryset, submission_status_map_for_student_exams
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


def _pending_exam(tenant, pk, devices, *, before_send):
    from apps.domains.exams.models import ExamEnrollment

    exam = _exam(tenant, pk)
    now = timezone.now()
    if not exam or (exam.open_at and now < exam.open_at) or (exam.close_at and now >= exam.close_at):
        return devices.none()
    roster = ExamEnrollment.objects.filter(
        ongoing_lecture_filter(today=timezone.localdate(now), prefix="enrollment__lecture"),
        exam=exam, enrollment__tenant=tenant, enrollment__status="ACTIVE",
        enrollment__lecture__tenant=tenant, enrollment__lecture__sessions__exams=exam,
    )
    devices = devices.filter(student_id__in=roster.values("enrollment__student_id"))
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
    if status.get("has_result") or status.get("submission_pending") or status.get("attempt_count"):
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
    if reminder.kind == "school-report":
        from apps.support.results.school_reports import outstanding_student_ids

        term = SchoolReportTerm.from_values(json.loads(key))
        if not term:
            return devices.none()
        if before_send:
            device = devices.select_related("student").first()
            if not device or term.as_dict() not in outstanding_requests(tenant, device.student):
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
    if not homework or not lecture_has_current_learning_todos(
        homework.session.lecture, today=timezone.localdate(),
    ):
        return devices.none()
    student_ids = list(devices.values_list("student_id", flat=True))
    if not student_ids:
        return devices.none()
    eligible = eligible_learning_todo_enrollment_ids(tenant=tenant, session=homework.session)
    missing = missing_homework_assignments(tenant=tenant, homework=homework, student_ids=student_ids)
    return devices.filter(student_id__in=[
        row.enrollment.student_id for row in missing if row.enrollment_id in eligible
    ])
