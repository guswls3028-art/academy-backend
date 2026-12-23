from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_serializer
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndMember, TenantResolvedAndStaff
from apps.domains.community.api.serializers import PostEntitySerializer
from apps.domains.community.services.qna_assignments import QnaRouting, student_lectures, update_owners


class QnaLectureSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    title = serializers.CharField()


class QnaStudentLecturesSerializer(serializers.Serializer):
    lectures = QnaLectureSerializer(many=True)


class QnaTeacherSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class QnaAssignedLectureSerializer(QnaLectureSerializer):
    teacher_id = serializers.IntegerField(allow_null=True)
    teacher_name = serializers.CharField(allow_blank=True)
    state = serializers.CharField(help_text="assigned, unassigned, inactive")


class QnaPostRoutingSerializer(serializers.Serializer):
    lecture_id = serializers.IntegerField(allow_null=True)
    lecture_title = serializers.CharField(allow_blank=True)
    teacher_id = serializers.IntegerField(allow_null=True)
    teacher_name = serializers.CharField(allow_blank=True)
    state = serializers.CharField(help_text="assigned, unassigned, inactive, no_lecture")
    is_mine = serializers.BooleanField()


class CommunityPostCreateSerializer(PostEntitySerializer):
    qna_lecture_id = serializers.IntegerField(required=False, allow_null=True)

    class Meta(PostEntitySerializer.Meta):
        fields = [*PostEntitySerializer.Meta.fields, "qna_lecture_id"]


class CommunityPostReadSerializer(PostEntitySerializer):
    qna_assignment = QnaPostRoutingSerializer(required=False, allow_null=True)

    class Meta(PostEntitySerializer.Meta):
        fields = [*PostEntitySerializer.Meta.fields, "qna_assignment"]


@extend_schema_serializer(many=False)
class StaffCommunityPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    results = CommunityPostReadSerializer(many=True)
    next = serializers.URLField(required=False, allow_null=True)
    previous = serializers.URLField(required=False, allow_null=True)
    qna_counts = serializers.DictField(child=serializers.IntegerField(), required=False)
    my_pending = serializers.IntegerField(required=False)
    unassigned_pending = serializers.IntegerField(required=False)


QNA_PARAMS = [
    OpenApiParameter("post_type", str), OpenApiParameter("q", str),
    OpenApiParameter("page", int), OpenApiParameter("page_size", int),
    OpenApiParameter("qna_assignment", str, enum=["all", "mine", "unassigned"]),
]


class QnaAssignmentDirectorySerializer(serializers.Serializer):
    version = serializers.CharField()
    can_manage = serializers.BooleanField()
    teachers = QnaTeacherSerializer(many=True)
    lectures = QnaAssignedLectureSerializer(many=True)
    my_pending = serializers.IntegerField()
    unassigned_pending = serializers.IntegerField()


class QnaAssignmentChangeSerializer(serializers.Serializer):
    lecture_id = serializers.IntegerField(min_value=1)
    teacher_id = serializers.IntegerField(allow_null=True, min_value=1)


class QnaAssignmentUpdateSerializer(serializers.Serializer):
    expected_version = serializers.CharField(max_length=64)
    items = QnaAssignmentChangeSerializer(many=True, allow_empty=False, max_length=500)


class QnaStudentLecturesView(APIView):
    permission_classes = [TenantResolvedAndMember]

    @extend_schema(responses=QnaStudentLecturesSerializer)
    def get(self, request):
        return Response({"lectures": student_lectures(request)})


class QnaAssignmentDirectoryView(APIView):
    permission_classes = [TenantResolvedAndStaff]

    @extend_schema(responses=QnaAssignmentDirectorySerializer)
    def get(self, request):
        return Response(QnaRouting(request.tenant, request.user.pk).directory())

    @extend_schema(request=QnaAssignmentUpdateSerializer, responses=QnaAssignmentDirectorySerializer)
    def put(self, request):
        form = QnaAssignmentUpdateSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        return Response(update_owners(request.tenant, request.user.pk, form.validated_data))
