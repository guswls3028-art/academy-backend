"""Remove only synthetic, terminal parent deliveries attributable to the sealed QA tenant."""

import re
from uuid import UUID

from django.core.management.base import CommandError

from apps.core.services.enrollment_notice_development_scenario import cache_state, check_mock, owner_id
from apps.domains.attendance.models import ClassAttendanceAlertDelivery
from apps.domains.messaging.models import NotificationLog, ScheduledNotification
from apps.domains.messaging.security import build_recipient_fingerprint
from apps.domains.results.models.weekly_guide import WeeklyGuidePublication

ORIGINS = ("weekly_class_guide", "class_attendance_alert")


def deleted_mock_receipts(tenant, ownership_start):
    boxes = list(ScheduledNotification.objects.select_for_update().filter(tenant=tenant, origin_type__in=ORIGINS))
    logs = list(NotificationLog.objects.select_for_update().filter(source_tenant=tenant, origin_type__in=ORIGINS))
    if not boxes and not logs:
        return []
    check_mock()
    owner = owner_id()
    if not ownership_start or tenant.pk == owner or not tenant.code.startswith("qa-ymath-realuse-"):
        raise CommandError("Missing isolated guide cleanup ownership.")
    by_key = {r.business_idempotency_key: r for r in logs}
    if (
        len(logs) != len(by_key)
        or len(boxes) != len(logs)
        or set(by_key) != {b.business_idempotency_key for b in boxes}
    ):
        raise CommandError("Guide worker delivery is unsettled. Retry after terminal readback.")
    for box in boxes:
        log = by_key[box.business_idempotency_key]
        verified_terminal = (
            log.status == "sent" and log.success and re.fullmatch(r"mock-[0-9a-f]{12}", log.provider_message_id or "")
        )
        if box.origin_type == "weekly_class_guide":
            token, eid = box.origin_id.split(":")
            publication = WeeklyGuidePublication.objects.select_related("enrollment__student", "dispatch").get(
                dispatch_id=UUID(token),
                enrollment_id=int(eid),
                enrollment__tenant=tenant,
                enrollment__student__tenant=tenant,
                dispatch__session__lecture__tenant=tenant,
            )
            if box.pk not in publication.dispatch.outbox_ids:
                raise CommandError("Unlinked weekly guide delivery.")
            enrollment = publication.enrollment
        else:
            receipt = ClassAttendanceAlertDelivery.objects.select_related("enrollment__student").get(
                outbox=box,
                enrollment__tenant=tenant,
                enrollment__student__tenant=tenant,
                session__lecture__tenant=tenant,
            )
            enrollment = receipt.enrollment
            if box.origin_id != str(receipt.session_id):
                raise CommandError("Unlinked attendance session.")
            if not verified_terminal:
                verified_terminal = (
                    receipt.automatic
                    and receipt.status == "ABSENT"
                    and box.trigger == "absent_occurred"
                    and enrollment.student.ps_number == "QA-0002"
                    and enrollment.student.parent_phone == "01099000002"
                    and box.recipient_fingerprint == build_recipient_fingerprint("01099000001")
                    and log.status == "failed"
                    and not log.success
                    and log.failure_reason == "recipient_contact_changed"
                    and not log.provider_message_id
                    and log.provider_reference_kind == "none"
                    and log.amount_deducted == 0
                )
        if (
            box.created_at < ownership_start
            or box.status != "sent"
            or log.tenant_id != owner
            or not verified_terminal
            or log.origin_type != box.origin_type
            or log.origin_id != box.origin_id
            or log.notification_type != box.trigger
            or log.message_mode != "alimtalk"
            or log.target_type != "parent"
            or log.target_id != str(enrollment.student_id)
            or not re.fullmatch(r"[0-9a-f]{64}", box.business_idempotency_key)
            or not box.recipient_fingerprint
            or log.recipient_fingerprint != box.recipient_fingerprint
            or str(UUID(log.sqs_message_id)) != log.sqs_message_id
        ):
            raise CommandError("Guide cleanup could not verify the sealed recipient and terminal mock receipt.")
    redis, locks, progress = cache_state({"messages": [r.sqs_message_id for r in logs], "owner_id": owner})
    if redis.exists(*locks):
        raise CommandError("Guide worker has not released its message lock.")
    redis.delete(*progress)
    if redis.exists(*progress):
        raise CommandError("Guide worker progress remains after cleanup.")
    ids = [r.pk for r in logs]
    deleted, _ = NotificationLog.objects.filter(tenant_id=owner, source_tenant=tenant, pk__in=ids).delete()
    if deleted != len(ids):
        raise CommandError("Guide mock receipt count changed during cleanup.")
    return ids
