from __future__ import annotations

from django.http import HttpResponse

try:
    from drf_spectacular.types import OpenApiTypes
    from drf_spectacular.utils import OpenApiParameter, extend_schema
except ModuleNotFoundError as exc:
    if exc.name != "drf_spectacular":
        raise

    class OpenApiTypes:  # type: ignore[no-redef]
        BINARY = bytes

    def extend_schema(*args, **kwargs):  # type: ignore[no-redef]
        def decorator(view):
            return view

        return decorator

    _print_parameters = []
else:
    _print_parameters = [OpenApiParameter(
        "pdf_sheets", str,
        description="Comma-separated selection of summary, questions, trends, ranking, answers for one PDF. Omit for XLSX.",
    )]

from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.domains.results.permissions import IsTeacherOrAdmin
from apps.domains.results.services.exam_result_excel_import import (
    ExamResultWorkbookError,
    MAX_UPLOAD_BYTES,
    apply_exam_result_import,
    build_exam_result_template,
    build_exam_wrong_note_export,
    plan_exam_result_import,
)
from apps.domains.results.services.exam_analysis_export import (
    build_exam_analysis_export,
)
from apps.support.results.admin_exam_dependencies import (
    get_regular_active_exam_for_tenant,
)


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


class AdminExamResultExcelTemplateView(APIView):
    permission_classes = [IsAuthenticated, IsTeacherOrAdmin]

    def get(self, request, exam_id: int):
        exam = get_regular_active_exam_for_tenant(
            exam_id=int(exam_id),
            tenant=request.tenant,
        )
        try:
            payload = build_exam_result_template(exam=exam, tenant=request.tenant)
        except ExamResultWorkbookError as exc:
            raise ValidationError({"detail": str(exc)}) from exc

        response = HttpResponse(
            payload,
            content_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
        )
        response["Content-Disposition"] = (
            f'attachment; filename="exam_{int(exam.id)}_results.xlsx"'
        )
        return response


class AdminExamWrongNoteExcelExportView(APIView):
    permission_classes = [IsAuthenticated, IsTeacherOrAdmin]

    @extend_schema(
        responses={
            (
                200,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ): OpenApiTypes.BINARY
        }
    )
    def get(self, request, exam_id: int):
        exam = get_regular_active_exam_for_tenant(
            exam_id=int(exam_id),
            tenant=request.tenant,
        )
        try:
            payload = build_exam_wrong_note_export(
                exam=exam,
                tenant=request.tenant,
            )
        except ExamResultWorkbookError as exc:
            raise ValidationError({"detail": str(exc)}) from exc

        response = HttpResponse(
            payload,
            content_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
        )
        response["Content-Disposition"] = (
            f'attachment; filename="exam_{int(exam.id)}_wrong_notes.xlsx"'
        )
        response["Cache-Control"] = "private, no-store"
        return response


class AdminExamAnalysisExcelExportView(APIView):
    permission_classes = [IsAuthenticated, IsTeacherOrAdmin]

    @extend_schema(
        parameters=_print_parameters,
        responses={
            (200, "application/pdf"): OpenApiTypes.BINARY,
            (
                200,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ): OpenApiTypes.BINARY
        }
    )
    def get(self, request, exam_id: int):
        exam = get_regular_active_exam_for_tenant(
            exam_id=int(exam_id),
            tenant=request.tenant,
        )
        sheets = request.query_params.getlist("pdf_sheets")
        if len(sheets) > 1:
            raise ValidationError({"detail": "인쇄할 시트를 한 번만 지정해 주세요."})
        try:
            payload = build_exam_analysis_export(
                exam=exam, tenant=request.tenant, pdf_sheets=sheets[0] if sheets else None,
            )
        except ExamResultWorkbookError as exc:
            raise ValidationError({"detail": str(exc)}) from exc

        mime = "application/pdf" if sheets else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        extension = "pdf" if sheets else "xlsx"
        response = HttpResponse(payload, content_type=mime)
        response["Content-Disposition"] = (
            f'attachment; filename="exam_{int(exam.id)}_analysis.{extension}"'
        )
        response["Cache-Control"] = "private, no-store"
        return response


class AdminExamResultExcelImportView(APIView):
    permission_classes = [IsAuthenticated, IsTeacherOrAdmin]

    def post(self, request, exam_id: int):
        exam = get_regular_active_exam_for_tenant(
            exam_id=int(exam_id),
            tenant=request.tenant,
        )
        uploaded = request.FILES.get("file")
        if uploaded is None:
            raise ValidationError({"detail": "엑셀 파일을 선택해 주세요."})
        filename = str(getattr(uploaded, "name", "") or "")
        if not filename.lower().endswith(".xlsx"):
            raise ValidationError({"detail": ".xlsx 파일만 업로드할 수 있습니다."})
        if int(getattr(uploaded, "size", 0) or 0) > MAX_UPLOAD_BYTES:
            raise ValidationError({"detail": "엑셀 파일은 10MB 이하만 업로드할 수 있습니다."})

        try:
            plan = plan_exam_result_import(
                exam=exam,
                tenant=request.tenant,
                filename=filename,
                workbook_bytes=uploaded.read(),
            )
        except ExamResultWorkbookError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        should_apply = _truthy(request.data.get("apply"))
        if not should_apply:
            return Response(plan.as_payload(), status=status.HTTP_200_OK)
        if not plan.can_apply:
            return Response(plan.as_payload(), status=status.HTTP_400_BAD_REQUEST)

        try:
            result = apply_exam_result_import(plan=plan)
        except ExamResultWorkbookError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(result, status=status.HTTP_200_OK)
