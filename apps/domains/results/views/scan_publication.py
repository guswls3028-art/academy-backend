from uuid import uuid4

from django.db import transaction
from django.http import HttpResponse
from django.utils.crypto import constant_time_compare
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from academy.adapters.db.django.repositories_exams import regular_active_exam_for_tenant
from apps.domains.results.guards.exam_enrollment_guard import validate_exam_enrollment_readable
from apps.domains.results.models import Result, ScanPublication
from apps.domains.results.permissions import IsStudent, IsTeacherOrAdmin
from apps.domains.results.services.scan_publication import paper_for, read_page
from apps.domains.results.services.student_result_service import get_my_exam_result_data
from apps.support.results.grading_dependencies import lock_exam_and_score_edit_scope_for_grading


class ScanDecisionSerializer(serializers.Serializer):
    expected_version = serializers.RegexField(r"\A[a-f0-9]{64}\Z")
    published = serializers.BooleanField()
    verified = serializers.BooleanField(required=False)

    def validate(self, attrs):
        if type(self.initial_data.get("published")) is not bool:
            raise serializers.ValidationError("공개 여부를 확인해 주세요.")
        if attrs["published"] and self.initial_data.get("verified") is not True:
            raise serializers.ValidationError("모든 쪽의 학생과 공개 범위를 직접 확인해 주세요.")
        return attrs


class ScanSettingsSerializer(serializers.Serializer):
    version = serializers.CharField()
    pages = serializers.IntegerField()
    published = serializers.BooleanField()


def _staff_paper(request, exam_id, enrollment_id, *, lock=False):
    tenant = request.tenant
    exam = regular_active_exam_for_tenant(exam_id, tenant)
    if not exam:
        raise NotFound()
    results = Result.objects.filter(
        target_type="exam", target_id=exam_id, enrollment_id=enrollment_id, enrollment__tenant=tenant,
    )
    result = (results.select_for_update(of=("self",)) if lock else results).first()
    if not result:
        raise NotFound()
    validate_exam_enrollment_readable(exam, enrollment_id)
    paper = paper_for(result=result, tenant=tenant)
    if not paper:
        raise NotFound()
    return result, paper


def _student_paper(request, exam_id):
    data = get_my_exam_result_data(request, exam_id, tenant=request.tenant, scan_only=True)
    offer = data.get("scan_review")
    if not offer:
        raise NotFound()
    result = Result.objects.filter(
        target_type="exam", target_id=exam_id, enrollment_id=data.get("enrollment_id"),
        enrollment__tenant=request.tenant, enrollment__student__user=request.user,
    ).first()
    paper = paper_for(result=result, tenant=request.tenant, student_only=True)
    if not paper or paper.version != offer["version"]:
        raise NotFound()
    return paper


def _preview(request, page, resolve):
    paper = resolve()
    if not 1 <= page <= paper.pages or not constant_time_compare(
        request.query_params.get("version", ""), paper.version,
    ):
        raise NotFound()
    try:
        mime, body = read_page(paper, page)
    except Exception:
        return Response({"detail": "스캔을 표시하지 못했습니다. 원본 상태를 확인하고 다시 시도하세요."}, status=503)
    if resolve().version != paper.version:
        raise NotFound()
    response = HttpResponse(body, content_type=mime)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "default-src 'none'"
    return response


class AdminScanDecisionView(APIView):
    permission_classes = [IsAuthenticated, IsTeacherOrAdmin]

    @extend_schema(request=ScanDecisionSerializer, responses=ScanSettingsSerializer)
    @transaction.atomic
    def put(self, request, exam_id, enrollment_id):
        form = ScanDecisionSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        draft = form.validated_data
        lock_exam_and_score_edit_scope_for_grading(exam_id=exam_id, tenant_id=request.tenant.pk)
        result, paper = _staff_paper(request, exam_id, enrollment_id, lock=True)
        if not constant_time_compare(paper.version, draft["expected_version"]):
            return Response({"detail": "답안지나 권한이 변경됐습니다. 다시 확인해 주세요."}, status=409)
        ScanPublication.objects.update_or_create(result=result, defaults={
            "reviewed_source": paper.source, "revision": uuid4(), "published": draft["published"],
            "reviewed_by_id": request.user.pk,
        })
        return Response(_staff_paper(request, exam_id, enrollment_id)[1].settings())


_VERSION = OpenApiParameter("version", str, OpenApiParameter.QUERY, required=True)


class AdminScanPageView(APIView):
    permission_classes = [IsAuthenticated, IsTeacherOrAdmin]

    @extend_schema(parameters=[_VERSION], responses=OpenApiTypes.BINARY)
    def get(self, request, exam_id, enrollment_id, page):
        return _preview(request, page, lambda: _staff_paper(request, exam_id, enrollment_id)[1])


class StudentScanPageView(APIView):
    permission_classes = [IsAuthenticated, IsStudent]

    @extend_schema(parameters=[_VERSION], responses=OpenApiTypes.BINARY)
    def get(self, request, exam_id, page):
        return _preview(request, page, lambda: _student_paper(request, exam_id))
