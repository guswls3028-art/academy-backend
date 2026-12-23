# apps/domains/student_app/exams/views.py
"""
학생 앱 시험 API — 실제 DB 기반 (ExamEnrollment 기준)
GET /student/exams/            → 내가 응시 가능한 시험 목록
GET /student/exams/<id>/        → 시험 상세 (접근 권한 검사)
GET /student/exams/<id>/questions/ → 문항 목록 (번호/배점, 답 입력용)
"""
from __future__ import annotations

import logging
logger = logging.getLogger(__name__)

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from drf_spectacular.utils import OpenApiParameter, extend_schema

from apps.api.common.query_params import parse_query_bool
from rest_framework import status

from apps.domains.student_app.permissions import IsStudentOrParent, get_request_student
from apps.support.exams.online_access import IN_PERSON_MESSAGE, in_person_exam_ids
from apps.support.student_app.exam_dependencies import (
    StudentExamSubmitError,
    submit_online_exam,
    get_enrollment_for_student_exam,
    student_exam_queryset,
    student_exam_questions,
    submission_status_map_for_student_exams,
)
from .serializers import (
    StudentExamQuestionSerializer, StudentExamSerializer, StudentExamSubmitReceiptSerializer,
    StudentExamSubmitRequestSerializer,
)


def _exam_queryset_for_student(student, tenant, *, include_upcoming_days: int = 0):
    """Enrollment 기준: request student + tenant 로 연결.

    2026-05-13 학원장 결정 정합: Exam.status 단위 폐기 → 학생별 Achievement SSOT.
    이전엔 `.exclude(status=CLOSED)` 로 학생 화면에서 CLOSED 시험을 숨겼으나,
    학원장 결정(시험 만들면 영구 운영)과 충돌하므로 제거.
    학원장이 의도적으로 응시 윈도를 좁히려면 open_at/close_at 시간 필드를 명시.
    """
    return student_exam_queryset(
        student,
        tenant,
        include_upcoming_days=include_upcoming_days,
    )


def _serialize_exam(exam, *, submission_status_map=None):
    """Exam → StudentExamSerializer 호환 dict."""
    session_id = getattr(exam, "student_session_id", None)

    sub_info = (submission_status_map or {}).get(exam.id, {})
    recorded_attempt_count = getattr(exam, "recorded_result_attempt_count", None) or 0

    return StudentExamSerializer({
        "id": exam.id,
        "title": exam.title,
        "grading_mode": exam.grading_mode,
        "choice_question_count": exam.choice_question_count,
        "essay_numbering": exam.essay_numbering,
        "description": getattr(exam, "description", "") or "",
        "open_at": exam.open_at,
        "close_at": exam.close_at,
        "allow_retake": bool(getattr(exam, "allow_retake", False)),
        "online_allowed": sub_info.get("online_allowed", True),
        "max_attempts": int(getattr(exam, "max_attempts", 1) or 1),
        "pass_score": exam.pass_score,
        "session_id": session_id,
        "has_result": bool(sub_info.get("has_result", False) or recorded_attempt_count),
        "submission_pending": sub_info.get("submission_pending", False),
        "learning_todo_eligible": bool(
            getattr(exam, "learning_todo_eligible", False)
            or not getattr(exam, "has_excluded_linked_attendance", False)
        ),
        "attempt_count": max(sub_info.get("attempt_count", 0), recorded_attempt_count),
        "student_results_published": bool(
            getattr(exam, "student_results_published", True)
        ),
    }).data


class StudentExamListView(APIView):
    permission_classes = [IsAuthenticated, IsStudentOrParent]

    def get(self, request):
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response({"items": []})
        request_student = get_request_student(request)
        if not request_student:
            return Response({"items": []})
        include_upcoming = parse_query_bool(
            request.query_params, "include_upcoming", default=False
        )
        qs = _exam_queryset_for_student(
            request_student,
            tenant,
            include_upcoming_days=7 if include_upcoming else 0,
        )
        exams = list(qs)

        # 제출 상태 일괄 조회 (N+1 방지)
        submission_status_map = submission_status_map_for_student_exams(
            tenant=tenant,
            student=request_student,
            exams=exams,
            current_courses_only=include_upcoming,
        )

        items = [_serialize_exam(exam, submission_status_map=submission_status_map) for exam in exams]
        return Response({"items": items})


