"""Recheck a scheduled photo request before releasing it to the messaging queue."""

from datetime import timedelta

from django.utils import timezone

from apps.domains.messaging.models import ScheduledNotification
from apps.domains.messaging.security import build_recipient_fingerprint_candidates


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
