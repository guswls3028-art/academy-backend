from __future__ import annotations

from django.db.models import Count, Prefetch

from apps.domains.community.api.serializers import PostReplySerializer
from apps.domains.community.models import (
    PostAttachment, PostEntity, PostReply, platform_support_q, support_kind_for_post, support_subject,
)
from apps.domains.community.models.post import LANDING_DESIGN_TITLE_PREFIX


def support_ticket_queryset():
    replies = (
        PostReply.objects.select_related("created_by")
        .prefetch_related("attachments")
        .annotate(like_count_anno=Count("likes"))
        .order_by("created_at", "pk")
    )
    return (
        PostEntity.objects.filter(platform_support_q(), post_type="board")
        .select_related("tenant", "created_by")
        .prefetch_related(
            Prefetch("replies", queryset=replies),
            Prefetch("attachments", queryset=PostAttachment.objects.order_by("created_at", "pk")),
        )
        .order_by("-created_at", "-pk")
    )


def landing_design_requests(qs):
    """Apply within the caller's authorized support scope, before pagination."""
    return qs.filter(support_kind="feedback", title__startswith=LANDING_DESIGN_TITLE_PREFIX)


def _serialized_reply(reply) -> dict:
    data = dict(PostReplySerializer(reply).data)
    is_platform_reply = getattr(reply, "author_role", "") == "platform_staff"
    data["is_platform_reply"] = is_platform_reply
    data["can_delete"] = False
    return data


def support_ticket_status(post) -> str:
    latest = max(
        post.replies.all(),
        key=lambda reply: (reply.created_at, reply.pk),
        default=None,
    )
    return "resolved" if latest is not None and latest.author_role == "platform_staff" else "open"


def serialize_support_ticket(post) -> dict:
    kind = support_kind_for_post(post)
    if kind not in {"bug", "feedback"}:
        raise ValueError("Not a support ticket.")

    replies = sorted(post.replies.all(), key=lambda reply: (reply.created_at, reply.pk))
    replies_data = [_serialized_reply(reply) for reply in replies]
    platform_replies = sum(
        1 for reply in replies if getattr(reply, "author_role", "") == "platform_staff"
    )
    attachments_data = [
        {
            "id": attachment.id,
            "original_name": attachment.original_name,
            "size_bytes": attachment.size_bytes,
            "content_type": attachment.content_type,
            "created_at": attachment.created_at.isoformat(),
        }
        for attachment in post.attachments.all()
    ]

    return {
        "source": "support",
        "id": post.id,
        "tenant_id": post.tenant_id,
        "tenant_code": post.tenant.code if post.tenant else None,
        "tenant_name": post.tenant.name if post.tenant else None,
        "title": post.title,
        "subject": support_subject(post.title),
        "content": post.content,
        "category_label": post.category_label,
        "author_display_name": post.author_display_name,
        "author_role": post.author_role,
        "created_at": post.created_at.isoformat(),
        "status": support_ticket_status(post),
        "replies_count": len(replies),
        "platform_replies_count": platform_replies,
        "replies": replies_data,
        "attachments": attachments_data,
        "inquiry_type": kind,
        "source_label": "버그 제보" if kind == "bug" else "개선 의견",
        "content_format": "sanitized_html",
        "contact_phone": None,
        "read_at": None,
        "admin_memo": "",
        "context": {},
    }
