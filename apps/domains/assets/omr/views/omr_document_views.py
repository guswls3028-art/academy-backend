# apps/domains/assets/omr/views/omr_document_views.py
"""
OMR Document API Views — SSOT 기반 OMR 생성

⚠️ 테넌트 격리: 모든 뷰에서 request.tenant를 사용하여 로고/시험 resolve.
시험 조회 시 tenant-filtered queryset 사용.
"""
from __future__ import annotations

import re

from django.http import HttpResponse

from ..services.print_options import apply_print_options

from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from rest_framework import serializers
from drf_spectacular.utils import extend_schema

from apps.core.permissions import TenantResolvedAndStaff
from apps.domains.assets.omr.dto.omr_document import MAX_ESSAY_QUESTIONS, OMRDocument
from apps.domains.assets.omr.services.meta_generator import MAX_MC_QUESTIONS
from apps.domains.assets.omr.services.omr_document_service import OMRDocumentService
from apps.domains.assets.omr.renderer.html_renderer import OMRHtmlRenderer
from apps.domains.assets.omr.renderer.pdf_renderer import OMRPdfRenderer
from apps.support.omr.essay_score_marks import (
    essay_score_marks_state,
    set_essay_score_marks,
)
from apps.support.omr.view_dependencies import IsTeacherOrAdmin, get_exam_for_omr_document


def _get_exam(tenant, exam_id: int):
    """테넌트 격리된 시험 조회."""
    return get_exam_for_omr_document(tenant=tenant, exam_id=exam_id)


def _parse_omr_params(data: dict) -> dict:
    """요청 데이터에서 OMR 파라미터 추출 + 유효성 검사."""
    params = {}
    if "exam_title" in data and data["exam_title"]:
        params["exam_title"] = str(data["exam_title"])[:100]
    if "lecture_name" in data:
        params["lecture_name"] = str(data.get("lecture_name", ""))[:100]
    if "session_name" in data:
        params["session_name"] = str(data.get("session_name", ""))[:100]
    if "mc_count" in data:
        params["mc_count"] = serializers.IntegerField(
            min_value=0,
            max_value=MAX_MC_QUESTIONS,
        ).run_validation(data["mc_count"])
    if "essay_count" in data:
        params["essay_count"] = serializers.IntegerField(
            min_value=0,
            max_value=MAX_ESSAY_QUESTIONS,
        ).run_validation(data["essay_count"])
    if "essay_numbering" in data:
        params["essay_numbering"] = serializers.ChoiceField(
            choices=("continuous", "separate"),
        ).run_validation(data["essay_numbering"])
    if "n_choices" in data:
        params["n_choices"] = serializers.ChoiceField(
            choices=[5],
        ).run_validation(data["n_choices"])
    if "include_optional_essay_area" in data:
        params["include_optional_essay_area"] = serializers.BooleanField().run_validation(
            data["include_optional_essay_area"]
        )
    for field_name in ("choice_question_numbers", "essay_question_numbers"):
        if field_name in data:
            params[field_name] = serializers.ListField(
                child=serializers.IntegerField(min_value=1),
                allow_empty=True,
            ).run_validation(data[field_name])
    return params


def _prepare_print(doc: OMRDocument, data) -> tuple[OMRDocument | None, Response | None]:
    grid = None
    if "essay_score_grid" in data:
        grid = serializers.ChoiceField(choices=("auto", "paper", "exam")).run_validation(data["essay_score_grid"])
    errors = doc.validate()
    if grid == "paper" and not doc.essay_count:
        errors.append("교사 채점란을 인쇄하려면 서술형 문항을 추가해 주세요.")
    if grid == "exam" and not doc.essay_score_layout_marks:
        errors.append("저장된 시험 문항과 채점란 설정을 확인한 뒤 다시 인쇄해 주세요.")
    if errors:
        return None, Response({"detail": errors}, status=status.HTTP_400_BAD_REQUEST)
    if grid == "paper" or (
        grid == "auto" and doc.essay_count and doc.print_essay_score_grid_by_default
        and not doc.essay_score_layout_marks
    ):
        doc = doc.with_paper_score_grid()
    return doc, None


def _safe_filename(title: str) -> str:
    """파일명 안전 문자열."""
    safe = re.sub(r'[^\w가-힣 _-]', '', title).strip()
    return safe or "OMR"


def _render_preview_response(doc: OMRDocument) -> HttpResponse:
    """OMRDocument → HTML preview response. 모든 생성 경로의 SSOT."""
    html = OMRHtmlRenderer().render(doc)
    return HttpResponse(html, content_type="text/html; charset=utf-8")


def _render_pdf_response(doc: OMRDocument, *, tenant, packets=None) -> HttpResponse:
    if packets:
        from ..renderer.packet_pdf import render_packets

        pdf_bytes = render_packets(doc, packets)
    else:
        doc = OMRDocumentService.fetch_logo_bytes(doc, tenant=tenant)
        pdf_bytes = OMRPdfRenderer().render(doc)

    filename = _safe_filename(doc.exam_title)
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}_OMR.pdf"'
    if packets:
        response["Cache-Control"] = "private, no-store"
    return response


