from django.db import transaction
from django.http import HttpResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.api.common.query_params import parse_query_int
from apps.core.permissions import TenantResolvedAndMember
from apps.domains.results.permissions import IsTeacherOrAdmin
from apps.domains.results.services import question_type_excel
from apps.domains.results.services.question_type_report import type_report
from apps.domains.results.services.question_types import catalog, change_type, exam_types


class QuestionTypeInputSerializer(serializers.Serializer):
    subject = serializers.CharField(max_length=60, required=False, allow_blank=True)
    unit = serializers.CharField(max_length=100)
    name = serializers.CharField(max_length=100)

    def to_internal_value(self, data):
        if isinstance(data, dict) and any(
            not isinstance(data[key], str) for key in ("subject", "unit", "name") if key in data
        ):
            raise serializers.ValidationError("과목·단원·유형은 텍스트로 입력해 주세요.")
        return super().to_internal_value(data)


class QuestionTypeEditSerializer(QuestionTypeInputSerializer):
    unit = serializers.CharField(max_length=100, required=False)
    name = serializers.CharField(max_length=100, required=False)
    expected_version = serializers.CharField(max_length=64)

    def validate(self, attrs):
        if not {"subject", "unit", "name"}.intersection(attrs):
            raise serializers.ValidationError("수정할 내용을 입력해 주세요.")
        return attrs


class QuestionTypeItemSerializer(QuestionTypeInputSerializer):
    id = serializers.IntegerField()
    usage_count = serializers.IntegerField()


class QuestionTypeCatalogSerializer(serializers.Serializer):
    version = serializers.CharField()
    items = QuestionTypeItemSerializer(many=True)


class QuestionTypeFileSerializer(serializers.Serializer):
    file = serializers.FileField()


class QuestionTypeImportSerializer(QuestionTypeFileSerializer):
    version = serializers.CharField(max_length=64)


class QuestionTypeRowSerializer(QuestionTypeInputSerializer):
    row = serializers.IntegerField()
    status = serializers.ChoiceField(choices=["new", "existing", "duplicate", "invalid"])
    reason = serializers.CharField(allow_blank=True)


class QuestionTypePreviewSerializer(serializers.Serializer):
    version = serializers.CharField()
    rows = QuestionTypeRowSerializer(many=True)
    can_apply = serializers.BooleanField()


class QuestionTypeLinkSerializer(serializers.Serializer):
    question_id = serializers.IntegerField(min_value=1)
    type_id = serializers.IntegerField(min_value=1, allow_null=True)


class QuestionTypeAssignmentsInputSerializer(serializers.Serializer):
    expected_version = serializers.CharField(max_length=64)
    questions = QuestionTypeLinkSerializer(many=True)


class NumberedQuestionTypeLinkSerializer(QuestionTypeLinkSerializer):
    question_number = serializers.IntegerField()


class QuestionTypeAssignmentsSerializer(serializers.Serializer):
    version = serializers.CharField()
    questions = NumberedQuestionTypeLinkSerializer(many=True)


class QuestionTypeCountsSerializer(serializers.Serializer):
    correct = serializers.IntegerField()
    wrong = serializers.IntegerField()
    graded = serializers.IntegerField()
    rate = serializers.FloatField(allow_null=True)


class QuestionTypePerformanceSerializer(QuestionTypeInputSerializer):
    type_id = serializers.IntegerField()
    question_numbers = serializers.ListField(child=serializers.IntegerField())
    group = QuestionTypeCountsSerializer()
    student = QuestionTypeCountsSerializer(allow_null=True)


class QuestionTypeReportSerializer(serializers.Serializer):
    lecture_id = serializers.IntegerField()
    enrollment_id = serializers.IntegerField(allow_null=True)
    unclassified_count = serializers.IntegerField()
    items = QuestionTypePerformanceSerializer(many=True)


def _validated(serializer, request):
    form = serializer(data=request.data)
    form.is_valid(raise_exception=True)
    return form.validated_data


class _StaffTypesView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndMember, IsTeacherOrAdmin]


class FeedbackHistorySerializer(serializers.Serializer):
    numbers = serializers.ListField(child=serializers.IntegerField())
    exams = serializers.IntegerField()
    correct = serializers.IntegerField()
    partial = serializers.IntegerField()
    wrong = serializers.IntegerField()


