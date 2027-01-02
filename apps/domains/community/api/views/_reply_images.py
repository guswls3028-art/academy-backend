"""Serialize QnA replies, with or without images, on the question row."""

import hashlib
import logging
from dataclasses import dataclass

from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import Count, Max, Q
from PIL import Image
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from apps.core.services.tenant_access import user_has_active_staff_access
from apps.domains.community.models import PostEntity, PostReply, PostReplyAttachment
from apps.infrastructure.storage.r2 import upload_fileobj_to_r2_storage
from apps.support.community.storage_cleanup_dependencies import (
    lock_storage_object_keys,
    schedule_detached_storage_cleanup,
)

from apps.domains.community.services.attachment_urls import reply_image_namespace

from ._common import is_attachment_allowed, sanitize_filename

logger = logging.getLogger(__name__)
IMAGE_TYPES = {
    "JPEG": ("image/jpeg", "jpg"),
    "PNG": ("image/png", "png"),
    "GIF": ("image/gif", "gif"),
    "WEBP": ("image/webp", "webp"),
}
MAX_IMAGES = 10
MAX_IMAGE_SIZE = 5 * 1024 * 1024


class ReplyImageSaveError(APIException):
    status_code = 503
    default_detail = "답변 사진을 저장하지 못했습니다. 다시 시도해 주세요."


class ReplyConflict(APIException):
    status_code = 409

    def __init__(self, code, detail):
        super().__init__({"code": code, "detail": detail})


@dataclass(frozen=True)
class ReplyImageUpload:
    file: UploadedFile
    name: str
    content_type: str
    key: str


def plan_reply_images(*, files, prefix):
    if not 1 <= len(files) <= MAX_IMAGES:
        raise ValidationError({"detail": "답변 사진은 1장부터 최대 10장까지 첨부할 수 있습니다."})

    planned = []
    for index, file in enumerate(files):
        if not 0 < file.size <= MAX_IMAGE_SIZE:
            raise ValidationError({"detail": f"'{file.name}': 5MB 이하의 사진을 첨부해 주세요."})
        allowed, reason = is_attachment_allowed(file.name, file.content_type)
        if not allowed:
            raise ValidationError({"detail": f"'{file.name}': {reason}"})

        try:
            with Image.open(file, formats=list(IMAGE_TYPES)) as image:
                content_type, suffix = IMAGE_TYPES[image.format]
                image.verify()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise ValidationError({"detail": f"'{file.name}': JPG, PNG, GIF 또는 WebP 사진을 첨부해 주세요."}) from exc
        finally:
            file.seek(0)

        name = sanitize_filename(file.name)
        digest = hashlib.sha256()
        for chunk in file.chunks():
            digest.update(chunk)
        file.seek(0)
        name_hash = hashlib.sha256(name.encode()).hexdigest()[:8]
        key = f"{prefix}{index}_{digest.hexdigest()[:16]}_{name_hash}_photo.{suffix}"
        planned.append(ReplyImageUpload(file, name, content_type, key))
    return planned


def reply_image_prefix(post, user_id, request_key):
    batch = hashlib.sha256(f"{user_id}:{request_key}".encode()).hexdigest()[:32]
    return f"{reply_image_namespace(post.tenant_id, post.id)}{batch}/"


def _check_reply(*, post, actor, request_key, expected_version, content, parent_reply, keys):
    if not PostEntity.objects.select_for_update().filter(
        pk=post.pk, tenant_id=post.tenant_id, post_type="qna",
        created_by_id=post.created_by_id, author_role=post.author_role,
    ).exists():
        raise NotFound()
    if not user_has_active_staff_access(actor, post.tenant):
        raise PermissionDenied()

    # Same visible set as GET /replies/. No separate internal notes.
    rows = PostReply.objects.filter(tenant_id=post.tenant_id, post=post)
    if parent_reply and not rows.filter(pk=parent_reply.pk, parent_reply__isnull=True).exists():
        raise ValidationError({"detail": "답글 대상을 다시 확인해 주세요."})

    scoped_key = None
    if request_key:
        scoped_key = hashlib.sha256(
            f"{post.tenant_id}:{post.pk}:{actor.pk}:{request_key}".encode(),
        ).hexdigest()
        # Older photo uploads stored the request identity only in their storage namespace.
        legacy = Q(qna_request_key__isnull=True, attachments__r2_key__startswith=reply_image_prefix(
            post, actor.pk, request_key,
        ))
        previous = list(PostReply.all_objects.filter(
            Q(qna_request_key=scoped_key) | legacy, tenant_id=post.tenant_id, post=post,
        ).order_by().distinct()[:2])
        if any(item.trash_id for item in previous):
            raise ReplyConflict("qna_reply_trashed", "휴지통에 있는 답변입니다. 복구하거나 새 답변을 작성해 주세요.")
        if previous:
            reply = previous[0]
            stored_keys = list(reply.attachments.values_list("r2_key", flat=True))
            if (
                len(previous) != 1 or reply.content != content
                or reply.parent_reply_id != getattr(parent_reply, "pk", None)
                or len(stored_keys) != len(keys) or set(stored_keys) != keys
            ):
                raise ReplyConflict(
                    "qna_request_conflict", "같은 등록 요청의 내용이 달라졌습니다. 이미 등록된 답변을 확인해 주세요.",
                )
            return reply, scoped_key

    # A successful retry remains successful even after another teacher follows up.
    if expected_version is not None:
        current = rows.aggregate(count=Count("pk"), latest=Max("pk"))
        if expected_version != f"{current['count']}:{current['latest'] or 0}":
            raise ReplyConflict(
                "qna_replies_changed", "작성 중 답변 목록이 변경되었습니다. 최신 답변을 확인해 주세요.",
            )
    return None, scoped_key


def create_qna_reply(*, post, actor, request_key, expected_version, content, parent_reply, uploads, save_reply):
    keys = {upload.key for upload in uploads}
    attempted = []
    try:
        with transaction.atomic():
            existing, scoped_key = _check_reply(
                post=post, actor=actor, request_key=request_key, expected_version=expected_version,
                content=content, parent_reply=parent_reply, keys=keys,
            )
            if existing:
                return existing, False

            if keys:
                lock_storage_object_keys(tenant_id=post.tenant_id, object_keys=keys)
            reply = save_reply(qna_request_key=scoped_key)
            for upload in uploads:
                attempted.append(upload.key)
                upload_fileobj_to_r2_storage(
                    fileobj=upload.file, key=upload.key, content_type=upload.content_type,
                )
                PostReplyAttachment.objects.create(
                    reply=reply, r2_key=upload.key, original_name=upload.name,
                    size_bytes=upload.file.size, content_type=upload.content_type,
                )
        return reply, True
    except Exception as exc:
        if not uploads or (not attempted and isinstance(exc, APIException)):
            raise
        logger.exception("Q&A reply image save failed: post_id=%s", post.id)
        if attempted:
            # Recheck ownership after rollback, including an upload whose response was lost.
            with transaction.atomic():
                schedule_detached_storage_cleanup(tenant_id=post.tenant_id, object_keys=attempted)
        raise ReplyImageSaveError() from exc
