"""Staff-only, owner-scoped endpoints for sequential PDF to PPTX batches."""
import hashlib
import json
import logging
import re
import tempfile
import uuid
import zipfile
from datetime import timedelta

from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiTypes, extend_schema
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndStaff
from apps.infrastructure.storage import r2
from .batches import advance_locked, jobs_for, output, owned_items
from .models import PptBatch, PptBatchItem
from .views import ALLOWED_PDF_TYPES, MAX_PDF_SIZE, MAX_TOTAL_SIZE, PDF_MAGIC, _build_image_settings_payload

logger = logging.getLogger(__name__)
MAX_PDFS = 30
MAX_ARCHIVE = 2 * 1024**3
PPTX_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


def _error(detail, status=400, code="invalid_batch"):
    return Response({"detail": detail, "code": code}, status=status)


def _scope(request):
    return {"tenant_id": request.tenant.pk, "owner_id": request.user.pk}


def _batch(request, pk, *, lock=False):
    qs = PptBatch.objects.filter(**_scope(request))
    return get_object_or_404(qs.select_for_update() if lock else qs, pk=pk)


def _serialize(batch):
    now = timezone.now()
    items = []
    for item in batch.visible_items if hasattr(batch, "visible_items") else owned_items(batch):
        data = {
            "id": str(item.pk), "filename": item.filename,
            "status": item.status, "attempt": item.attempt,
            "can_retry": bool(item.status == "FAILED" and item.source_expires_at and item.source_expires_at > now),
        }
        if item.status == "DONE":
            data.update(job_id=item.job_id, slide_count=item.slide_count, mode=item.mode)
        items.append(data)
    return {"id": str(batch.pk), "created_at": batch.created_at.isoformat(), "items": items}


def _options(settings):
    if not isinstance(settings, dict):
        raise ValueError
    config = {
        "aspect_ratio": settings.get("aspect_ratio", "16:9"),
        "background": settings.get("background", "black"),
        "fit_mode": settings.get("fit_mode", "contain"),
    }
    background = config["background"]
    if (
        config["aspect_ratio"] not in ("16:9", "4:3")
        or config["fit_mode"] not in ("contain", "cover", "stretch")
        or not isinstance(background, str)
        or (background not in ("black", "white", "dark_gray") and not re.fullmatch(r"#[0-9a-fA-F]{6}", background))
        or any(type(settings[k]) is not bool for k in ("invert", "grayscale", "auto_enhance") if k in settings)
    ):
        raise ValueError
    effects = _build_image_settings_payload(settings)
    if not all(0.2 <= effects[k] <= 3 for k in ("brightness", "contrast")):
        raise ValueError
    return {"config": config, "settings": effects}


class BatchBase(APIView):
    permission_classes = [TenantResolvedAndStaff]
    parser_classes = [JSONParser]


class UploadView(BatchBase):
    parser_classes = [MultiPartParser]

    @extend_schema(request={"multipart/form-data": {
        "type": "object", "required": ["pdf"], "properties": {"pdf": {"type": "string", "format": "binary"}},
    }}, responses={201: OpenApiTypes.OBJECT}, tags=["tools"])
    def post(self, request):
        pdf = request.FILES.get("pdf")
        if (not pdf or len(request.FILES.getlist("pdf")) != 1
                or pdf.content_type not in ALLOWED_PDF_TYPES or not pdf.read(16).startswith(PDF_MAGIC)):
            return _error("유효한 PDF 파일을 한 개씩 올려 주세요.", code="invalid_pdf")
        if pdf.size > MAX_PDF_SIZE:
            return _error("PDF 한 개의 크기는 최대 100MB입니다.", code="pdf_too_large")
        pdf.seek(0)
        name = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', "_", pdf.name).strip() or "자료.pdf"
        item = PptBatchItem.objects.create(
            **_scope(request), filename=name[:255], size=pdf.size,
            source_expires_at=timezone.now() + timedelta(hours=24),
        )
        try:
            r2.upload_fileobj_to_r2_storage(fileobj=pdf, key=item.source_key, content_type="application/pdf")
        except Exception:
            logger.exception("PPT_BATCH_UPLOAD_FAILED item=%s", item.pk)
            item.source_expires_at = timezone.now()
            item.save(update_fields=["source_expires_at"])
            return _error("PDF를 저장하지 못했습니다. 다시 올려 주세요.", 503, "upload_failed")
        item.status = "STAGED"
        item.save(update_fields=["status"])
        return Response({"token": str(item.pk)}, status=201)


