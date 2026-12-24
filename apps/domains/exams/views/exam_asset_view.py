from __future__ import annotations

import logging
import uuid

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from rest_framework.exceptions import ValidationError

from apps.domains.exams.models import Exam, ExamAsset
from apps.domains.exams.serializers.exam_asset import ExamAssetSerializer
from apps.domains.exams.services.segmentation_sources import (
    SOURCE_CONFLICT, SOURCE_TYPES, SourceChanged, lock_unchanged_sources, source_keys,
)
from apps.domains.exams.services.source_upload_policy import (
    source_suffix,
    storage_content_type,
    validate_source_upload,
)
from apps.domains.exams.services.template_resolver import resolve_structure_exam, assert_template_editable
from apps.domains.exams.services.structure_copy_service import ensure_regular_exam_owns_structure
from apps.core.r2_paths import ai_exam_asset_key
from apps.infrastructure.storage.r2 import delete_object_r2_ai, upload_fileobj_to_r2
from apps.core.permissions import TenantResolvedAndStaff
from apps.support.exams.view_dependencies import segmentation_upload_busy


logger = logging.getLogger(__name__)


def _discard_staged_upload(key):
    try:
        if not ExamAsset.objects.filter(file_key=key).exists():
            delete_object_r2_ai(key=key)
    except Exception:
        logger.exception("EXAM_ASSET_STAGING_CLEANUP_FAILED")


class ExamAssetView(APIView):
    """
    ExamAsset API (봉인)

    - GET: 로그인만, regular → structure owner resolve
    - POST: Teacher/Admin + editable structure owner
    - regular는 자기 복사본에 업로드하고 template 원본은 오염시키지 않는다.
    """

    def get_permissions(self):
        if self.request.method == "GET":
            return [IsAuthenticated()]
        return [IsAuthenticated(), TenantResolvedAndStaff()]

    def get(self, request, exam_id: int):
        tenant = request.tenant
        exam = get_object_or_404(
            Exam.objects.filter(
                Q(sessions__lecture__tenant=tenant)
                | Q(derived_exams__sessions__lecture__tenant=tenant)
                | Q(tenant=tenant)
            ).distinct(),
            id=int(exam_id),
        )
        template = resolve_structure_exam(exam)

        qs = ExamAsset.objects.filter(exam=template).order_by("asset_type")
        return Response(ExamAssetSerializer(qs, many=True).data)

    def post(self, request, exam_id: int):
        tenant = request.tenant
        exam = get_object_or_404(Exam, pk=exam_id, tenant=tenant)
        ensure_regular_exam_owns_structure(exam)
        exam = resolve_structure_exam(exam)

        assert_template_editable(exam)

        asset_type = request.data.get("asset_type")
        upload_file = request.FILES.get("file")
        if not asset_type or not upload_file:
            return Response({"detail": "asset_type and file are required"}, status=400)

        valid = {t for t, _ in ExamAsset.AssetType.choices}
        if asset_type not in valid:
            raise ValidationError({"asset_type": f"must be one of {sorted(valid)}"})

        filename, suffix, validation_error = validate_source_upload(upload_file)
        if validation_error:
            return Response({"detail": validation_error}, status=status.HTTP_400_BAD_REQUEST)

        tenant_id = getattr(request, "tenant", None) and request.tenant.id
        if not tenant_id:
            return Response({"detail": "tenant required for upload"}, status=status.HTTP_400_BAD_REQUEST)
        relevant = asset_type in SOURCE_TYPES
        if relevant and segmentation_upload_busy(exam):
            return Response({"detail": "문항 분리 중에는 원본을 교체할 수 없습니다."}, status=status.HTTP_409_CONFLICT)
        original = source_keys(exam) if relevant else {}
        ext = source_suffix(filename).lstrip(".") or "bin"
        key = ai_exam_asset_key(
            tenant_id=tenant_id,
            exam_id=exam.id,
            asset_type=asset_type,
            unique_id=uuid.uuid4().hex,
            ext=ext,
        )

        effective_content_type = storage_content_type(upload_file, suffix)
        upload_fileobj_to_r2(
            fileobj=upload_file,
            key=key,
            content_type=effective_content_type,
        )

        try:
            with transaction.atomic():
                if relevant:
                    exam = lock_unchanged_sources(exam, original)
                    assert_template_editable(exam)
                obj, _ = ExamAsset.objects.update_or_create(
                    exam=exam,
                    asset_type=asset_type,
                    defaults={
                        "file_key": key,
                        "file_type": effective_content_type,
                        "file_size": upload_file.size,
                    },
                )
        except SourceChanged:
            _discard_staged_upload(key)
            return Response({"detail": SOURCE_CONFLICT}, status=status.HTTP_409_CONFLICT)
        except Exception:
            _discard_staged_upload(key)
            raise

        return Response(ExamAssetSerializer(obj).data, status=status.HTTP_201_CREATED)