def _build_exam_doc(*, request, exam_id: int) -> tuple[OMRDocument | None, Response | None]:
    """시험 기반 OMRDocument 생성. validation error는 DRF Response로 반환."""
    exam = _get_exam(request.tenant, exam_id)
    params = _parse_omr_params(request.data)
    params.pop("essay_numbering", None)  # Exam setting owns its printed labels.
    doc = OMRDocumentService.from_exam(
        exam=exam, tenant=request.tenant, **params
    )
    doc = apply_print_options(doc, request.data, exam=exam, tenant=request.tenant)
    return _prepare_print(doc, request.data)


def _build_tools_doc(*, request) -> tuple[OMRDocument | None, Response | None]:
    """도구 기반 OMRDocument 생성. validation error는 DRF Response로 반환."""
    data = request.data
    exam_title = str(data.get("exam_title", "시험 답안지"))[:100]
    params = _parse_omr_params(data)
    params.pop("exam_title", None)

    doc = OMRDocumentService.from_params(
        tenant=request.tenant,
        exam_title=exam_title,
        **params,
    )
    return _prepare_print(apply_print_options(doc, data), data)


# ──────────────────────────────────────────────
# Exam-bound endpoints
# ──────────────────────────────────────────────

class ExamOMRDefaultsView(APIView):
    """
    GET /api/v1/exams/{exam_id}/omr/defaults/

    시험 기반 OMR 기본값 반환 (시험명, 강의명, 차시명, 문항수, 로고 URL).
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def get(self, request, exam_id: int):
        exam = _get_exam(request.tenant, exam_id)
        doc = OMRDocumentService.from_exam(exam=exam, tenant=request.tenant)
        return Response(doc.to_defaults_dict(), status=status.HTTP_200_OK)


class ExamOMRPreviewView(APIView):
    """
    POST /api/v1/exams/{exam_id}/omr/preview/

    시험 기반 OMR HTML 프리뷰 반환.
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def post(self, request, exam_id: int):
        doc, err = _build_exam_doc(request=request, exam_id=exam_id)
        if err:
            return err
        return _render_preview_response(doc)


class ExamOMRPdfView(APIView):
    """
    POST /api/v1/exams/{exam_id}/omr/pdf/

    시험 기반 OMR PDF 다운로드 (실제 application/pdf).
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def post(self, request, exam_id: int):
        doc, err = _build_exam_doc(request=request, exam_id=exam_id)
        if err:
            return err
        if "packet_pages" in request.data:
            from apps.support.omr.packet import issue_packets

            pages = serializers.IntegerField(min_value=2, max_value=4).run_validation(request.data["packet_pages"])
            copies = serializers.IntegerField(min_value=1, max_value=30).run_validation(request.data.get("copies", 1))
            try:
                packets = issue_packets(
                    tenant=request.tenant, exam=_get_exam(request.tenant, exam_id), doc=doc, count=pages, copies=copies,
                )
            except ValueError as exc:
                raise serializers.ValidationError({"detail": str(exc)}) from exc
            return _render_pdf_response(doc, tenant=request.tenant, packets=packets)
        return _render_pdf_response(doc, tenant=request.tenant)


class EssayScoreMarksStateSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()
    available = serializers.BooleanField()
    printed = serializers.BooleanField()
    reason = serializers.CharField(allow_blank=True)
    essay_count = serializers.IntegerField()
    max_score = serializers.FloatField()
    beta = serializers.BooleanField()


class EssayScoreMarksUpdateSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()


class ExamOMREssayScoreMarksView(APIView):
    """
    GET/PATCH /api/v1/exams/{exam_id}/omr/essay-score-marks/

    Beta 서술형 교사 채점란 설정. PATCH {"enabled": bool}는 문항 편집과 같은
    구조 소유권·템플릿 봉인 규칙을 따른다. 배치할 수 없으면 400과 사유를 반환한다.
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.request.method == "PATCH":
            permissions.append(IsTeacherOrAdmin())
        return permissions

    @extend_schema(request=None, responses=EssayScoreMarksStateSerializer)
    def get(self, request, exam_id: int):
        exam = _get_exam(request.tenant, exam_id)
        return Response(essay_score_marks_state(exam=exam, tenant=request.tenant))

    @extend_schema(request=EssayScoreMarksUpdateSerializer, responses=EssayScoreMarksStateSerializer)
    def patch(self, request, exam_id: int):
        exam = _get_exam(request.tenant, exam_id)
        if "enabled" not in request.data:
            return Response(
                {"enabled": ["켜기 또는 끄기를 선택해 주세요."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        enabled = serializers.BooleanField().run_validation(request.data.get("enabled"))
        state = set_essay_score_marks(exam=exam, tenant=request.tenant, enabled=enabled)
        return Response(state, status=status.HTTP_200_OK)


# ──────────────────────────────────────────────
# Standalone (Tools) endpoints
# ──────────────────────────────────────────────

class ToolsOMRPreviewView(APIView):
    """
    POST /api/v1/tools/omr/preview/

    도구 페이지용 OMR HTML 프리뷰 (시험 없이 직접 파라미터).
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def post(self, request):
        doc, err = _build_tools_doc(request=request)
        if err:
            return err
        return _render_preview_response(doc)


class ToolsOMRPdfView(APIView):
    """
    POST /api/v1/tools/omr/pdf/

    도구 페이지용 OMR PDF 다운로드.
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def post(self, request):
        doc, err = _build_tools_doc(request=request)
        if err:
            return err
        return _render_pdf_response(doc, tenant=request.tenant)
