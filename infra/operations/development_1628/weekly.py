"""Read original report, outbox and publication evidence after the actor's retirement."""

from uuid import UUID

from apps.domains.messaging.models import NotificationLog, ScheduledNotification
from apps.domains.messaging.services.queue_service import build_enqueued_business_key
from apps.domains.results.models.weekly_guide import (
    WeeklyGuideDispatch,
    WeeklyGuidePublication,
)
from django.db.models import Q

from .admission import digest, require

TRIGGER = "weekly_class_guide"


def weekly_proof(tenant, detached, start, end, exact_ids):
    notices = list(
        ScheduledNotification.objects.filter(tenant=tenant)
        .filter(Q(trigger=TRIGGER) | Q(origin_type=TRIGGER))
        .order_by("pk")
    )
    require([n.pk for n in notices] == exact_ids, "weekly_outbox_set_changed")
    dispatch = WeeklyGuideDispatch.objects.get(session__lecture__tenant=tenant)
    require(
        sorted(dispatch.outbox_ids) == exact_ids
        and dispatch.actor_id in detached
        and start <= dispatch.created_at <= end,
        "weekly_confirm_or_actor_changed",
    )
    publications = list(
        WeeklyGuidePublication.objects.filter(dispatch=dispatch)
        .select_related("enrollment__student")
        .order_by("enrollment_id")
    )
    require(len(publications) == 2, "weekly_publication_count")
    published = {p.enrollment_id: p for p in publications}
    occurrences = []
    keys = set()
    student_ids = set()
    parents = set()
    for box in notices:
        payload = box.payload
        token, raw_enrollment = box.origin_id.split(":")
        pub = published.pop(int(raw_enrollment), None)
        require(UUID(token) == dispatch.token_id and pub is not None, "weekly_report_origin")
        student = pub.enrollment.student
        require(
            pub.enrollment.tenant_id == student.tenant_id == tenant.pk
            and pub.enrollment.lecture_id == dispatch.session.lecture_id
            and student.pk == int(payload["target_id"])
            and student.parent_id is not None
            and payload.get("actor_id") == dispatch.actor_id
            and payload.get("tenant_id") == tenant.pk
            and payload.get("target_type") == "parent"
            and payload.get("message_mode") == "alimtalk"
            and payload.get("origin_type")
            == payload.get("event_type")
            == box.origin_type
            == box.trigger
            == TRIGGER
            and payload.get("origin_id") == box.origin_id
            and payload.get("occurrence_key") == f"weekly:{box.origin_id}"
            and box.business_idempotency_key
            == build_enqueued_business_key(tenant_id=tenant.pk, payload=payload),
            "weekly_report_recipient_or_key",
        )
        require(
            box.status == "pending"
            and box.attempt_count == 0
            and box.sent_at is None
            and box.last_attempt_at is None
            and box.next_attempt_at is None
            and not box.error_message
            and start <= box.created_at <= end,
            "weekly_delivery_state_changed",
        )
        keys.add(box.business_idempotency_key)
        student_ids.add(student.pk)
        parents.add(student.parent_id)
        occurrences.append(
            (
                box.pk,
                box.dispatch_key,
                box.business_idempotency_key,
                dispatch.pk,
                dispatch.actor_id,
                pub.pk,
                pub.enrollment_id,
                student.pk,
                student.parent_id,
                digest(pub.body),
                digest(payload),
            )
        )
    require(
        not published and len(keys) == len(student_ids) == 2 and len(parents) == 1, "weekly_sibling_scope"
    )
    require(
        not NotificationLog.objects.filter(
            Q(business_idempotency_key__in=keys)
            | (
                (Q(source_tenant=tenant) | Q(tenant=tenant) | Q(retired_source_tenant_id=tenant.pk))
                & (Q(origin_type=TRIGGER) | Q(notification_type=TRIGGER))
            )
        ).exists(),
        "weekly_receipt_present",
    )
    return digest(occurrences)
