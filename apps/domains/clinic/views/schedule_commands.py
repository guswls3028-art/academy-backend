from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndStaff
from ..services.schedule_commands import confirm, preview
from .session_views import SessionViewSet


class ClinicCommandInput(serializers.Serializer):
    command = serializers.CharField(max_length=400)


class ClinicCommandConfirmation(ClinicCommandInput):
    proof = serializers.CharField(max_length=2048)
    confirm_operation = serializers.CharField(max_length=10)
    confirm_count = serializers.IntegerField(min_value=1, max_value=20)


class ClinicCommandWindow(serializers.Serializer):
    start = serializers.CharField()
    end = serializers.CharField()


class ClinicCommandParticipant(serializers.Serializer):
    name = serializers.CharField()
    status = serializers.CharField()


class ClinicCommandRow(serializers.Serializer):
    date = serializers.DateField()
    title = serializers.CharField()
    location = serializers.CharField()
    capacity = serializers.IntegerField()
    booking_mode = serializers.CharField()
    before = ClinicCommandWindow(allow_null=True)
    after = ClinicCommandWindow(allow_null=True)
    notification_teacher = serializers.CharField(allow_null=True)
    participants = ClinicCommandParticipant(many=True)
    blocked = serializers.ListField(child=serializers.CharField())


class ClinicCommandPreview(serializers.Serializer):
    operation = serializers.CharField()
    rows = ClinicCommandRow(many=True)
    proof = serializers.CharField(allow_null=True)
    valid_seconds = serializers.IntegerField()


class ClinicCommandOutcome(serializers.Serializer):
    operation = serializers.CharField()
    first_date = serializers.DateField()
    count = serializers.IntegerField()
    replayed = serializers.BooleanField()


class ScheduleCommandPreviewView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(request=ClinicCommandInput, responses={200: ClinicCommandPreview})
    def post(self, request):
        form = ClinicCommandInput(data=request.data)
        form.is_valid(raise_exception=True)
        return Response(preview(request, **form.validated_data), headers={"Cache-Control": "no-store"})


class ScheduleCommandConfirmView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(request=ClinicCommandConfirmation, responses={200: ClinicCommandOutcome})
    def post(self, request):
        form = ClinicCommandConfirmation(data=request.data)
        form.is_valid(raise_exception=True)
        sessions = SessionViewSet()
        sessions.request = request
        return Response(confirm(request, delete_session=sessions.perform_destroy, **form.validated_data),
                        headers={"Cache-Control": "no-store"})