class StudentExamDetailView(APIView):
    permission_classes = [IsAuthenticated, IsStudentOrParent]

    @extend_schema(responses=StudentExamSerializer)
    def get(self, request, pk):
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response(
                {"detail": "시험을 찾을 수 없거나 응시 권한이 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        request_student = get_request_student(request)
        if not request_student:
            return Response(
                {"detail": "시험을 찾을 수 없거나 응시 권한이 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        qs = _exam_queryset_for_student(request_student, tenant).filter(id=pk)
        exam = qs.first()
        if not exam:
            return Response(
                {"detail": "시험을 찾을 수 없거나 응시 권한이 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        submission_status_map = submission_status_map_for_student_exams(
            tenant=tenant,
            student=request_student,
            exams=[exam],
        )
        return Response(_serialize_exam(exam, submission_status_map=submission_status_map))


class StudentExamQuestionsView(APIView):
    """학생용 시험 문항 목록 (번호/배점). 접근 권한 검사 후 템플릿 기준 문항 반환."""
    permission_classes = [IsAuthenticated, IsStudentOrParent]

    @extend_schema(
        parameters=[OpenApiParameter("photo_layout", str, enum=["1"], description="현재 A4 양식의 객관식 중심 좌표(mm) 포함")],
        responses=StudentExamQuestionSerializer(many=True),
    )
    def get(self, request, pk):
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response(
                {"detail": "시험을 찾을 수 없거나 응시 권한이 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        request_student = get_request_student(request)
        if not request_student:
            return Response(
                {"detail": "시험을 찾을 수 없거나 응시 권한이 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        qs = _exam_queryset_for_student(request_student, tenant).filter(id=pk)
        exam = qs.first()
        if not exam:
            return Response(
                {"detail": "시험을 찾을 수 없거나 응시 권한이 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if in_person_exam_ids(tenant=tenant, student=request_student, exam_ids=[exam.pk]):
            return Response(
                {"detail": IN_PERSON_MESSAGE, "code": "exam_in_person_only"},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            questions = student_exam_questions(exam)
        except Exception:
            return Response(
                {"detail": "시험 문항 정보를 불러올 수 없습니다."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if request.query_params.get("photo_layout") == "1":
            from apps.support.student_app.photo_choices import add_photo_choices
            add_photo_choices(questions)
        return Response(questions)


def _get_enrollment_for_exam(student, exam_id, tenant=None):
    """시험 응시 권한이 있는 enrollment 한 개 반환. (enrollment, tenant) 또는 (None, None)."""
    return get_enrollment_for_student_exam(student, exam_id, tenant=tenant)


class StudentExamSubmitView(APIView):
    """POST /student/exams/<pk>/submit/ — ONLINE 답안 제출 (payload.answers: [{ exam_question_id, answer }])"""
    permission_classes = [IsAuthenticated, IsStudentOrParent]

    @extend_schema(request=StudentExamSubmitRequestSerializer, responses={201: StudentExamSubmitReceiptSerializer})
    def post(self, request, pk):
        exam_id = int(pk)
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response(
                {"detail": "시험을 찾을 수 없거나 응시 권한이 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        request_student = get_request_student(request)
        if not request_student:
            return Response(
                {"detail": "시험을 찾을 수 없거나 응시 권한이 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        qs = student_exam_queryset(
            request_student, tenant, include_closed=request.data.get("client_request_id") is not None,
        ).filter(id=exam_id)
        exam = qs.first()
        if not exam:
            return Response(
                {"detail": "시험을 찾을 수 없거나 응시 권한이 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        enrollment, tenant = _get_enrollment_for_exam(request_student, exam_id, tenant=tenant)
        if not enrollment or not tenant:
            return Response(
                {"detail": "응시 대상이 아닙니다."},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            submission = submit_online_exam(
                request_user=request.user,
                request_student=request_student,
                tenant=tenant,
                exam=exam,
                enrollment=enrollment,
                answers=request.data.get("answers"),
                client_request_id=request.data.get("client_request_id"),
                expected_attempt_count=request.data.get("expected_attempt_count"),
                entry_session_id=request.data.get("entry_session_id"),
                implicit_enrollment=True,
            )
        except StudentExamSubmitError as exc:
            return Response({"detail": exc.detail, "code": exc.code}, status=exc.status_code)

        return Response(
            {"submission_id": submission.id, "status": getattr(submission, "status", submission.status)},
            status=status.HTTP_201_CREATED,
        )
