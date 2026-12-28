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
from apps.shared.contracts.teacher_draft import contains_contact, safe_assistant_instruction, validated_criteria

logger = logging.getLogger(__name__)
JOB = "teacher_draft"
TASKS = ("feedback", "grading", "reply", "clinic", "assistant")
FAILED = {"FAILED", "REJECTED_BAD_INPUT", "FALLBACK_TO_GPU", "REVIEW_REQUIRED"}


def plain(value, limit, *, optional=False):
    if (not isinstance(value, str) or len(value) > limit or (not optional and not value.strip())
            or "\x00" in value):
        raise ValidationError({"detail": f"입력 내용을 확인해 주세요. 최대 {limit}자입니다."})
    if contains_contact(value):
        raise ValidationError({"detail": "연락처 등 개인정보를 지운 뒤 다시 요청해 주세요."})
    return value.strip()


def context_for(task, data):
    if task == "assistant":
        instruction = plain(data.get("instruction"), 1000)
        if not safe_assistant_instruction(instruction):
            raise ValidationError({"detail": "파일·링크는 해당 작업에서 선택하고 개인정보와 비밀번호는 제외해 주세요."})
        return {"instruction": instruction, "today": datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()}
    if task in ("feedback", "reply"):
        key, limit = ("assessment", 8000) if task == "feedback" else ("question", 4000)
        context = {key: plain(data.get(key), limit), "note": plain(data.get("note", ""), 1500, optional=True)}
        reference = plain(data.get("reference", ""), 1800, optional=True)
        if reference:
            if str(data.get("reference_confirmed")).lower() != "true":
                raise ValidationError({"detail": "전송할 해설 근거를 먼저 검토해 주세요."})
            context["reviewed_explanation"] = reference
        return context
    if task == "clinic":
        return {"instruction": plain(data.get("instruction"), 500),
                "today": datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()}
    maximum = serializers.DecimalField(max_digits=7, decimal_places=2, min_value=0).run_validation(data.get("max_score"))
    if not maximum:
        raise ValidationError({"detail": "문항 배점을 먼저 설정해 주세요."})
    context = {"rubric": plain(data.get("rubric"), 1800), "max_score": float(maximum),
               "question": plain(data.get("question", ""), 2000, optional=True),
               "answer_key": plain(data.get("answer_key", ""), 1000, optional=True)}
    if "criteria" in data:
        try:
            rows = validated_criteria(json.loads(plain(data["criteria"], 8000)), context["max_score"])
        except (ValueError, TypeError, RecursionError, OverflowError):
            raise ValidationError({"detail": "서로 다른 기준 2~8개와 문항 배점에 맞는 부분점수를 입력해 주세요."}) from None
        for row in rows:
            row["criterion"] = plain(row["criterion"], 180)
        context["criteria"] = rows
    return context


def photo_input(upload):
    if not upload or not 0 < upload.size <= 8 * 1024 * 1024:
        raise ValidationError({"detail": "한 문항의 사진을 8MB 이하로 올려 주세요."})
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
        raise ValidationError({"detail": "해당 문항만 선명하게 자른 JPG, PNG, WEBP 사진으로 다시 시도해 주세요."}) from None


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
        body = {"context": context}
        if request.FILES and task in ("feedback", "reply"):
            if str(data.get("problem_photo_confirmed")).lower() != "true":
                raise ValidationError({"detail": "보낼 문제 사진과 전송 범위를 확인해 주세요."})
            context["problem_photo_confirmed"] = True
            if task == "feedback":
                context["problem_number"] = serializers.IntegerField(min_value=1, max_value=9999).run_validation(
                    data.get("problem_number"))
                if not re.search(rf"(?<!\d){context['problem_number']}\s*번", context["assessment"]):
                    raise ValidationError({"detail": "성적 요약에 있는 문항 번호를 적어 주세요."})
        if task in ("clinic", "assistant") and request.FILES:
            raise ValidationError({"detail": "이 요청에는 파일을 첨부할 수 없습니다."})
        if task == "grading" or request.FILES:
            if set(request.FILES) != {"image"} or len(request.FILES.getlist("image")) != 1:
                raise ValidationError({"detail": "검토할 사진을 한 장씩 요청해 주세요."})
            body["photo"] = photo_input(request.FILES.get("image"))
        tenant, owner = str(request.tenant.pk), str(request.user.pk)
        lock = f"teacher-draft:{tenant}:{owner}:{task}"
        if not cache.add(lock, "1", timeout=2 if task == "assistant" else 5):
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
                if stored["task"] == "assistant":
                    fields = {"task", "text", "review_status", "intent", "destination", "date", "title", "content"}
                result = {k: v for k, v in stored.items() if k in fields}
                if stored["task"] == "grading" and isinstance(stored.get("breakdown"), list):
                    result["breakdown"] = [
                        {k: v for k, v in row.items() if k in ("criterion", "maximum", "earned", "deduction", "reason")}
                        for row in stored["breakdown"] if isinstance(row, dict)
                    ]
            else:
                state = "FAILED"
        return Response({"job_id": job.job_id, "status": "FAILED" if state in FAILED else state, "result": result})
