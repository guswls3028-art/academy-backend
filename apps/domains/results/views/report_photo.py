"""Students and linked parents submit photos. Only staff may retry processing."""

from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndMember, TenantResolvedAndStaff
from apps.support.results.report_photo_submit import submit
from apps.support.results.report_photos import ocr_state, retry_ocr


class PhotoResult(serializers.Serializer):
    status = serializers.ChoiceField(choices=["submitted"])
    exam_label = serializers.CharField()


class AccountUpload(serializers.Serializer):
    file = serializers.FileField()
    academic_year = serializers.IntegerField()
    semester = serializers.IntegerField()
    exam_round = serializers.ChoiceField(choices=["first", "second"])
    selected_student_id = serializers.IntegerField(required=False)


class AccountPhotoView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndMember]
    parser_classes = [MultiPartParser]

    @extend_schema(operation_id="school_report_account_photo", request=AccountUpload, responses=PhotoResult)
    def post(self, request):
        return Response(submit(request))


class OcrResponse(serializers.Serializer):
    status = serializers.ChoiceField(choices=["pending", "completed", "failed"])


class PhotoOcrRetryView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(operation_id="school_report_photo_retry", request=None, responses=OcrResponse)
    def post(self, request, file_id):
        photo = retry_ocr(request.tenant, file_id)
        photo.refresh_from_db(fields=["ocr_status", "ocr_requested_at"])
        return Response({"status": ocr_state(photo)})