class FeedbackContextSerializer(serializers.Serializer):
    history = FeedbackHistorySerializer(many=True)
    references = serializers.ListField(child=serializers.CharField())


class FeedbackContextView(_StaffTypesView):
    @extend_schema(responses=FeedbackContextSerializer)
    def get(self, request, exam_id: int, enrollment_id: int):
        from rest_framework.exceptions import NotFound
        from apps.core.services.learning_features import learning_features_enabled
        from apps.domains.results.services.feedback_context import feedback_context

        if not learning_features_enabled(request.tenant):
            raise NotFound()
        context = feedback_context(request.tenant, exam_id, enrollment_id)
        return Response(context, headers={"Cache-Control": "private, no-store"})


class QuestionTypesView(_StaffTypesView):
    @extend_schema(responses=QuestionTypeCatalogSerializer)
    def get(self, request):
        return Response(catalog(request.tenant))

    @extend_schema(request=QuestionTypeInputSerializer, responses={201: QuestionTypeCatalogSerializer})
    @transaction.atomic
    def post(self, request):
        return Response(change_type(request.tenant, _validated(QuestionTypeInputSerializer, request)), status=201)


class QuestionTypeDetailView(_StaffTypesView):
    @extend_schema(request=QuestionTypeEditSerializer, responses=QuestionTypeCatalogSerializer)
    @transaction.atomic
    def patch(self, request, type_id):
        return Response(change_type(request.tenant, _validated(QuestionTypeEditSerializer, request), type_id=type_id))

    @extend_schema(
        parameters=[OpenApiParameter("expected_version", str, required=True)],
        responses={200: QuestionTypeCatalogSerializer},
    )
    @transaction.atomic
    def delete(self, request, type_id):
        return Response(change_type(request.tenant, request.query_params, type_id=type_id, remove=True))


_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class QuestionTypeTemplateView(_StaffTypesView):
    @extend_schema(responses={(200, _MIME): OpenApiTypes.BINARY})
    def get(self, request):
        response = HttpResponse(question_type_excel.template(), content_type=_MIME)
        response["Content-Disposition"] = 'attachment; filename="question-types.xlsx"'
        return response


class QuestionTypePreviewView(_StaffTypesView):
    parser_classes = [MultiPartParser]

    @extend_schema(request=QuestionTypeFileSerializer, responses=QuestionTypePreviewSerializer)
    def post(self, request):
        data = _validated(QuestionTypeFileSerializer, request)
        upload = question_type_excel.read_upload(data["file"])
        return Response(question_type_excel.preview(request.tenant, upload)[0])


class QuestionTypeImportView(_StaffTypesView):
    parser_classes = [MultiPartParser]

    @extend_schema(request=QuestionTypeImportSerializer, responses=QuestionTypeCatalogSerializer)
    def post(self, request):
        data = _validated(QuestionTypeImportSerializer, request)
        upload = question_type_excel.read_upload(data["file"])
        return Response(question_type_excel.apply_upload(request.tenant, upload, data["version"]))


class ExamQuestionTypesView(_StaffTypesView):
    @extend_schema(responses=QuestionTypeAssignmentsSerializer)
    def get(self, request, exam_id):
        return Response(exam_types(request.tenant, exam_id))

    @extend_schema(request=QuestionTypeAssignmentsInputSerializer, responses=QuestionTypeAssignmentsSerializer)
    @transaction.atomic
    def put(self, request, exam_id):
        update = _validated(QuestionTypeAssignmentsInputSerializer, request)
        return Response(exam_types(request.tenant, exam_id, update=update))


class QuestionTypeReportView(_StaffTypesView):
    @extend_schema(
        parameters=[OpenApiParameter("lecture_id", int, required=True), OpenApiParameter("enrollment_id", int)],
        responses=QuestionTypeReportSerializer,
    )
    def get(self, request, exam_id):
        lecture_id = parse_query_int(request.query_params, "lecture_id", min_value=1, max_value=2**63 - 1)
        enrollment_id = parse_query_int(request.query_params, "enrollment_id", min_value=1, max_value=2**63 - 1)
        if not lecture_id:
            raise serializers.ValidationError({"lecture_id": "강의를 선택해 주세요."})
        return Response(type_report(request.tenant, exam_id, lecture_id, enrollment_id))