class BatchesView(BatchBase):
    @extend_schema(operation_id="tools_ppt_batches_list", responses=OpenApiTypes.OBJECT, tags=["tools"])
    def get(self, request):
        scope = _scope(request)
        batches = PptBatch.objects.filter(**scope).order_by("-created_at")
        recent_ids = batches.values("id")[:20]
        visible = batches.filter(Q(check_at__isnull=False) | Q(pk__in=recent_ids)).prefetch_related(
            Prefetch("items", queryset=PptBatchItem.objects.filter(**scope), to_attr="visible_items")
        )
        return Response({"batches": [_serialize(batch) for batch in visible]})

    @extend_schema(request={"application/json": {"type": "object", "required": ["request_id", "items"], "properties": {
        "request_id": {"type": "string", "format": "uuid"},
        "items": {"type": "array", "minItems": 2, "maxItems": MAX_PDFS, "items": {
            "type": "object", "required": ["token"], "properties": {
                "token": {"type": "string", "format": "uuid"}, "settings": {"type": "object"},
            },
        }},
    }}}, responses={200: OpenApiTypes.OBJECT, 201: OpenApiTypes.OBJECT}, tags=["tools"])
    def post(self, request):
        body = request.data
        items = body.get("items") if isinstance(body, dict) else None
        if not isinstance(items, list) or not 2 <= len(items) <= MAX_PDFS:
            return _error("PDF를 2~30개 선택해 주세요.")
        try:
            request_id = uuid.UUID(str(body["request_id"]))
            plan = [(uuid.UUID(str(i["token"])), _options(i.get("settings", {}))) for i in items]
        except (KeyError, TypeError, ValueError, OverflowError):
            return _error("PDF 목록과 제작 설정을 확인해 주세요.")
        ids = [pk for pk, _ in plan]
        if len(set(ids)) != len(ids):
            return _error("중복된 업로드가 있습니다.")
        fingerprint = hashlib.sha256(json.dumps(plan, sort_keys=True, default=str).encode()).hexdigest()
        scope = _scope(request)
        with transaction.atomic():
            batch, created = PptBatch.objects.get_or_create(
                **scope, request_id=request_id, defaults={"fingerprint": fingerprint},
            )
            if not created:
                if batch.fingerprint != fingerprint:
                    return _error("이미 접수된 목록입니다. 제작 내역을 확인해 주세요.", 409)
                return Response(_serialize(batch))
            staged = PptBatchItem.objects.select_for_update().filter(
                **scope, pk__in=ids, batch__isnull=True, status="STAGED", source_expires_at__gt=timezone.now(),
            ).order_by("pk")
            rows = {item.pk: item for item in staged}
            if len(rows) != len(ids):
                raise ValidationError({"detail": "업로드가 만료되었거나 이미 접수되었습니다. 내역을 확인한 뒤 다시 올려 주세요.",
                                       "code": "invalid_upload"})
            if sum(item.size for item in rows.values()) > MAX_TOTAL_SIZE:
                raise ValidationError({"detail": "PDF 합계는 최대 1GB입니다."})
            for index, (pk, options) in enumerate(plan):
                item = rows[pk]
                item.batch, item.position, item.options = batch, index, options
                item.source_expires_at, item.status = None, "WAITING"
            PptBatchItem.objects.bulk_update(rows.values(), ["batch", "position", "options", "source_expires_at", "status"])
            advance_locked(batch)
        return Response(_serialize(batch), status=201)


