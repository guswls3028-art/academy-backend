"""Issue a single-purpose bearer only at the provider boundary, never in the preview or queue."""

import hashlib
import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.domains.messaging.models import ScheduledNotification
from apps.domains.messaging.security import build_recipient_fingerprint_candidates
from apps.domains.results.models import ReportPhotoGrant

PLACEHOLDER = "/report-photo#PERSONAL-LINK"


def digest_token(raw):
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def preview_url(host):
    return f"https://{host}{PLACEHOLDER}"


def target(outbox):
    from apps.core.models import TenantMembership
    from apps.core.services.tenant_access import STAFF_ROLES
    from apps.domains.results.models import StudentReportedScore
    from apps.support.results.report_photos import active_photos
    from apps.support.results.student_reported_scores import owned_score_evidence
    from apps.domains.students.models import Student

    data = outbox.payload
    if not str(data.get("domain_object_id", "")).startswith("report_photo:"):
        return None
    if not (
        outbox.tenant.is_active and outbox.trigger == outbox.origin_type == "school_report_request"
        and data.get("event_type") == "school_report_memo" and data.get("target_type") == "student"
        and data.get("message_mode") == "alimtalk"
        and outbox.status != ScheduledNotification.Status.CANCELLED
        and outbox.send_at > timezone.now() - timedelta(hours=2)
    ):
        return None
    try:
        year, semester, exam = outbox.origin_id.split(":")
        student_id = int(data["target_id"])
        actor_id = int(data["actor_id"])
        term = {"academic_year": int(year), "semester": int(semester), "exam_round": exam}
    except (ValueError, KeyError, TypeError):
        return None
    if (not 2000 <= term["academic_year"] <= 2100 or term["semester"] not in (1, 2)
            or exam not in ("first", "second")):
        return None
    tenant = outbox.tenant
    if not TenantMembership.objects.filter(
        tenant=tenant, user_id=actor_id, role__in=STAFF_ROLES, is_active=True, user__is_active=True,
    ).exists():
        return None
    accounts = TenantMembership.objects.filter(tenant=tenant, role="student", is_active=True, user__is_active=True)
    student = Student.objects.filter(
        tenant=tenant, pk=student_id, user_id__in=accounts.values("user_id"), deleted_at__isnull=True,
        uses_identifier=False,
    ).first()
    if (not student or data["domain_object_id"] != f"report_photo:{student.user_id}" or not student.phone
            or outbox.recipient_fingerprint not in build_recipient_fingerprint_candidates(student.phone)):
        return None
    if active_photos(tenant).filter(student=student, **term).exists() or StudentReportedScore.objects.filter(
        owned_score_evidence(tenant), tenant=tenant, student=student, source="school_exam",
        exam_month__isnull=True, status__in=("pending", "verified"), **term,
    ).exists():
        return None
    return student, term


def prepare_delivery(data, tenant_id, business_key, replacements, *, claim_id, start_send):
    """Bind the credential to a verified, current, student-only outbox. Fail closed."""

    from apps.domains.messaging.selectors import notification_logs_for_business_tenant

    outbox = ScheduledNotification.objects.select_related("tenant").filter(
        tenant_id=tenant_id, business_idempotency_key=business_key, trigger="school_report_request",
    ).first()
    if not outbox or not claim_id or not start_send:
        raise ValueError("report_photo_claim_required")
    resolved = target(outbox)
    host = outbox.tenant.domains.filter(
        is_primary=True, is_active=True,
    ).values_list("host", flat=True).first()
    expected = preview_url(host)
    if (not resolved or not host or str(resolved[0].pk) != str(data.get("target_id"))
            or outbox.recipient_fingerprint not in build_recipient_fingerprint_candidates(data.get("to"))
            or [r.get("value") for r in replacements if r.get("key") in ("사이트링크", "#{사이트링크}")] != [expected]):
        raise ValueError("report_photo_recipient_changed")
    student, term = resolved
    raw = secrets.token_urlsafe(32)

    @transaction.atomic
    def bind_at_send_boundary():
        # A stale retry may have constructed a second request. Only the worker
        # winning the durable processing -> sending transition can bind its link.
        claimed = notification_logs_for_business_tenant(tenant_id).select_for_update().filter(
            pk=claim_id, status="processing", business_idempotency_key=business_key,
            message_mode="alimtalk", target_type="student", target_id=str(student.pk),
            recipient_fingerprint__in=build_recipient_fingerprint_candidates(student.phone),
        ).first()
        if not claimed or not target(outbox) or not start_send():
            return False
        ReportPhotoGrant.objects.update_or_create(
            tenant=outbox.tenant, student=student, business_key=business_key, used_at=None,
            defaults={
                "digest": digest_token(raw), "expires_at": timezone.now() + timedelta(days=7),
                "recipient_user_id": student.user_id, **term,
            },
        )
        return True

    return [
        {**item, "value": f"https://{host}/report-photo#{raw}"} if item["key"] == "사이트링크" else item
        for item in replacements
    ], bind_at_send_boundary
