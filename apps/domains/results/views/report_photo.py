"""No cookies or student credentials are accepted on the link-only endpoint."""

from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from apps.core.permissions import TenantResolved, TenantResolvedAndMember, TenantResolvedAndStaff
from apps.support.results.report_photo_submit import submit
from apps.support.results.report_photos import ocr_state, retry_ocr


class PhotoResult(serializers.Serializer):
    status = serializers.ChoiceField(choices=["ready", "submitted"])
    exam_label = serializers.CharField()


class LinkUpload(serializers.Serializer):
    token = serializers.CharField(write_only=True, max_length=43)
    file = serializers.FileField(required=False)


class AccountUpload(serializers.Serializer):
    file = serializers.FileField()
    academic_year = serializers.IntegerField()
    semester = serializers.IntegerField()
    exam_round = serializers.ChoiceField(choices=["first", "second"])
    selected_student_id = serializers.IntegerField(required=False)


class PhotoLinkThrottle(AnonRateThrottle):
    scope = "report_photo"
    rate = "90/min"


@method_decorator(never_cache, name="dispatch")
@method_decorator(sensitive_post_parameters("token", "file"), name="dispatch")
class PhotoLinkView(APIView):
    authentication_classes = []
    permission_classes = [TenantResolved]
    throttle_classes = [PhotoLinkThrottle]
    parser_classes = [JSONParser, MultiPartParser]

    @extend_schema(operation_id="school_report_photo_link", request=LinkUpload, responses=PhotoResult)
    def post(self, request):
        return Response(submit(request, public=True))


class AccountPhotoView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndMember]
    parser_classes = [MultiPartParser]

    @extend_schema(operation_id="school_report_account_photo", request=AccountUpload, responses=PhotoResult)
    def post(self, request):
        return Response(submit(request, public=False))


class OcrResponse(serializers.Serializer):
    status = serializers.ChoiceField(choices=["pending", "completed", "failed"])


class PhotoOcrRetryView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(operation_id="school_report_photo_retry", request=None, responses=OcrResponse)
    def post(self, request, file_id):
        photo = retry_ocr(request.tenant, file_id)
        photo.refresh_from_db(fields=["ocr_status", "ocr_requested_at"])
        return Response({"status": ocr_state(photo)})
