# PATH: apps/domains/submissions/views/exam_submissions_list_view.py
from __future__ import annotations

from typing import Any, Dict

from django.db.models import Exists, OuterRef, Q
from drf_spectacular.utils import OpenApiParameter, PolymorphicProxySerializer, extend_schema
from rest_framework.exceptions import ValidationError
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated

from apps.api.common.query_params import parse_query_int
from apps.core.permissions import TenantResolvedAndStaff
from apps.domains.submissions.models import Submission
from apps.domains.submissions.services.omr_submission_guards import omr_admissions_in_other_sessions
from apps.support.submissions.candidate_dependencies import exam_review_session_is_linked
from apps.support.submissions.dependencies import (
    enrollment_map_for_submission_list,
    exam_submission_list_allowed,
    score_map_for_exam_submission_list,
)


from apps.api.common.submission_inbox_schema import (
    STAFF_SUBMISSION_ERRORS,
    SUBMISSION_QUERY_ERROR,
)
from .submission_list_schema import StaffExamReviewIssuesSerializer, StaffExamSubmissionSerializer


def _extract_name_from_enrollment(enrollment) -> str:
    if not enrollment:
        return ""
    student = getattr(enrollment, "student", None)
    if student:
        name = getattr(student, "name", None)
        if name and isinstance(name, str) and name.strip():
            return name.strip()
    for attr in ("student_name", "name", "full_name"):
        v = getattr(enrollment, attr, None)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


