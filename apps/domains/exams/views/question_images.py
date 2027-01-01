"""A staff edit replaces one image, never the sheet, answer key or marks."""
import hashlib
import logging
import uuid
from pathlib import PurePosixPath
from tempfile import SpooledTemporaryFile

from django.db import transaction
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.parsers import MultiPartParser
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndStaff
from apps.domains.exams.models import Exam, ExamAsset, ExamQuestion, ExamQuestionProposal, QuestionExplanation
from apps.domains.exams.services.image_review import review_status
from apps.domains.exams.services.segmentation_sources import source_keys
from apps.domains.exams.services.template_resolver import assert_template_editable, resolve_structure_exam
from apps.domains.exams.views.exam_image_upload_view import validate_exam_image
from apps.infrastructure.storage.r2 import (
    copy_storage_object_to_file, delete_object_r2_storage,
    generate_presigned_get_url_storage, storage_request, upload_fileobj_to_r2_storage,
)
from apps.support.exams.view_dependencies import pdf_extract_exam_validation_error

logger = logging.getLogger(__name__)


class ImageConflict(APIException):
    status_code = 409
    default_detail = "문항이나 이미지가 변경됐습니다. 다시 불러와 확인해 주세요."


def _keys(item):
    if isinstance(item, ExamQuestionProposal):
        return item.problem_image_key, item.explanation_image_key
    return item.image_key, getattr(getattr(item, "explanation", None), "image_key", "")


def image_version(item):
    values = (item._meta.label, str(item.id), str(item.number), *_keys(item))
    return hashlib.sha256("\n".join(values).encode()).hexdigest()


def _exam(request, exam_id, *, lock=False):
    qs = Exam.objects.filter(tenant=request.tenant)
    exam = get_object_or_404(qs.select_for_update() if lock else qs, pk=exam_id)
    if exam.segmentation_status == Exam.SegmentationStatus.PROCESSING:
        raise ImageConflict("자동 분리를 마치면 문항을 수정할 수 있습니다.")
    if resolve_structure_exam(exam).id != exam.id:
        raise ImageConflict("시험의 문항 구성을 먼저 저장해 주세요.")
    return exam


def _items(exam, *, lock=False):
    if review_status(exam) == Exam.SegmentationStatus.REVIEW_REQUIRED:
        qs = exam.question_proposals.all()
    else:
        qs = ExamQuestion.objects.filter(sheet__exam=exam).select_related("explanation")
    return qs.select_for_update(of=("self",)) if lock else qs


def _sources(exam):
    keys = source_keys(exam)
    problem = keys.get(ExamAsset.AssetType.PROBLEM_SOURCE) or keys.get(ExamAsset.AssetType.PROBLEM_PDF)
    explanation = keys.get(ExamAsset.AssetType.TEACHER_EXPLANATION_SOURCE) or problem
    return {
        name: key for name, key in (("problem", problem), ("explanation", explanation))
        if key and key.startswith(f"tenants/{exam.tenant_id}/exams/pdf-extract/")
        and PurePosixPath(key).suffix.lower() in {".pdf", ".jpg", ".jpeg", ".png", ".webp"}
    }


def _positive(value):
    if not isinstance(value, str) or not value.isdecimal() or len(value) > 16 or int(value) < 1:
        raise ValidationError({"detail": "문항 번호를 확인해 주세요."})
    return int(value)


def _target(exam, params, *, lock=False):
    item = _items(exam, lock=lock).filter(id=_positive(params.get("id"))).first()
    if not item:
        raise ImageConflict()
    if lock and isinstance(item, ExamQuestion):
        # Serialize with the existing explanation-only writer as well.
        explanation = QuestionExplanation.objects.select_for_update().filter(question=item).first()
        if explanation:
            item.explanation = explanation
    if params.get("image_version") != image_version(item):
        raise ImageConflict()
    return item


def _file(key, exam):
    if not key or not key.startswith(f"tenants/{exam.tenant_id}/exams/"):
        raise ValidationError({"detail": "원본을 찾을 수 없습니다."})
    stream = SpooledTemporaryFile(max_size=2 * 1024 * 1024)
    try:
        copy_storage_object_to_file(key=key, destination=stream, max_bytes=50 * 1024 * 1024)
        stream.seek(0)
        response = FileResponse(stream, as_attachment=True, filename="source" + PurePosixPath(key).suffix)
        response["Cache-Control"] = "private, no-store"
        return response
    except Exception:
        stream.close()
        logger.exception("Question image read failed for exam %s", exam.id)
        raise APIException("이미지를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.")


