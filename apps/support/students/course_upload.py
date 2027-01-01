"""Admission for reviewed course imports. Both steps are worker jobs, each owns one upload."""
import hashlib
import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response

from apps.api.common.upload_validation import (
    DEFAULT_MAX_EXCEL_SIZE, EXCEL_CONTENT_TYPES, EXCEL_EXTENSIONS, validate_uploaded_file,
)
from apps.domains.ai.models import AIJobModel
from apps.domains.lectures.models import Lecture
from apps.domains.students.services.import_passwords import build_student_import_password_policy
from apps.infrastructure.storage.r2 import delete_object_r2_excel, upload_fileobj_to_r2_excel
from apps.support.enrollment.registration_notices import can_select_notice_modes
from apps.support.students.view_dependencies import dispatch_job, protect_excel_initial_password

logger = logging.getLogger(__name__)


def review_job(tenant, actor_id, lecture, job_id, *, lock=False):
    jobs = AIJobModel.objects.filter(tenant_id=str(tenant.pk), job_type="excel_parsing", source_domain="students",
                                      status="DONE", job_id=job_id)
    job = (jobs.select_for_update() if lock else jobs).first()
    meta = (job.payload.get("course_import") or {}) if job else {}
    if (meta.get("stage"), meta.get("actor"), meta.get("lecture")) != ("preview", actor_id, lecture):
        raise NotFound("이 강의의 검토 결과를 찾을 수 없습니다. 파일을 다시 선택해 주세요.")
    return job


def _passwords(tenant, data, preview):
    if not preview["new_count"]:
        return {}
    try:
        policy = build_student_import_password_policy(
            tenant=tenant, password_mode=data.get("password_mode"), initial_password=data.get("initial_password"),
        )
    except ValueError as exc:
        raise ValidationError({"detail": str(exc)}) from exc
    parent_mode = data.get("parent_initial_password_mode")
    parent_password = data.get("parent_initial_password", "")
    if parent_mode == "fixed" and len(parent_password) < 4:
        raise ValidationError({"detail": "학부모 초기 비밀번호를 4자 이상 입력해 주세요."})
    if ((policy.mode == "phone_last4" and not preview["student_phone_available"])
            or (parent_mode == "phone_last4" and preview["parent_required"] and not preview["parent_phone_available"])):
        raise ValidationError({"detail": "연락처가 없는 신규 학생이 있어 다른 초기 비밀번호 방식을 선택해 주세요."})
    return {
        "create_mode": policy.mode,
        "parent_initial_password_mode": parent_mode,
        **protect_excel_initial_password(policy.fixed_password),
        **protect_excel_initial_password(parent_password, role="parent"),
    }


def _accepted(job_id):
    return Response({"job_id": str(job_id), "status": "PENDING"}, status=202)


def _existing(job, meta):
    previous = job.payload.get("confirmed_job_id")
    if previous and job.payload.get("confirmed_choices") != [meta["student_notice"], meta["parent_notice"]]:
        raise ValidationError({"detail": "이미 다른 안내 설정으로 접수됐습니다. 작업박스에서 기존 결과를 확인해 주세요."})
    return previous


def submit_course_import(request, data, *, confirm):
    tenant, actor, lecture = request.tenant, request.user.pk, data["lecture"]
    if not can_select_notice_modes(request):
        raise PermissionDenied("수강 등록과 계정 안내를 선택할 권한이 없습니다.")
    if not Lecture.objects.filter(tenant=tenant, pk=lecture, is_active=True, is_system=False).exists():
        raise NotFound("등록 가능한 강의를 찾을 수 없습니다.")
    upload = data["file"]
    validate_uploaded_file(upload, allowed_extensions=EXCEL_EXTENSIONS, allowed_content_types=EXCEL_CONTENT_TYPES,
                           max_size=DEFAULT_MAX_EXCEL_SIZE, label="엑셀 파일")
    digest = hashlib.sha256()
    for chunk in upload.chunks():
        digest.update(chunk)
    upload.seek(0)
    meta = {"stage": "confirm" if confirm else "preview", "lecture": lecture, "actor": actor,
            "file_digest": digest.hexdigest()}
    # A worker predating this contract must reject the password mode before it can create a student.
    payload = {"tenant_id": tenant.pk, "password_mode": "reviewed_course_v1", "course_import": meta,
               "bucket": getattr(settings, "R2_EXCEL_BUCKET", getattr(settings, "EXCEL_BUCKET_NAME", "academy-excel"))}
    if data.get("worksheet_name"):
        payload["worksheet_name"] = data["worksheet_name"]
    if confirm:
        preview_id = str(data["preview_job_id"])
        meta.update(preview_job_id=preview_id, student_notice=data["student_notice"], parent_notice=data["parent_notice"])
        job = review_job(tenant, actor, lecture, preview_id)
        if (job.payload["course_import"]["file_digest"] != meta["file_digest"]
                or job.payload.get("worksheet_name") != payload.get("worksheet_name")):
            raise ValidationError({"detail": "검토한 파일과 다릅니다. 바뀐 파일을 다시 확인해 주세요."})
        if previous := _existing(job, meta):
            return _accepted(previous)
        if job.created_at < timezone.now() - timedelta(minutes=30):
            raise ValidationError({"detail": "검토 후 30분이 지났습니다. 최신 명단을 다시 확인해 주세요."})
        preview = job.result.payload["course_preview"]
        if not preview["new_count"] + preview["existing_count"]:
            raise ValidationError({"detail": "추가로 등록할 수강생이 없습니다."})
        payload.update(_passwords(tenant, data, preview))

    key = f"excel/{tenant.pk}/{uuid.uuid4().hex}.xlsx"
    payload["file_key"] = key
    owned = True
    try:
        upload_fileobj_to_r2_excel(fileobj=upload, key=key, content_type=upload.content_type)
        with transaction.atomic():
            if confirm:
                job = review_job(tenant, actor, lecture, preview_id, lock=True)
                if previous := _existing(job, meta):
                    return _accepted(previous)
            queued = dispatch_job(job_type="excel_parsing", payload=payload, tenant_id=str(tenant.pk),
                                  source_domain="students", source_id=None, tier="basic", idempotency_key=f"excel:{key}")
            if not queued.get("ok") or not queued.get("job_id"):
                raise ValidationError({"detail": "엑셀 작업을 접수하지 못했습니다. 다시 시도해 주세요."})
            if confirm:
                job.payload = {**job.payload, "confirmed_job_id": str(queued["job_id"]),
                               "confirmed_choices": [meta["student_notice"], meta["parent_notice"]]}
                job.save(update_fields=["payload", "updated_at"])
        owned = False
        return _accepted(queued["job_id"])
    finally:
        if owned:
            try:
                delete_object_r2_excel(key=key)
            except Exception:
                logger.exception("Could not remove unclaimed course upload tenant=%s", tenant.pk)
