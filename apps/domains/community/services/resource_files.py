"""Bounded, per-request resource delivery. Never persist a marked copy in shared storage."""
from datetime import timedelta
from pathlib import PurePath
from tempfile import SpooledTemporaryFile

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from apps.core.services.tenant_access import user_has_active_staff_access
from apps.domains.community.models import PostAttachment, ResourceUse
from apps.infrastructure.storage import r2

from .attachment_urls import resource_file_in_scope
from .resource_library import get_resource, mark_read, reader_identity

MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_MARKED_SOURCE_BYTES = 20 * 1024 * 1024
OPACITIES = {"light": 0.12, "normal": 0.25, "strong": 0.42}
PREVIEW_TYPES = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


class ResourceConflict(APIException):
    status_code = 409
    default_detail = "자료나 설정이 변경되었습니다. 새로고침한 뒤 다시 시도해 주세요."


class InvalidDocument(APIException):
    status_code = 422
    default_detail = "파일 형식 또는 보호 설정을 확인해 주세요. 암호가 없는 20MB, 200쪽 이하 PDF를 사용해 주세요."


class ResourceUnavailable(APIException):
    status_code = 503
    default_detail = "자료를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요."


def preview_type(item):
    return PREVIEW_TYPES.get(PurePath(item.original_name).suffix.lower())


def can_watermark(item):
    return preview_type(item) == "application/pdf" and 0 < item.size_bytes <= MAX_MARKED_SOURCE_BYTES


def _marked_pdf(source, level, code):
    from apps.infrastructure.storage.resource_watermark import watermark_pdf

    try:
        return watermark_pdf(source, code, opacity=OPACITIES[level], max_bytes=MAX_FILE_BYTES)
    except Exception as exc:
        raise InvalidDocument() from exc


def _prepare(item, stream, action, code):
    if not resource_file_in_scope(item) or not 0 < item.size_bytes <= MAX_FILE_BYTES:
        raise ResourceUnavailable()
    media = preview_type(item)
    if action == "preview" and not media:
        raise ValidationError("PDF, JPG, PNG만 미리 볼 수 있습니다. 내려받기를 이용해 주세요.")
    if code and not can_watermark(item):
        raise InvalidDocument()
    try:
        r2.copy_storage_object_to_file(key=item.r2_key, destination=stream, max_bytes=item.size_bytes)
        if stream.tell() != item.size_bytes:
            raise ResourceUnavailable()
    except Exception as exc:
        raise ResourceUnavailable() from exc
    stream.seek(0)
    if action == "preview" or code:
        header = stream.read(8)
        signatures = {"application/pdf": b"%PDF-", "image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n"}
        if not header.startswith(signatures[media]):
            raise InvalidDocument()
        stream.seek(0)
    if code:
        result = _marked_pdf(stream.read(), item.watermark_level, code)
        stream.seek(0)
        stream.truncate(0)
        stream.write(result)
        stream.seek(0)
    return media if action == "preview" else "application/octet-stream"


def _active_file(request, post_id, att_id, *, lock=False):
    if getattr(request, "student_support_session", None):
        raise PermissionDenied()
    staff = user_has_active_staff_access(request.user, request.tenant)
    identity = None if staff else reader_identity(request, lock=lock)
    post = get_resource(request.tenant, post_id, identity, lock=lock)
    files = PostAttachment.objects.filter(tenant=request.tenant, post=post)
    item = get_object_or_404(files.select_for_update() if lock else files, pk=att_id)
    return post, item, identity


def _record_open(post, item, identity, action, code):
    # Caller holds the parent and file locks. Keep independent retry windows for each action.
    now = timezone.now()
    mark_read(post, identity, now)
    usage, _ = ResourceUse.objects.get_or_create(attachment=item, **identity, defaults={"last_at": now})
    last = getattr(usage, f"last_{action}_at")
    if last is None or now - last >= timedelta(seconds=30):
        setattr(usage, f"last_{action}_at", now)
        setattr(usage, f"{action}_count", getattr(usage, f"{action}_count") + 1)
        usage.last_at = now
        if action == "download":
            recent = [stamp for stamp in usage.recent_downloads if stamp >= now.timestamp() - 600]
            usage.recent_downloads = (recent + [now.timestamp()])[-5:]
            usage.unusual = usage.unusual or len(usage.recent_downloads) == 5
    if code:
        usage.watermark_code = code
    usage.save()


def prepare_open(request, post_id, att_id, action):
    _, item, identity = _active_file(request, post_id, att_id)
    code = None
    if identity and item.watermark_level:
        code = salted_hmac(
            "community.resource.mark",
            f"{request.tenant.pk}:{post_id}:{att_id}:{identity['student_id']}:{identity['actor_id']}:{identity['actor_role']}",
            algorithm="sha256",
        ).hexdigest()[:16].upper()
    stream = SpooledTemporaryFile(max_size=2 * 1024 * 1024, mode="w+b")
    try:
        media = _prepare(item, stream, action, code)
        # No database lock during storage/PDF work. Revocations must win even during rendering.
        with transaction.atomic():
            post, current, actor = _active_file(request, post_id, att_id, lock=True)
            if actor != identity or any(
                getattr(current, attr) != getattr(item, attr)
                for attr in ("r2_key", "original_name", "watermark_level", "size_bytes")
            ):
                raise ResourceConflict()
            if identity:
                _record_open(post, current, identity, action, code)
        return stream, media, item.original_name
    except BaseException:
        stream.close()
        raise
