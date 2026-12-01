"""Clinic message presentation and delivery checks."""
import re
from datetime import datetime

from .default_templates import DEFAULT_TEMPLATES


BOOKING_MEMOS = {
    "pending": ("승인 대기", "예약 신청이 접수되었습니다. 현재 선생님 승인 대기 중입니다."),
    "late_pending": ("마감 후 승인 대기", "마감 후 예약 신청이 접수되었습니다. 현재 선생님 승인 대기 중입니다."),
    "booked": ("예약 확정", "클리닉 예약이 확정되었습니다."),
    "approved": ("예약 확정", "선생님이 신청을 승인하여 클리닉 예약이 확정되었습니다."),
}


def booking_notice_body(saved_body, state):
    label, memo = BOOKING_MEMOS[state]
    if saved_body == DEFAULT_TEMPLATES["clinic_reservation_created"]["body"]:
        return memo
    if "#{예약상태}" in saved_body:
        return saved_body.replace("#{예약상태}", label)
    return f"{label}\n{saved_body}".rstrip()


def clinic_reminder_is_current(*, tenant_id, payload, origin_id="", issued_at=None, guard=None):
    """Check a queued reminder against the original receipt and the current booking."""
    from django.utils import timezone

    from apps.domains.clinic.contracts import is_clinic_booking_reminder_active, is_clinic_participant_reminder_active
    from .models import ScheduledNotification

    origin = str(origin_id or payload.get("origin_id") or payload.get("domain_object_id") or "")
    observer = payload.get("target_type") == "messaging_observer"
    if not observer and not origin.startswith(("clinic_booking:", "clinic_session:", "clinic_participant:")):
        return guard is None
    if observer:
        match = re.fullmatch(r"outbox:([1-9]\d*)", origin)
        if not match:
            return False
        lookup = {"pk": match[1]}
    elif issued_at is None and payload.get("business_idempotency_key"):
        lookup = {"origin_id": origin, "business_idempotency_key": payload["business_idempotency_key"]}
    else:
        lookup = None
    if lookup:
        original = ScheduledNotification.objects.filter(tenant_id=tenant_id, trigger="clinic_reminder", **lookup).values(
            "origin_id", "payload", "created_at", "clinic_reminder_guard",
        ).first()
        if not original:
            return False
        origin, payload = original["origin_id"], original["payload"]
        issued_at, guard = original["created_at"], original["clinic_reminder_guard"]

    delivery_until = None
    if guard is not None:
        if not isinstance(guard, dict) or not guard.get("booking"):
            return False
        if "until" in guard:
            try:
                delivery_until = datetime.fromisoformat(guard["until"])
            except (TypeError, ValueError):
                return False
            if timezone.is_naive(delivery_until) or timezone.now() >= delivery_until:
                return False
    check = {"tenant_id": tenant_id, "booking_evidence": (guard or {}).get("booking"), "issued_at": issued_at}
    if origin.startswith("clinic_booking:"):
        return is_clinic_booking_reminder_active(**check, origin_id=origin, delivery_until=delivery_until)
    if origin.startswith("clinic_participant:") and ":manual_reminder:" in origin:
        match = re.fullmatch(r"clinic_participant:([1-9]\d*):manual_reminder:.+", origin)
        return bool(match and is_clinic_participant_reminder_active(**check, participant_id=int(match[1])))
    if origin.startswith("clinic_session:") and origin.endswith(":reminder"):
        match = re.fullmatch(r"clinic_session:([1-9]\d*):reminder", origin)
        student_id = str(payload.get("target_id") or "")
        if not match or payload.get("target_type") != "student" or not re.fullmatch(r"[1-9]\d*", student_id):
            return False
        return is_clinic_participant_reminder_active(**check, session_id=int(match[1]), student_id=int(student_id))
    return guard is None
