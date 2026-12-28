from __future__ import annotations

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
    if original_outbox.trigger in (SCHOOL_REPORT_REQUEST_TRIGGER, "weekly_class_guide") or is_sensitive_notification(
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


def observer_copy_block_reason(*, trigger: str = "", payload: object = None) -> str:
    """Re-check sensitive observer copies at every retry/worker boundary."""

    if not isinstance(payload, dict):
        return ""
    if not (
        payload.get("target_type") == "messaging_observer"
        or payload.get("origin_type") == "messaging_observer"
    ):
        return ""
    from apps.domains.messaging.security import is_sensitive_notification
    from apps.domains.messaging.policy import SCHOOL_REPORT_MEMO, SCHOOL_REPORT_REQUEST_TRIGGER

    if (
        trigger in (SCHOOL_REPORT_REQUEST_TRIGGER, "weekly_class_guide")
        or payload.get("class_alert_scope") is not None
        or payload.get("event_type") in (SCHOOL_REPORT_REQUEST_TRIGGER, SCHOOL_REPORT_MEMO, "weekly_class_guide")
        or is_sensitive_notification(trigger=trigger, payload=payload)
    ):
        return "sensitive_observer_copy_blocked"
    return ""
