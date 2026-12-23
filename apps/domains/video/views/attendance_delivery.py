from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndStaff
from apps.domains.video.services.attendance_delivery import change_requests, delivery, update_delivery


class VideoDeliveryStatusSerializer(serializers.Serializer):
    value = serializers.CharField()
    label = serializers.CharField()


class VideoDeliveryStudentSerializer(serializers.Serializer):
    enrollment_id = serializers.IntegerField()
    student_id = serializers.IntegerField()
    student_name = serializers.CharField()
    attendance_status = serializers.CharField()
    override = serializers.CharField(allow_null=True, help_text="allow, blocked")
    can_watch = serializers.BooleanField()
    started = serializers.BooleanField()
    requested = serializers.BooleanField()
    can_request = serializers.BooleanField()


class VideoDeliverySerializer(serializers.Serializer):
    version = serializers.CharField()
    allowed_statuses = serializers.ListField(child=serializers.CharField(), allow_null=True)
    statuses = VideoDeliveryStatusSerializer(many=True)
    students = VideoDeliveryStudentSerializer(many=True)


class VideoDeliveryUpdateSerializer(serializers.Serializer):
    expected_version = serializers.CharField(max_length=64)
    allowed_statuses = serializers.ListField(
        child=serializers.CharField(max_length=20), allow_null=True, allow_empty=False, max_length=20,
    )


class VideoWatchSelectionSerializer(serializers.Serializer):
    expected_version = serializers.CharField(max_length=64)
    action = serializers.RegexField(r"\A(request|cancel)\Z")
    enrollment_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=2**63 - 1), allow_empty=False, max_length=500,
    )


class VideoAttendanceDeliveryView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(responses=VideoDeliverySerializer)
    def get(self, request, video_id):
        return Response(delivery(request.tenant, video_id))

    @extend_schema(request=VideoDeliveryUpdateSerializer, responses=VideoDeliverySerializer)
    def put(self, request, video_id):
        form = VideoDeliveryUpdateSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        return Response(update_delivery(request.tenant, video_id, form.validated_data))


class VideoWatchRequestView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(request=VideoWatchSelectionSerializer, responses=VideoDeliverySerializer)
    def post(self, request, video_id):
        form = VideoWatchSelectionSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        return Response(change_requests(request.tenant, video_id, form.validated_data))
