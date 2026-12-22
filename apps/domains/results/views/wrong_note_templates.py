"""Staff-only, tenant-owned immutable print forms. File bytes never enter job payloads."""

import hashlib
import io
import json
import logging

from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndStaff
from apps.core.services.learning_features import learning_features_enabled
from apps.domains.results.models import WrongNoteTemplate
from apps.domains.results.services.wrong_note_document_options import normalize_options
from apps.domains.results.throttles import WrongNotePDFCreateThrottle

logger = logging.getLogger(__name__)
MAX_SIZE = 4 * 1024 * 1024


class FormInfo(serializers.ModelSerializer):
    class Meta:
        model = WrongNoteTemplate
        fields = ("id", "name", "kind", "settings", "created_at")


class FormInput(serializers.Serializer):
    name = serializers.CharField(max_length=64)
    file = serializers.FileField(required=False)
    settings = serializers.JSONField(required=False)


class StaffForms(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def check_permissions(self, request):
        super().check_permissions(request)
        if not learning_features_enabled(request.tenant):
            raise PermissionDenied("이 학원에서는 오답노트 양식을 저장할 수 없습니다.")

    def forms(self):
        return WrongNoteTemplate.objects.filter(tenant=self.request.tenant, archived_at__isnull=True)


class FormCreateThrottle(WrongNotePDFCreateThrottle):
    scope = "wrong_note_form_create"


class WrongNoteForms(StaffForms):
    parser_classes = [MultiPartParser, JSONParser]

    def get_throttles(self):
        return [FormCreateThrottle()] if self.request.method == "POST" else []

    @extend_schema(responses=FormInfo(many=True))
    def get(self, request):
        return Response(FormInfo(self.forms().order_by("-pk"), many=True).data)

    @extend_schema(request=FormInput, responses={201: FormInfo})
    def post(self, request):
        form = FormInput(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        source = data.get("file")
        settings = data.get("settings", {})
        kind, raw = "design", None
        if source:
            if source.size > MAX_SIZE:
                raise ValidationError({"detail": "4MB 이하의 빈 양식 파일을 선택하세요."})
            kind = source.name.lower().rsplit(".", 1)[-1]
            raw = source.read(MAX_SIZE + 1)
        try:
            if isinstance(settings, str):
                settings = json.loads(settings)
            if not isinstance(settings, dict):
                raise ValueError("양식 설정을 확인해 주세요.")
            if source:
                from apps.domains.results.services.wrong_note_forms import validate_source
                settings = validate_source(kind, raw, settings)
            else:
                settings = normalize_options(settings)
                if not settings or "template_id" in settings:
                    raise ValueError("저장할 기본 양식을 선택하세요.")
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        record = WrongNoteTemplate(tenant=request.tenant, name=data["name"], kind=kind, settings=settings,
                                   file_sha256=hashlib.sha256(raw).hexdigest() if raw else "")
        uploaded = False
        try:
            with transaction.atomic():
                record.save(force_insert=True)
                if raw:
                    from apps.infrastructure.storage.r2 import upload_fileobj_to_r2_storage
                    uploaded = True
                    upload_fileobj_to_r2_storage(fileobj=io.BytesIO(raw), key=record.file_key,
                                                content_type="application/octet-stream", timeout_seconds=15)
        except Exception as exc:
            if uploaded:
                from apps.infrastructure.storage.r2 import delete_object_r2_storage
                try:
                    delete_object_r2_storage(key=record.file_key, timeout_seconds=10)
                except Exception:
                    logger.exception("Could not clean up incomplete wrong note template pk=%s", record.pk)
            if isinstance(exc, IntegrityError):
                raise ValidationError({"detail": "같은 이름의 양식이 있습니다. 이름을 바꿔 주세요."}) from exc
            logger.exception("Saving a wrong note template failed tenant=%s", request.tenant.pk)
            return Response({"detail": "양식 파일을 저장하지 못했습니다. 잠시 후 다시 시도하세요."}, status=503)
        return Response(FormInfo(record).data, status=201)


class WrongNoteFormDetail(StaffForms):
    @extend_schema(responses={204: None})
    def delete(self, request, pk):
        # Retain the immutable original for already queued jobs and their retries.
        record = get_object_or_404(self.forms(), pk=pk)
        record.archived_at = timezone.now()
        record.save(update_fields=["archived_at"])
        return Response(status=204)


class WrongNoteFormSample(StaffForms):
    @extend_schema(
        parameters=[OpenApiParameter("variant", str, enum=["blank"], description="영역을 지정하는 빈 한글 양식")],
        responses={(200, "application/vnd.hancom.hwpx"): bytes},
    )
    def get(self, request):
        from apps.domains.results.services.wrong_note_native_form import blank_hwpx, sample_hwpx

        source = blank_hwpx if request.query_params.get("variant") == "blank" else sample_hwpx
        response = HttpResponse(source(), content_type="application/vnd.hancom.hwpx")
        response["Content-Disposition"] = 'attachment; filename="academy-form.hwpx"'
        response["Cache-Control"] = "private, no-store"
        return response


class PreviewQuery(serializers.Serializer):
    job_id = serializers.IntegerField(required=False, min_value=1, max_value=2**53-1)
    batch_id = serializers.IntegerField(required=False, min_value=1, max_value=2**53-1)


class WrongNotePreview(StaffForms):
    """Preview the very same completed file without requiring a public/CORS-enabled bucket."""

    @extend_schema(parameters=[PreviewQuery], responses={(200, "application/octet-stream"): bytes})
    def get(self, request):
        from apps.domains.results.models import WrongNotePDF
        from apps.domains.results.services.wrong_note_pdf_service import wrong_note_pdf_storage_key
        from apps.infrastructure.storage.r2 import get_object_bytes_r2_storage

        query = PreviewQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data
        if len(params) != 1:
            raise ValidationError({"detail": "한 명의 문서를 선택하세요."})
        if "job_id" in params:
            job = get_object_or_404(
                WrongNotePDF, pk=params["job_id"], batch__isnull=True,
                enrollment__tenant=request.tenant, enrollment__student__tenant=request.tenant,
            )
        else:
            from apps.domains.results.models import WrongNoteBatch
            from apps.domains.results.services.wrong_note_batch_service import current_documents

            batch = get_object_or_404(
                WrongNoteBatch, pk=params["batch_id"], student_count=1, lecture__tenant=request.tenant,
            )
            docs = current_documents(batch, request.tenant.pk)
            job = docs[0] if len(docs) == 1 else None
        if (not job or job.status != WrongNotePDF.Status.DONE or job.output_format not in ("pdf", "hwpx")
                or job.file_path != wrong_note_pdf_storage_key(job=job, tenant=request.tenant)):
            raise NotFound("문서를 찾지 못했습니다.")
        try:
            raw = get_object_bytes_r2_storage(key=job.file_path, max_bytes=24 * 1024 * 1024, timeout_seconds=15)
        except Exception:
            logger.exception("Could not fetch private preview job=%s", job.pk)
            raw = None
        if not raw:
            return Response({"detail": "미리보기를 열 수 없습니다. 원본을 내려받거나 범위를 줄여 주세요."}, status=503)
        response = HttpResponse(raw, content_type="application/octet-stream")
        response["Content-Disposition"] = f'attachment; filename="preview.{job.output_format}"'
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response
