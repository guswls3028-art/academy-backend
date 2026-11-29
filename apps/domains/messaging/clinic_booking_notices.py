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


def clinic_reminder_is_current(*, tenant_id, payload, origin_id="", issued_at=None):
    """Apply the same booking guard before claiming an outbox and before provider delivery."""
    from apps.domains.clinic.contracts import is_clinic_booking_reminder_active, is_clinic_participant_reminder_active
    from django.utils import timezone

    from .models import ScheduledNotification

    domain_id = str(payload.get("domain_object_id") or "")
    origin = str(origin_id or payload.get("origin_id") or domain_id)
    if payload.get("target_type") == "messaging_observer" and origin.startswith("outbox:"):
        original_id = re.fullmatch(r"outbox:([1-9]\d*)", origin)
        if not original_id:
            return False
        original = ScheduledNotification.objects.filter(pk=original_id[1], tenant_id=tenant_id, trigger="clinic_reminder").values(
            "origin_id", "payload", "created_at",
        ).first()
        if not original:
            return False
        origin, payload, issued_at = original["origin_id"], original["payload"], original["created_at"]
        domain_id = str(payload.get("domain_object_id") or "")
    range_booking = (domain_id or origin).startswith("clinic_booking:")
    single = re.fullmatch(r"clinic_participant:([1-9]\d*):manual_reminder:.+", origin)
    session = re.fullmatch(r"clinic_session:([1-9]\d*):reminder", origin)
    if not (range_booking or single or session):
        return not (domain_id.startswith("clinic_reminder_booking:") or ":manual_reminder:" in origin or
                    (origin.startswith("clinic_session:") and origin.endswith(":reminder")))
    evidence = domain_id if domain_id.startswith("clinic_reminder_booking:") else None
    needs_receipt = not evidence or payload.get("source_use_case") == "clinic.booking_reminder"
    if needs_receipt and issued_at is None and payload.get("business_idempotency_key"):
        # Read the original receipt when the queue does not carry the schedule snapshot.
        original = ScheduledNotification.objects.filter(
            tenant_id=tenant_id, trigger="clinic_reminder", origin_id=origin,
            business_idempotency_key=payload["business_idempotency_key"],
        ).values("payload", "created_at").first()
        if not original:
            return False
        payload, issued_at = original["payload"], original["created_at"]
    delivery_until = None
    if "clinic_reminder_until" in payload:
        try:
            delivery_until = datetime.fromisoformat(payload["clinic_reminder_until"])
        except (TypeError, ValueError):
            return False
        if timezone.is_naive(delivery_until) or timezone.now() >= delivery_until:
            return False
    if range_booking:
        return is_clinic_booking_reminder_active(
            tenant_id=tenant_id, origin_id=domain_id or origin, issued_at=issued_at,
            booking_evidence=payload.get("clinic_reminder_booking"), delivery_until=delivery_until,
        )
    check = {"tenant_id": tenant_id, "booking_evidence": evidence, "issued_at": issued_at}
    if single:
        return is_clinic_participant_reminder_active(**check, participant_id=int(single[1]))
    student_id = str(payload.get("target_id") or "")
    return bool(payload.get("target_type") == "student" and re.fullmatch(r"[1-9]\d*", student_id)
                and is_clinic_participant_reminder_active(**check, session_id=int(session[1]), student_id=int(student_id)))
