"""A teacher can request proposals only. Publishing stays with each domain."""
from __future__ import annotations

import base64
import io
import json
import logging
import re
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.http import Http404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from PIL import Image, ImageOps, UnidentifiedImageError
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from academy.adapters.db.django import repositories_ai
from apps.core.permissions import TenantResolvedAndStaff
from apps.core.services.learning_features import learning_features_enabled
from apps.infrastructure.storage.r2 import delete_object_r2_storage, upload_fileobj_to_r2_storage
from apps.support.tools.ai_dependencies import dispatch_tools_ai_job

logger = logging.getLogger(__name__)
JOB = "teacher_draft"
TASKS = ("feedback", "grading", "reply", "clinic")
FAILED = {"FAILED", "REJECTED_BAD_INPUT", "FALLBACK_TO_GPU", "REVIEW_REQUIRED"}


def plain(value, limit, *, optional=False):
    if (not isinstance(value, str) or len(value) > limit or (not optional and not value.strip())
            or "\x00" in value):
        raise ValidationError({"detail": f"입력 내용을 확인해 주세요. 최대 {limit}자입니다."})
    if re.search(r"\b01[016789][ -]?\d{3,4}[ -]?\d{4}\b|[\w.+-]+@[\w.-]+\.\w+|\b\d{6}-[1-8]\d{6}\b", value):
        raise ValidationError({"detail": "연락처 등 개인정보를 지운 뒤 다시 요청해 주세요."})
    return value.strip()


def context_for(task, data):
    if task == "feedback":
        return {"assessment": plain(data.get("assessment"), 8000),
                "note": plain(data.get("note", ""), 1500, optional=True)}
    if task == "reply":
        return {"question": plain(data.get("question"), 4000),
                "note": plain(data.get("note", ""), 1500, optional=True)}
    if task == "clinic":
        return {"instruction": plain(data.get("instruction"), 500),
                "today": datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()}
    maximum = serializers.DecimalField(max_digits=7, decimal_places=2, min_value=0).run_validation(data.get("max_score"))
    if not maximum:
        raise ValidationError({"detail": "문항 배점을 먼저 설정해 주세요."})
    return {"rubric": plain(data.get("rubric"), 1800), "max_score": float(maximum),
            "question": plain(data.get("question", ""), 2000, optional=True),
            "answer_key": plain(data.get("answer_key", ""), 1000, optional=True)}


def photo_input(upload):
    if not upload or not 0 < upload.size <= 8 * 1024 * 1024:
        raise ValidationError({"detail": "한 문항의 답안 사진을 8MB 이하로 올려 주세요."})
    try:
        with Image.open(upload) as source:
            if (source.format not in ("PNG", "JPEG", "WEBP") or min(source.size) < 48
                    or source.width * source.height > 24_000_000 or getattr(source, "is_animated", False)):
                raise ValueError
            source.thumbnail((2048, 2048))
            image = ImageOps.exif_transpose(source).convert("RGBA")
            canvas = Image.new("RGB", image.size, "white")
            canvas.paste(image, mask=image.getchannel("A"))
            output = io.BytesIO()
            canvas.save(output, format="JPEG", quality=92)
            if output.tell() > 3_500_000:
                raise ValueError
            return base64.b64encode(output.getvalue()).decode("ascii")
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        raise ValidationError({"detail": "답안 한 칸만 선명하게 자른 JPG, PNG, WEBP 사진으로 다시 시도해 주세요."}) from None


class TeacherDraftBase(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def check_permissions(self, request):
        super().check_permissions(request)
        if not learning_features_enabled(request.tenant):
            raise Http404

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response


class TeacherDraftCreate(TeacherDraftBase):
    @extend_schema(request={"multipart/form-data": OpenApiTypes.OBJECT}, responses={202: OpenApiTypes.OBJECT}, tags=["tools"])
    def post(self, request):
        data = request.data
        task = data.get("task")
        if task not in TASKS or str(data.get("privacy_confirmed")).lower() != "true":
            raise ValidationError({"detail": "요청 종류와 개인정보 제외 여부를 확인해 주세요."})
        context = context_for(task, data)
        if task != "grading" and request.FILES:
            raise ValidationError({"detail": "답안 사진은 서술형 채점에서만 받습니다."})
        body = {"context": context}
        if task == "grading":
            body["photo"] = photo_input(request.FILES.get("image"))
        tenant, owner = str(request.tenant.pk), str(request.user.pk)
        lock = f"teacher-draft:{tenant}:{owner}:{task}"
        if not cache.add(lock, "1", timeout=5):
            return Response({"detail": "같은 작업을 시작했습니다. 잠시 후 다시 시도해 주세요."}, status=429)
        key = f"tenants/{tenant}/tools/teacher-draft/tmp/{uuid.uuid4().hex}.json"
        try:
            upload_fileobj_to_r2_storage(fileobj=io.BytesIO(json.dumps(body, ensure_ascii=False).encode()),
                                         key=key, content_type="application/json")
            job = dispatch_tools_ai_job(job_type=JOB, tenant_id=tenant, source_domain="teacher_draft",
                                        tier="basic", payload={"request_user_id": owner, "tenant_id": tenant,
                                                               "task": task, "draft_input_key": key})
            if not job.get("ok"):
                raise RuntimeError
        except Exception:
            cache.delete(lock)
            try:
                delete_object_r2_storage(key=key)
            except Exception:
                logger.warning("Teacher draft input cleanup failed tenant_id=%s", tenant)
            return Response({"detail": "초안을 요청하지 못했습니다. 입력을 확인하고 다시 시도해 주세요."}, status=503)
        return Response({"job_id": job["job_id"], "status": "PENDING"}, status=202)


class TeacherDraftStatus(TeacherDraftBase):
    @extend_schema(responses=OpenApiTypes.OBJECT, tags=["tools"])
    def get(self, request, job_id):
        job = repositories_ai.get_job_model_for_status(str(job_id), str(request.tenant.pk), job_type=JOB)
        if not job or (job.payload or {}).get("request_user_id") != str(request.user.pk):
            raise Http404
        state = job.status
        result = None
        if state == "DONE":
            stored = repositories_ai.DjangoAIJobRepository().get_result_payload_for_job(job)
            if (isinstance(stored, dict) and stored.get("review_status") == "teacher_review_required"
                    and stored.get("task") == job.payload.get("task") and stored.get("text")):
                fields = {"task", "text", "review_status", "transcript", "score", "confidence",
                          "date", "start_time", "duration_minutes", "location", "capacity"}
                result = {k: v for k, v in stored.items() if k in fields}
            else:
                state = "FAILED"
        return Response({"job_id": job.job_id, "status": "FAILED" if state in FAILED else state, "result": result})
