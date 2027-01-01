from __future__ import annotations

import re
from dataclasses import dataclass


ALLOWED_OBSERVER_ROLES = frozenset({"owner", "admin", "staff"})


def _normalize_phone(value: str | None) -> str:
    return "".join(character for character in str(value or "") if character.isdigit())


@dataclass(frozen=True)
class MessagingObserverRecipient:
    user_id: int
    name: str
    phone: str


def get_messaging_observer_recipients(tenant_id: int) -> list[MessagingObserverRecipient]:
    """Resolve configured observers through their current active tenant membership."""
    from apps.domains.messaging.models import MessagingObserver

    assignments = (
        MessagingObserver.objects.select_related("user")
        .filter(
            tenant_id=tenant_id,
            user__is_active=True,
            user__tenant_memberships__tenant_id=tenant_id,
            user__tenant_memberships__is_active=True,
            user__tenant_memberships__role__in=ALLOWED_OBSERVER_ROLES,
        )
        .order_by("user_id")
        .distinct()
    )
    recipients = []
    seen_phones: set[str] = set()
    for assignment in assignments:
        phone = _normalize_phone(assignment.user.phone)
        if len(phone) != 11 or not phone.startswith("010") or phone in seen_phones:
            continue
        seen_phones.add(phone)
        recipients.append(
            MessagingObserverRecipient(
                user_id=assignment.user_id,
                name=(assignment.user.name or "").strip(),
                phone=phone,
            )
        )
    return recipients


def build_messaging_observer_payloads(
    *,
    original_outbox,
    recipients: list[MessagingObserverRecipient],
) -> list[dict]:
    """Clone one durable payload for observers without changing the original target."""
    from apps.domains.messaging.policy import SCHOOL_REPORT_REQUEST_TRIGGER
    from apps.domains.messaging.security import is_sensitive_notification

    if original_outbox.payload.get("origin_type") == "class_attendance_alert":
        return []
    if original_outbox.trigger in (SCHOOL_REPORT_REQUEST_TRIGGER, "weekly_class_guide", "payment_complete") or is_sensitive_notification(
        trigger=original_outbox.trigger,
        payload=original_outbox.payload,
    ):
        return []

    original_payload = dict(original_outbox.payload)
    if (
        original_payload.get("target_type") in ("messaging_observer", "clinic_teacher")
        or original_payload.get("origin_type") == "messaging_observer"
    ):
        return []

    original_phone = _normalize_phone(original_payload.get("to"))
    payloads = []
    for recipient in recipients:
        if recipient.phone == original_phone:
            continue
        observer_payload = dict(original_payload)
        # A manual batch shares one occurrence per recipient role. Its copies
        # all point at the same observer, so retain the original row identity.
        if original_outbox.origin_type == "manual_send":
            observer_payload["occurrence_key"] = f"dispatch:observer:{original_outbox.dispatch_key.hex}"
        observer_payload.update(
            {
                "to": recipient.phone,
                "target_type": "messaging_observer",
                "target_id": f"user:{recipient.user_id}",
                "target_name": recipient.name,
                "origin_type": "messaging_observer",
                "origin_id": f"outbox:{original_outbox.id}",
            }
        )
        payloads.append(observer_payload)
    return payloads


def is_observer_copy(payload: object) -> bool:
    return isinstance(payload, dict) and (
        payload.get("target_type") == "messaging_observer"
        or payload.get("origin_type") == "messaging_observer"
    )


def stale_observer_copies(tenant_id: int, copies: dict[int, dict], *, before_send: bool = False) -> set[int]:
    """Recheck the saved recipient and source without retargeting any copy."""
    from apps.domains.messaging.models import ScheduledNotification

    recipients = {
        (f"user:{recipient.user_id}", recipient.phone)
        for recipient in get_messaging_observer_recipients(tenant_id)
    }
    originals = {}
    for key, payload in copies.items():
        match = re.fullmatch(r"outbox:([1-9][0-9]{0,17})", str(payload.get("origin_id") or ""))
        if (
            match
            and payload.get("origin_type") == "messaging_observer"
            and payload.get("target_type") == "messaging_observer"
            and (str(payload.get("target_id")), _normalize_phone(payload.get("to"))) in recipients
        ):
            originals[key] = int(match[1])
    current = dict(ScheduledNotification.objects.filter(
        tenant_id=tenant_id, pk__in=originals.values(),
    ).exclude(
        status__in=[ScheduledNotification.Status.CANCELLED, ScheduledNotification.Status.FAILED],
    ).exclude(origin_type="messaging_observer").values_list("pk", "status"))
    # The scheduler can claim both rows together. A worker must never overtake
    # a still cancellable original, even if the queue accepted only the copy.
    if before_send and ScheduledNotification.Status.PENDING in current.values():
        raise RuntimeError("observer_source_pending")
    return {key for key in copies if originals.get(key) not in current}


def assert_current_observer_delivery(payload: dict, *, tenant_id: int, business_key: str) -> None:
    """A queued copy must still belong to this business tenant and recipient."""
    if not is_observer_copy(payload):
        return
    from apps.domains.messaging.models import ScheduledNotification

    copy_id = ScheduledNotification.objects.filter(
        tenant_id=tenant_id, origin_type="messaging_observer",
        origin_id=payload.get("origin_id"), business_idempotency_key=business_key,
        status__in=[ScheduledNotification.Status.SENT, ScheduledNotification.Status.DISPATCHING],
    ).values_list("pk", flat=True).first()
    if not copy_id or stale_observer_copies(tenant_id, {copy_id: payload}, before_send=True):
        raise ValueError("observer_delivery_changed")


def observer_copy_block_reason(*, trigger: str = "", payload: object = None) -> str:
    """Re-check sensitive observer copies at every retry/worker boundary."""

    if not is_observer_copy(payload):
        return ""
    from apps.domains.messaging.security import is_sensitive_notification
    from apps.domains.messaging.policy import SCHOOL_REPORT_MEMO, SCHOOL_REPORT_REQUEST_TRIGGER

    if (
        trigger in (SCHOOL_REPORT_REQUEST_TRIGGER, "weekly_class_guide", "payment_complete")
        or payload.get("class_alert_scope") is not None
        or payload.get("event_type") in (SCHOOL_REPORT_REQUEST_TRIGGER, SCHOOL_REPORT_MEMO, "weekly_class_guide", "payment_complete")
        or is_sensitive_notification(trigger=trigger, payload=payload)
    ):
        return "sensitive_observer_copy_blocked"
    return ""
