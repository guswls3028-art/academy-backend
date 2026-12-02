from __future__ import annotations

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.domains.results.permissions import IsTeacherOrAdmin
from apps.domains.results.services.exam_result_excel_import import (
    ExamResultWorkbookError,
)
from apps.domains.results.services.manual_exam_grading import (
    ManualExamGradingError,
    apply_manual_grading,
    build_manual_grading_sheet,
    plan_manual_grading,
)
from apps.support.results.admin_exam_dependencies import (
    get_regular_active_exam_for_tenant,
)


class MissingPaperScoresSerializer(serializers.Serializer):
    submission_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    expected_version = serializers.CharField(max_length=64)
    scores = serializers.DictField(allow_empty=False)


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


class AdminExamManualGradingView(APIView):
    permission_classes = [IsAuthenticated, IsTeacherOrAdmin]

    def get(self, request, exam_id: int):
        exam = get_regular_active_exam_for_tenant(
            exam_id=int(exam_id),
            tenant=request.tenant,
        )
        try:
            payload = build_manual_grading_sheet(
                exam=exam,
                tenant=request.tenant,
            )
        except ExamResultWorkbookError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(payload)

    @extend_schema(
        request=MissingPaperScoresSerializer,
        responses={200: dict, 400: dict, 409: dict},
        description="Complete only missing OMR scores by question ID and return the current grade. "
                    "A stale version returns 409 without changing any scores.",
    )
    def patch(self, request, exam_id: int):
        from apps.domains.results.services.complete_paper_scores import (
            PaperScoreConflict, complete_paper_scores,
        )

        exam = get_regular_active_exam_for_tenant(exam_id=int(exam_id), tenant=request.tenant)
        payload = MissingPaperScoresSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            grade = complete_paper_scores(
                exam=exam, tenant=request.tenant, user_id=request.user.pk, **payload.validated_data,
            )
        except PaperScoreConflict as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        except (ManualExamGradingError, ExamResultWorkbookError) as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(grade)

    def post(self, request, exam_id: int):
        exam = get_regular_active_exam_for_tenant(
            exam_id=int(exam_id),
            tenant=request.tenant,
        )
        try:
            plan = plan_manual_grading(
                exam=exam,
                tenant=request.tenant,
                payload=request.data,
            )
        except ExamResultWorkbookError as exc:
            raise ValidationError({"detail": str(exc)}) from exc

        should_apply = _truthy(request.data.get("apply"))
        if not should_apply:
            return Response(plan.as_payload(), status=status.HTTP_200_OK)
        if not plan.can_apply:
            return Response(
                plan.as_payload(),
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            result = apply_manual_grading(
                plan=plan,
                user_id=int(request.user.id),
            )
        except ManualExamGradingError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(result, status=status.HTTP_200_OK)
