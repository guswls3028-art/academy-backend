"""Tenant-scoped staff settings and delivery audit. Reader identities never enter the library DTO."""
import json
import unicodedata

from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import ValidationError

from apps.core.models import Tenant
from apps.domains.community.models import PostAttachment, ResourceFolder, ResourceUse

from .resource_files import ResourceConflict, can_watermark, preview_type
from .resource_library import RESOURCE_TYPES, get_resource


def _version(tenant, *fields):
    return salted_hmac(
        "community.resource.version", json.dumps([tenant.pk, *fields], default=str), algorithm="sha256",
    ).hexdigest()


def directory(tenant):
    rows = list(ResourceFolder.objects.filter(tenant=tenant).annotate(
        post_count=Count("posts", filter=Q(posts__tenant=tenant, posts__post_type__in=RESOURCE_TYPES)),
    ).order_by("name", "pk").values("id", "name", "post_count", "updated_at"))
    version = _version(tenant, rows)
    return {"version": version, "items": [{key: row[key] for key in ("id", "name", "post_count")} for row in rows]}


@transaction.atomic
def change_folder(tenant, *, folder_id=None, expected_version=None, name=None):
    get_object_or_404(Tenant.objects.select_for_update(no_key=True), pk=tenant.pk, is_active=True)
    folders = ResourceFolder.objects.filter(tenant=tenant)
    if folder_id is not None:
        folder = get_object_or_404(folders.select_for_update(), pk=folder_id)
        if expected_version != directory(tenant)["version"]:
            raise ResourceConflict()
    else:
        folder = ResourceFolder(tenant=tenant)
    if name is None:
        if folder.posts.exclude(tenant=tenant).exists():
            raise ResourceConflict()
        folder.delete()  # SET_NULL only. Attachments, mappings and read state stay with the post.
    else:
        name = unicodedata.normalize("NFC", " ".join(name.split()))
        if not name or any(unicodedata.category(ch) in ("Cc", "Cf") for ch in name):
            raise ValidationError({"name": "폴더 이름을 확인해 주세요."})
        if folders.exclude(pk=folder.pk).filter(identity_key=name.casefold()).exists():
            raise ValidationError({"name": "이미 사용 중인 폴더 이름입니다."})
        folder.name, folder.identity_key = name, name.casefold()
        folder.save()
    return directory(tenant)


def _settings(post, attachments):
    folder = post.resource_folder
    if folder and folder.tenant_id != post.tenant_id:
        raise ResourceConflict()
    files = [{
        "id": item.pk, "original_name": item.original_name, "watermark": item.watermark_level or "off",
        "can_preview": bool(preview_type(item)), "can_watermark": can_watermark(item),
    } for item in attachments]
    return {
        "version": _version(
            post.tenant, post.pk, post.post_type, post.resource_folder_id, folder and folder.updated_at, files,
            post.status, post.title, post.content, post.published_at,
            list(post.mappings.order_by("node_id").values_list("node_id", flat=True)),
        ),
        "draft": post.status == "draft", "folder_id": post.resource_folder_id, "attachments": files,
    }


def get_settings(tenant, post_id):
    post = get_resource(tenant, post_id)
    return _settings(post, post.attachments.filter(tenant=tenant).order_by("pk"))


@transaction.atomic
def update_settings(tenant, post_id, data):
    get_object_or_404(Tenant.objects.select_for_update(no_key=True), pk=tenant.pk, is_active=True)
    post = get_resource(tenant, post_id, lock=True)
    files = {
        item.pk: item
        for item in post.attachments.select_for_update().filter(tenant=tenant).order_by("pk")
    }
    if data["expected_version"] != _settings(post, files.values())["version"]:
        raise ResourceConflict()
    if data.get("publish"):
        if post.status != "draft" or post.mappings.exclude(node__tenant=tenant).exists():
            raise ResourceConflict()
        post.status = "published"
        post.save(update_fields=["status"])
    if "folder_id" in data:
        post.resource_folder = get_object_or_404(
            ResourceFolder, tenant=tenant, pk=data["folder_id"],
        ) if data["folder_id"] else None
        post.save(update_fields=["resource_folder"])
    changes = data.get("attachments", [])
    if len({row["id"] for row in changes}) != len(changes):
        raise ValidationError({"attachments": "같은 파일이 중복되었습니다."})
    for row in changes:
        item = files.get(row["id"])
        if not item:
            raise ResourceConflict()
        if row["watermark"] != "off" and not can_watermark(item):
            raise ValidationError({"attachments": "20MB 이하 PDF에만 워터마크를 설정할 수 있습니다."})
        item.watermark_level = None if row["watermark"] == "off" else row["watermark"]
        item.save(update_fields=["watermark_level"])
    return _settings(post, files.values())


def activity(tenant, post_id, att_id):
    post = get_resource(tenant, post_id)
    item = get_object_or_404(PostAttachment, tenant=tenant, post=post, pk=att_id)
    rows = ResourceUse.objects.filter(
        attachment=item, student__tenant=tenant, student__deleted_at__isnull=True,
    ).select_related("student").order_by("-last_at", "-pk")
    return {"items": [{
        "student_id": row.student_id, "student_name": row.student.name, "actor_role": row.actor_role,
        "preview_count": row.preview_count, "download_count": row.download_count,
        "last_preview_at": row.last_preview_at, "last_download_at": row.last_download_at,
        "last_at": row.last_at, "watermark_code": row.watermark_code, "unusual": row.unusual,
    } for row in rows]}
