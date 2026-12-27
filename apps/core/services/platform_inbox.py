from __future__ import annotations

from django.conf import settings
from django.db import transaction
from django.db.models import BigIntegerField, Exists, OuterRef, Q, Subquery, TextField, Value
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce

from apps.core.models import LandingConsultRequest, OpsAuditLog


PROMO_LEAD_SOURCES = frozenset({"promo-contact", "promo-demo"})
INCIDENT_STATUS_ACTION = "inbox.incident_status"
SUPPORT_REMINDER_ACK = "inbox.support_reminder_ack"


def _support_threads():
    from apps.domains.community.models import PostEntity, PostReply, platform_support_q

    latest = PostReply.objects.filter(
        post_id=OuterRef("pk"), tenant_id=OuterRef("tenant_id"),
    ).order_by("-created_at", "-pk")
    return PostEntity.objects.filter(platform_support_q(), post_type="board").annotate(
        _latest_reply_role=Coalesce(Subquery(latest.values("author_role")[:1]), Value("")),
        _latest_reply_id=Coalesce(Subquery(latest.values("pk")[:1]), 0, output_field=BigIntegerField()),
    )


def support_reminder_candidates():
    """Exclude acknowledgements only from reminders, before counting or limiting rows."""
    # Compare as text on both PostgreSQL (jsonb) and SQLite without casting arbitrary JSON to bigint.
    acknowledged = OpsAuditLog.objects.filter(
        action=SUPPORT_REMINDER_ACK, result=OpsAuditLog.Result.SUCCESS,
        target_tenant_id=OuterRef("tenant_id"),
    ).alias(
        _post=Cast(KT("payload__post_id"), TextField()),
        _reply=Cast(KT("payload__latest_reply_id"), TextField()),
    ).filter(
        _post=Cast(OuterRef("pk"), TextField()),
        _reply=Cast(OuterRef("_latest_reply_id"), TextField()),
    )
    return _support_threads().exclude(_latest_reply_role="platform_staff").filter(~Exists(acknowledged))


@transaction.atomic
def acknowledge_support_reminder(*, tenant_id: int, post_id: int, latest_reply_id: int) -> OpsAuditLog:
    """Operator shell only. Acknowledge exactly the reviewed thread, with 0 for no replies."""
    if (
        any(type(value) is not int for value in (tenant_id, post_id, latest_reply_id))
        or tenant_id <= 0 or post_id <= 0 or latest_reply_id < 0
    ):
        raise ValueError("Explicit tenant, support post and latest reply IDs required")
    post = _support_threads().only("pk").select_for_update().get(tenant_id=tenant_id, pk=post_id)
    if post._latest_reply_id != latest_reply_id or post._latest_reply_role == "platform_staff":
        raise ValueError("Support thread changed or already answered")
    audit, _ = OpsAuditLog.objects.get_or_create(
        action=SUPPORT_REMINDER_ACK, target_tenant_id=tenant_id, result=OpsAuditLog.Result.SUCCESS,
        payload={"post_id": post_id, "latest_reply_id": latest_reply_id},
        defaults={"summary": f"Operator shell acknowledged support#{post_id} reminder"},
    )
    return audit


def platform_inbox_summary() -> dict[str, int]:
    from apps.domains.community.models import (
        PostEntity,
        PostReply,
        platform_support_kind_q,
        platform_support_q,
    )

    support_posts = (
        PostEntity.objects.filter(post_type="board")
        .filter(platform_support_q())
        .annotate(
            _latest_reply_role=Subquery(
                PostReply.objects.filter(post_id=OuterRef("pk"))
                .order_by("-created_at", "-pk").values("author_role")[:1]
            ),
        )
    )
    owner_tenant_id = getattr(settings, "OWNER_TENANT_ID", None)
    leads = LandingConsultRequest.objects.none()
    if owner_tenant_id is not None:
        leads = LandingConsultRequest.objects.filter(
            tenant_id=owner_tenant_id,
            source__in=PROMO_LEAD_SOURCES,
        )

    incidents = OpsAuditLog.objects.filter(action="user_incident.manual")
    support_total = support_posts.count()
    support_open = support_posts.filter(
        Q(_latest_reply_role__isnull=True) | ~Q(_latest_reply_role="platform_staff")
    ).count()
    lead_total = leads.count()
    lead_open = leads.filter(resolved_at__isnull=True).count()
    incident_total = incidents.count()
    incident_resolved = incidents.filter(inbox_state__status="resolved").count()
    incident_open = incident_total - incident_resolved
    bugs = (
        support_posts.filter(platform_support_kind_q("bug")).count()
        + incident_total
    )
    feedbacks = support_posts.filter(platform_support_kind_q("feedback")).count()
    total = support_total + lead_total + incident_total
    open_count = support_open + lead_open + incident_open
    return {
        "total": total,
        "open": open_count,
        "resolved": total - open_count,
        "bugs": bugs,
        "feedbacks": feedbacks,
        "contacts": lead_total,
    }