def _save(exam, data, key, kind):
    assert_template_editable(exam)
    if data.get("id"):
        item = _target(exam, data, lock=True)
    else:
        number = _positive(data.get("number"))
        if kind != "problem" or number > 999:
            raise ValidationError({"detail": "1~999번 중 문제 이미지를 먼저 등록해 주세요."})
        if (exam.exam_type != Exam.ExamType.REGULAR or exam.segmentation_status == Exam.SegmentationStatus.READY
                or pdf_extract_exam_validation_error(tenant=exam.tenant, exam_id=exam.id, adding_image=True)):
            raise ImageConflict("이미 문항이나 응시 기록이 있습니다. 기존 문항을 선택해 주세요.")
        if exam.question_proposals.filter(number=number).exists():
            raise ImageConflict("이미 등록된 번호입니다. 해당 문항에서 이미지를 수정하세요.")
        last = exam.question_proposals.order_by("-position").values_list("position", flat=True).first()
        item = ExamQuestionProposal(exam=exam, position=(last or 0) + 1, number=number, engine="manual")
        exam.segmentation_status = Exam.SegmentationStatus.REVIEW_REQUIRED

    meta = dict(item.region_meta or {})
    if kind == "problem":
        meta.pop("shared_passage_v1", None)
    if isinstance(item, ExamQuestionProposal):
        meta["manual_images"] = True
        if kind == "problem":
            item.problem_image_key = key
        else:
            # A replacement is not confirmation of the previously extracted text.
            item.explanation_text = ""
            item.match_confidence = None
            item.explanation_image_key = key
            meta["manual_explanation"] = True
            meta["explanation_missing"] = False
        item.region_meta = meta
        item.save()
        exam.save(update_fields=["segmentation_status", "updated_at"])
    elif kind == "problem":
        item.image_key = key
        item.region_meta = meta
        item.save(update_fields=["image_key", "region_meta", "updated_at"])
    else:
        QuestionExplanation.objects.update_or_create(
            question=item, defaults={"image_key": key, "source": QuestionExplanation.Source.MANUAL,
                                     "match_confidence": None},
        )
    return {"id": item.id, "number": item.number, "status": review_status(exam)}


class QuestionImagesView(APIView):
    permission_classes = [TenantResolvedAndStaff]
    parser_classes = [MultiPartParser]

    @extend_schema(
        parameters=[
            OpenApiParameter("kind", enum=["problem", "explanation"]),
            OpenApiParameter("source", enum=["current", "original", "attachment"]),
            OpenApiParameter("id", int), OpenApiParameter("image_version"),
        ],
        responses={
            (200, "application/json"): inline_serializer("QuestionImageList", fields={
                "status": serializers.CharField(), "sources": serializers.ListField(child=serializers.CharField()),
                "explanation_uses_problem_source": serializers.BooleanField(),
                "can_add": serializers.BooleanField(),
                "items": inline_serializer("QuestionImageRow", many=True, fields={
                    "id": serializers.IntegerField(), "number": serializers.IntegerField(),
                    "page_index": serializers.IntegerField(), "image_version": serializers.CharField(),
                    "explanation_page_index": serializers.IntegerField(allow_null=True),
                    "problem_image_url": serializers.CharField(), "explanation_image_url": serializers.CharField(),
                }),
            }),
            (200, "image/*"): OpenApiTypes.BINARY, (200, "application/pdf"): OpenApiTypes.BINARY,
        },
    )
    @storage_request()
    def get(self, request, exam_id):
        exam = _exam(request, exam_id)
        params = request.query_params
        kind = params.get("kind")
        sources = _sources(exam)
        if kind in ("problem", "explanation"):
            if params.get("source") == "original":
                return _file(sources.get(kind), exam)
            item = _target(exam, params)
            problem, explanation = _keys(item)
            key = explanation if kind == "explanation" else problem
            if kind == "explanation" and params.get("source") == "attachment":
                key = (item.region_meta or {}).get("source_attachment_image_key")
            return _file(key, exam)

        def url(key):
            if key and key.startswith(f"tenants/{exam.tenant_id}/exams/"):
                return generate_presigned_get_url_storage(key=key, expires_in=3600)
            return ""

        return Response({
            "status": review_status(exam), "sources": list(sources),
            "explanation_uses_problem_source": bool(sources.get("problem") and
                                                    sources.get("problem") == sources.get("explanation")),
            "can_add": (exam.exam_type == Exam.ExamType.REGULAR
                        and exam.segmentation_status != Exam.SegmentationStatus.READY
                        and not pdf_extract_exam_validation_error(tenant=exam.tenant, exam_id=exam.id, adding_image=True)),
            "items": [
                {"id": item.id, "number": item.number, "image_version": image_version(item),
                 "problem_image_url": url(_keys(item)[0]), "explanation_image_url": url(_keys(item)[1]),
                 "explanation_page_index": (item.region_meta or {}).get("explanation_page_index"),
                 "page_index": getattr(item, "page_index", (item.region_meta or {}).get("page_index", 0))}
                for item in _items(exam)
            ],
        })

    @extend_schema(
        request=inline_serializer("QuestionImageUpload", fields={
            "file": serializers.FileField(), "kind": serializers.ChoiceField(choices=["problem", "explanation"]),
            "number": serializers.IntegerField(required=False), "id": serializers.IntegerField(required=False),
            "image_version": serializers.CharField(required=False),
        }),
        responses=inline_serializer("QuestionImageSaved", fields={
            "id": serializers.IntegerField(), "number": serializers.IntegerField(), "status": serializers.CharField(),
        }),
    )
    def post(self, request, exam_id):
        exam = _exam(request, exam_id)
        kind = request.data.get("kind")
        if kind not in ("problem", "explanation"):
            raise ValidationError({"detail": "문제 또는 해설을 선택해 주세요."})
        upload = request.FILES.get("file")
        ext = validate_exam_image(upload)
        key = f"tenants/{exam.tenant_id}/exams/images/{exam.id}/{uuid.uuid4().hex}.{ext}"
        try:
            upload_fileobj_to_r2_storage(fileobj=upload, key=key, content_type=f"image/{'jpeg' if ext == 'jpg' else ext}")
            with transaction.atomic():
                result = _save(_exam(request, exam_id, lock=True), request.data, key, kind)
        except Exception:
            try:
                delete_object_r2_storage(key=key)
            except Exception:
                logger.exception("Question image staging cleanup failed for exam %s", exam_id)
            raise
        return Response(result)