class ExamSubmissionsListView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(
        description=(
            "현재 학원의 인증된 교직원이 시험 제출 이력을 조회합니다. 기본 응답은 최신 제출부터 최대 200건의 배열입니다. "
            "조회 범위에 없는 시험은 빈 결과를 반환합니다. 차시를 지정하면 해당 시험에 연결된 차시여야 합니다."
        ),
        parameters=[
            OpenApiParameter(
                "focus_id", {"type": "integer", "format": "int64", "minimum": 1, "maximum": 2**63 - 1},
                description="한 번만 지정합니다. 개수 제한을 적용하기 전에 해당 시험의 제출 한 건으로 좁힙니다.",
            ),
            OpenApiParameter(
                "session_id", {"type": "integer", "format": "int64", "minimum": 1, "maximum": 2**63 - 1},
                description="시험에 연결된 차시 하나를 지정합니다. 다른 차시에서 접수한 OMR 스캔은 제외합니다.",
            ),
            OpenApiParameter("review_issues", str, description="1이면 검토가 필요한 제출을 페이지당 최대 50건씩 반환합니다."),
            OpenApiParameter(
                "enrollment_ids", str, description="검토 목록에서만 사용합니다. 양의 수강 ID 1~1000개를 쉼표로 구분합니다.",
            ),
            OpenApiParameter(
                "include_unbound", str, description="검토 목록에서 수강 ID를 지정해도 미지정 제출을 포함합니다. 0이면 제외합니다.",
            ),
            OpenApiParameter(
                "cursor", {"type": "integer", "minimum": 1}, description="검토 목록에서 이 ID보다 작은 제출만 반환합니다.",
            ),
        ],
        responses={
            200: PolymorphicProxySerializer(
                component_name="StaffExamSubmissionListOrIssues",
                serializers=[StaffExamSubmissionSerializer(many=True), StaffExamReviewIssuesSerializer],
                resource_type_field_name=None,
                many=False,
            ),
            400: SUBMISSION_QUERY_ERROR,
            **STAFF_SUBMISSION_ERRORS,
        },
    )
    def get(self, request, exam_id: int):
        issues_only = request.query_params.get("review_issues") == "1"
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return Response({"items": [], "total": 0, "next_cursor": None} if issues_only else [], status=200)

        session_id = parse_query_int(request.query_params, "session_id", min_value=1, max_value=2**63 - 1)
        if "session_id" in request.query_params and (
            session_id is None or len(request.query_params.getlist("session_id")) != 1
        ):
            raise ValidationError({"session_id": "차시 ID를 하나 입력해 주세요."})
        if session_id is not None and not exam_review_session_is_linked(tenant=tenant, exam_id=exam_id, session_id=session_id):
            raise ValidationError({"session_id": "해당 시험에 연결된 차시가 아닙니다."})

        # 테넌트 격리: exam이 해당 테넌트 소속이거나, 혹은 tenant 소속 submission이
        # 최소 1건 있으면 노출. 세션 연결만으로 필터링할 경우 session에서 떼어진(고아)
        # exam은 submission이 있어도 리스트가 비어 운영자가 존재 자체를 모름.
        # 아래 queryset에서 tenant=tenant로 최종 스코프를 거므로 격리는 유지된다.
        if not exam_submission_list_allowed(tenant=tenant, exam_id=int(exam_id)):
            return Response({"items": [], "total": 0, "next_cursor": None} if issues_only else [], status=200)

        base = Submission.objects.filter(
            tenant=tenant,
            target_type=Submission.TargetType.EXAM,
            target_id=int(exam_id),
        )
        focus_id = parse_query_int(request.query_params, "focus_id", min_value=1, max_value=2**63 - 1)
        if "focus_id" in request.query_params:
            if focus_id is None or len(request.query_params.getlist("focus_id")) != 1:
                return Response({"detail": "focus_id must be a positive ID"}, status=400)
            base = base.filter(id=focus_id)
        if session_id is not None:
            base = base.exclude(
                Exists(omr_admissions_in_other_sessions(
                    tenant=tenant, exam_id=exam_id, session_id=session_id, submission_id=OuterRef("pk"),
                )),
                source=Submission.Source.OMR_SCAN,
            )
        total = None
        next_cursor = None
        if issues_only:
            # 보고서 사전 점검은 최신 200건 바깥의 미해결 OMR도 놓치면 안 된다.
            # 폐기/대체된 스캔은 조치 대상이 아니므로 제외한다.
            base = base.exclude(status=Submission.Status.SUPERSEDED).exclude(
                status=Submission.Status.FAILED, error_message__startswith="discarded:"
            ).filter(
                ~Q(status=Submission.Status.DONE)
                | Q(enrollment_id__isnull=True)
                | Q(meta__manual_review__required=True)
                | Q(meta__identifier_status__in=["no_match", "missing"])
            )
            raw_ids = request.query_params.get("enrollment_ids")
            if raw_ids is not None:
                parts = raw_ids.split(",")
                if not parts or len(parts) > 1000 or any(not part.isdecimal() or int(part) <= 0 for part in parts):
                    return Response({"detail": "enrollment_ids must contain 1-1000 positive IDs"}, status=400)
                selected = Q(enrollment_id__in=[int(part) for part in parts])
                if request.query_params.get("include_unbound", "1") != "0":
                    selected |= Q(enrollment_id__isnull=True)
                base = base.filter(selected)
            total = base.count()
            raw_cursor = request.query_params.get("cursor")
            if raw_cursor is not None:
                if not raw_cursor.isdecimal() or int(raw_cursor) <= 0:
                    return Response({"detail": "cursor must be a positive ID"}, status=400)
                base = base.filter(id__lt=int(raw_cursor))
            qs = list(base.order_by("-id")[:51])
            if len(qs) > 50:
                qs = qs[:50]
                next_cursor = qs[-1].id
        else:
            qs = list(base.order_by("-id")[:200])

        # N+1 방지: enrollment/result 를 bulk 조회해 dict 로 lookup.
        # 과거에는 행마다 Enrollment.filter / Result.filter 로 2회씩 쿼리가 발생해
        # 200행 기준 최대 400 쿼리. 현재는 최대 2쿼리로 고정.
        # 🔐 tenant 필터: Submission이 tenant 스코프여도 enrollment_id 참조는 강제 제약이
        # 없으므로 오염 시 다른 tenant 학생 메타가 노출될 수 있다. 명시적으로 tenant 강제.
        enrollment_ids = {int(s.enrollment_id) for s in qs if getattr(s, "enrollment_id", None)}
        enrollment_map: Dict[int, Any] = enrollment_map_for_submission_list(
            tenant=tenant,
            enrollment_ids=enrollment_ids,
        )

        score_map: Dict[int, float] = score_map_for_exam_submission_list(
            tenant=tenant, exam_id=int(exam_id), focus_id=focus_id if not issues_only else None,
            submission_enrollments={s.id: s.enrollment_id for s in qs if s.enrollment_id in enrollment_map},
        )

        items: list[Dict[str, Any]] = []
        for s in qs:
            enrollment_id = getattr(s, "enrollment_id", None)
            s_meta = s.meta or {}
            mr = s_meta.get("manual_review") if isinstance(s_meta, dict) else None
            ai_result = s_meta.get("ai_result") if isinstance(s_meta, dict) else None
            ai_result_dict = ai_result.get("result") if isinstance(ai_result, dict) else None
            stats = s_meta.get("answer_stats") if isinstance(s_meta, dict) else None

            alignment_method = None
            aligned_flag = None
            sheet_version = None
            if isinstance(ai_result_dict, dict):
                alignment_method = ai_result_dict.get("alignment_method")
                aligned_flag = ai_result_dict.get("aligned")
                sheet_version = ai_result_dict.get("version")

            enrollment = enrollment_map.get(int(enrollment_id)) if enrollment_id else None

            items.append(
                {
                    "id": int(s.id),
                    "enrollment_id": int(enrollment_id) if enrollment_id else 0,
                    "student_name": _extract_name_from_enrollment(enrollment),
                    "status": str(getattr(s, "status", "")),
                    "archived": bool(
                        s.status == Submission.Status.SUPERSEDED
                        or (
                            s.status == Submission.Status.FAILED
                            and s.error_message.startswith("discarded:")
                        )
                    ),
                    "source": str(getattr(s, "source", "")),
                    "score": score_map.get(int(s.id)),
                    "created_at": s.created_at.isoformat(),
                    "updated_at": s.updated_at.isoformat(),
                    "file_key": getattr(s, "file_key", None) or "",
                    "has_file": bool(getattr(s, "file_key", None)),
                    "manual_review_required": bool(
                        isinstance(mr, dict) and mr.get("required")
                    ),
                    "manual_review_reasons": (
                        list(mr.get("reasons") or []) if isinstance(mr, dict) else []
                    ),
                    "identifier_status": s_meta.get("identifier_status")
                    if isinstance(s_meta, dict)
                    else None,
                    # 자동채점 진단 필드 (운영자 가시성용)
                    "answer_stats": stats if isinstance(stats, dict) else None,
                    "aligned": aligned_flag,
                    "alignment_method": alignment_method,
                    "sheet_version": sheet_version,
                }
            )

        if issues_only:
            return Response({"items": items, "total": total, "next_cursor": next_cursor}, status=200)
        return Response(items, status=200)
