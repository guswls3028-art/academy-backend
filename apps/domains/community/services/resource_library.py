"""Community resources share their post's audience. Folders never grant access."""
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from apps.core.services.tenant_access import get_authorized_tenant_role, user_has_active_staff_access
from apps.domains.community.models import (
    PostAttachment, PostEntity, PostMapping, ResourceFolder, ResourceRead, ResourceUse, ScopeNode, platform_support_q,
)
from apps.support.community.post_dependencies import get_request_student, visible_scope_node_ids_for_students

RESOURCE_TYPES = ("notice", "materials")


def resources(tenant):
    return PostEntity.objects.filter(
        Q(created_by__isnull=True) | Q(created_by__tenant=tenant, created_by__deleted_at__isnull=True),
        tenant=tenant, post_type__in=RESOURCE_TYPES,
    ).exclude(platform_support_q())


def reader_identity(request, *, lock=False):
    role = get_authorized_tenant_role(request.user, request.tenant)
    if role not in ("student", "parent") or getattr(request, "student_support_session", None):
        raise PermissionDenied("학생 또는 선택한 자녀로 자료를 확인해 주세요.")
    student = get_request_student(request, for_update=lock)
    if student is None or student.tenant_id != request.tenant.pk:
        raise PermissionDenied("학생 정보를 다시 확인해 주세요.")
    return {"actor_id": request.user.pk, "student_id": student.pk, "actor_role": role}


def reader_node_ids(request):
    if user_has_active_staff_access(request.user, request.tenant):
        return None
    student = get_request_student(request)
    if student is None:
        return set()
    return visible_scope_node_ids_for_students(tenant=request.tenant, student_ids=[student.pk])


def visible_resources(tenant, nodes):
    links = PostMapping.objects.filter(post_id=OuterRef("pk"))
    now = timezone.now()
    return resources(tenant).filter(
        Q(published_at__isnull=True) | Q(published_at__lte=now),
        ~Exists(links) | Exists(links.filter(node_id__in=nodes)),
        status="published", created_at__lte=now,
    )


def restrict_resources(qs, request, student):
    non_resource = ~Q(post_type__in=RESOURCE_TYPES)
    if student is None:
        return qs.filter(non_resource)
    nodes = visible_scope_node_ids_for_students(tenant=request.tenant, student_ids=[student.pk])
    return qs.filter(non_resource | Q(pk__in=visible_resources(request.tenant, nodes).values("pk")))


def get_resource(tenant, post_id, identity=None, *, lock=False):
    if identity is None:
        qs = resources(tenant)
    else:
        nodes = visible_scope_node_ids_for_students(tenant=tenant, student_ids=[identity["student_id"]])
        qs = visible_resources(tenant, nodes)
    if lock:
        qs = qs.select_for_update(of=("self",))
    return get_object_or_404(qs, pk=post_id)


def mark_read(post, identity, now):
    ResourceRead.objects.update_or_create(post=post, **identity, defaults={"read_at": now})
    return {"read_at": now}


def library_page(request, params):
    from .resource_files import preview_type

    tenant = request.tenant
    identity = reader_identity(request)
    nodes = visible_scope_node_ids_for_students(tenant=tenant, student_ids=[identity["student_id"]])
    qs = visible_resources(tenant, nodes)
    if params.get("post_type"):
        qs = qs.filter(post_type=params["post_type"])
    folders = ResourceFolder.objects.filter(
        tenant=tenant, pk__in=qs.values("resource_folder_id"),
    ).order_by("name", "id")
    lectures = ScopeNode.objects.filter(
        tenant=tenant, pk__in=nodes, post_mappings__post_id__in=qs.values("id"),
    ).order_by("lecture__title", "lecture_id").values_list("lecture_id", "lecture__title").distinct()
    if params.get("lecture_id"):
        qs = qs.filter(Exists(PostMapping.objects.filter(
            node_id__in=nodes, node__lecture_id=params["lecture_id"], post_id=OuterRef("pk"),
        )))
    if params.get("folder_id"):
        qs = qs.filter(resource_folder_id=params["folder_id"], resource_folder__tenant=tenant)
    files = PostAttachment.objects.filter(tenant=tenant)
    if q := params.get("q"):
        qs = qs.filter(
            Q(title__icontains=q) | Q(content__icontains=q)
            | Exists(files.filter(post_id=OuterRef("pk"), original_name__icontains=q))
        )
    files = files.annotate(
        unread=~Exists(ResourceUse.objects.filter(attachment_id=OuterRef("pk"), **identity)),
    ).order_by("created_at", "pk")
    qs = qs.annotate(unread=(
        ~Exists(ResourceRead.objects.filter(post_id=OuterRef("pk"), **identity))
        | Exists(files.filter(post_id=OuterRef("pk"), unread=True))
    ))
    unread_count = qs.filter(unread=True).count()
    if params.get("unread"):
        qs = qs.filter(unread=True)
    count = unread_count if params.get("unread") else qs.count()
    size = params["page_size"]
    start = (params["page"] - 1) * size
    links = PostMapping.objects.filter(node_id__in=nodes).select_related(
        "node__lecture", "node__session",
    ).order_by("node__lecture_id", "node__session_id")
    page = qs.select_related("resource_folder").prefetch_related(
        Prefetch("mappings", queryset=links), Prefetch("attachments", queryset=files),
    ).order_by("-is_pinned", "-created_at", "-pk")[start:start + size]
    return {
        "count": count, "unread_count": unread_count,
        "folders": list(folders.values("id", "name")),
        "lectures": [{"id": pk, "title": title} for pk, title in lectures],
        "results": [{
            "post_id": post.pk, "post_type": post.post_type, "title": post.title,
            "created_at": post.created_at, "unread": post.unread,
            "folder_id": post.resource_folder_id if (
                post.resource_folder_id and post.resource_folder.tenant_id == tenant.pk
            ) else None,
            "scopes": [{
                "lecture_id": link.node.lecture_id, "lecture_title": link.node.lecture.title,
                "session_id": link.node.session_id,
                "session_title": link.node.session.title if link.node.session_id else None,
            } for link in post.mappings.all()],
            "attachments": [{
                "id": item.pk, "original_name": item.original_name, "size_bytes": item.size_bytes,
                "content_type": item.content_type, "can_preview": bool(preview_type(item)), "unread": item.unread,
            } for item in post.attachments.all()],
        } for post in page],
    }
