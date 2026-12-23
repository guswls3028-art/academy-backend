"""Staff collection settings and authenticated self-reported review numbers."""

from django.db import transaction
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndMember, TenantResolvedAndStaff
from apps.domains.results.services.wrong_note_reports import save_report, set_collection, student_reports
from apps.support.results.parent_comment_dependencies import get_request_student, is_request_parent


class ReportMaterial(serializers.Serializer):
    type = serializers.ChoiceField(choices=["exam", "homework"])
    id = serializers.IntegerField(min_value=1)


class CollectionUpdate(ReportMaterial):
    lecture_id = serializers.IntegerField(min_value=1)
    enabled = serializers.BooleanField()
    expected_version = serializers.RegexField("^[a-f0-9]{64}$")


class CollectionState(serializers.Serializer):
    collection_enabled = serializers.BooleanField()
    collection_version = serializers.CharField()


class ReportUpdate(ReportMaterial):
    enrollment_id = serializers.IntegerField(min_value=1)
    expected_version = serializers.RegexField("^[a-f0-9]{64}$")
    numbers = serializers.ListField(child=serializers.IntegerField(min_value=1), max_length=100)

    def validate_numbers(self, value):
        if any(type(number) is not int for number in self.initial_data["numbers"]):
            raise serializers.ValidationError("문항 번호는 정수로 선택해 주세요.")
        return value


class SavedReport(serializers.Serializer):
    numbers = serializers.ListField(child=serializers.IntegerField())
    version = serializers.CharField()


class CollectedReport(SavedReport):
    enrollment_id = serializers.IntegerField()


class StudentReportRow(ReportMaterial):
    enrollment_id = serializers.IntegerField()
    lecture_id = serializers.IntegerField()
    lecture_title = serializers.CharField()
    session_order = serializers.IntegerField()
    title = serializers.CharField()
    question_numbers = serializers.ListField(child=serializers.IntegerField())
    numbers = serializers.ListField(child=serializers.IntegerField(), allow_null=True)
    version = serializers.CharField()


class StudentReportList(serializers.Serializer):
    can_edit = serializers.BooleanField()
    results = StudentReportRow(many=True)


class StudentReportFilter(serializers.Serializer):
    session_id = serializers.IntegerField(min_value=1, required=False)


class WrongNoteCollectionView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(request=CollectionUpdate, responses=CollectionState)
    def put(self, request):
        form = CollectionUpdate(data=request.data)
        form.is_valid(raise_exception=True)
        return Response(set_collection(tenant=request.tenant, data=form.validated_data))


class MyWrongNoteReportsView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndMember]

    @extend_schema(
        parameters=[StudentReportFilter, OpenApiParameter("X-Student-Id", int, OpenApiParameter.HEADER)],
        responses=StudentReportList,
    )
    def get(self, request):
        student = get_request_student(request)
        if not student:
            raise PermissionDenied("학생 또는 연결된 자녀 계정으로 이용해 주세요.")
        form = StudentReportFilter(data=request.query_params)
        form.is_valid(raise_exception=True)
        rows = student_reports(tenant=request.tenant, student=student, **form.validated_data)
        return Response(
            {"can_edit": not is_request_parent(request), "results": rows},
            headers={"Cache-Control": "private, no-store"},
        )

    @extend_schema(request=ReportUpdate, responses=SavedReport)
    @transaction.atomic
    def put(self, request):
        if is_request_parent(request):
            raise PermissionDenied("오답 번호는 학생 본인이 제출할 수 있습니다.")
        student = get_request_student(request, for_update=True)
        if not student:
            raise PermissionDenied("학생 본인만 제출할 수 있습니다.")
        form = ReportUpdate(data=request.data)
        form.is_valid(raise_exception=True)
        return Response(save_report(tenant=request.tenant, student=student, data=form.validated_data))