class BatchDetailView(BatchBase):
    @extend_schema(responses=OpenApiTypes.OBJECT, tags=["tools"])
    def get(self, request, batch_id):
        return Response(_serialize(_batch(request, batch_id)))


class ItemActionView(BatchBase):
    @extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT, tags=["tools"])
    def post(self, request, batch_id, item_id, action):
        with transaction.atomic():
            batch = _batch(request, batch_id, lock=True)
            item = get_object_or_404(owned_items(batch).select_for_update(), pk=item_id)
            if action == "cancel":
                if item.status != "WAITING":
                    return _error("대기 중인 파일만 취소할 수 있습니다.", 409)
                item.status, item.source_expires_at = "CANCELLED", timezone.now()
                item.save(update_fields=["status", "source_expires_at"])
            elif action == "retry":
                if (item.status != "FAILED" or not item.source_expires_at or item.source_expires_at <= timezone.now()
                        or not isinstance(request.data, dict) or request.data.get("attempt") != item.attempt):
                    return _error("다시 시도할 수 없습니다. 내역을 새로 확인해 주세요.", 409)
                item.status, item.source_expires_at, item.job_id = "WAITING", None, ""
                item.save(update_fields=["status", "source_expires_at", "job_id"])
                if not owned_items(batch).filter(status="RUNNING").exists():
                    advance_locked(batch)
            else:
                return _error("지원하지 않는 작업입니다.", 404)
        return Response(_serialize(batch))


def _filename(item):
    stem = re.sub(r"\.pdf$", "", item.filename, flags=re.I).strip(" .") or "자료"
    return stem[:75] + ".pptx"


class DownloadView(BatchBase):
    @extend_schema(responses=OpenApiTypes.OBJECT, tags=["tools"])
    def get(self, request, batch_id, item_id=None):
        batch = _batch(request, batch_id)
        items = owned_items(batch).filter(status="DONE")
        if item_id:
            items = items.filter(pk=item_id)
        items = list(items)
        if not items:
            return _error("내려받을 수 있는 파일이 없습니다.", 404)
        jobs = jobs_for(batch, items)
        results = [output(item, jobs.get(item.job_id)) for item in items]
        if not all(results):
            return _error("제작 결과를 확인할 수 없습니다.", 409)
        if item_id:
            name = _filename(items[0])
            url = r2.generate_presigned_get_url_storage(
                key=results[0]["r2_key"], expires_in=3600, filename=name, content_type=PPTX_TYPE,
            )
            return Response({"download_url": url, "filename": name})
        if sum(result["size_bytes"] for result in results) > MAX_ARCHIVE:
            return _error("결과 합계가 2GB를 넘습니다. 파일을 개별로 내려받아 주세요.", 413)
        stream = tempfile.TemporaryFile()
        try:
            with zipfile.ZipFile(stream, mode="w", compression=zipfile.ZIP_STORED) as archive:
                for item, result in zip(items, results):
                    with archive.open(f"{item.position + 1:02d}_{_filename(item)}", "w", force_zip64=True) as target:
                        size = r2.copy_storage_object_to_file(
                            key=result["r2_key"], destination=target, max_bytes=result["size_bytes"],
                        )
                        if size != result["size_bytes"]:
                            raise IOError("Incomplete PPTX")
            stream.seek(0)
            return FileResponse(stream, as_attachment=True, filename="presentations.zip", content_type="application/zip")
        except Exception:
            stream.close()
            logger.exception("PPT_BATCH_DOWNLOAD_FAILED batch=%s", batch.pk)
            return _error("묶음 파일을 준비하지 못했습니다. 다시 시도하거나 개별로 받아 주세요.", 503)


class ArchiveView(DownloadView):
    @extend_schema(responses={(200, "application/zip"): OpenApiTypes.BINARY}, tags=["tools"])
    def get(self, request, batch_id):
        return super().get(request, batch_id)
