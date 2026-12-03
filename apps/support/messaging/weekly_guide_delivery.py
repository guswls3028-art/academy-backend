"""Provider-time check for the exact recipient, lecture delegation and durable occurrence."""

from uuid import UUID

from django.db.models import F

from apps.domains.results.models.weekly_guide import WeeklyGuideDispatch, WeeklyGuidePublication
from apps.domains.results.services.weekly_guide_access import guide_membership, weekly_guide_enabled
from apps.domains.enrollment.models import Enrollment, SessionEnrollment
from apps.domains.messaging.models import ScheduledNotification
from apps.domains.messaging.policy import check_recipient_allowed
from apps.shared.utils.student_contact import student_contact_phone
from apps.support.results.weekly_guide_publication import publication_allowed, reachable_report_parents


def weekly_guide_delivery_is_current(data, tenant_id, business_key):
    if data.get("target_type") != "parent" or data.get("origin_type") != "weekly_class_guide":
        return False
    try:
        token, raw_enrollment = str(data.get("origin_id", "")).split(":")
        token = UUID(token)
        enrollment_id = int(raw_enrollment)
        student_id = int(data["target_id"])
    except (ValueError, TypeError, KeyError):
        return False
    receipt = (
        WeeklyGuideDispatch.objects.filter(
            token_id=token,
            session__lecture__tenant_id=tenant_id,
            session__lecture__is_active=True,
            session__lecture__is_system=False,
            session__session_type="REGULAR",
        )
        .exclude(session__section__section_type="CLINIC")
        .select_related("session__lecture__tenant")
        .first()
    )
    if (
        not receipt
        or not ScheduledNotification.objects.filter(
            tenant_id=tenant_id,
            pk__in=receipt.outbox_ids,
            origin_type="weekly_class_guide",
            origin_id=data["origin_id"],
            business_idempotency_key=business_key,
        ).exists()
    ):
        return False
    session = receipt.session
    tenant = session.lecture.tenant
    if not weekly_guide_enabled(tenant) or not guide_membership(tenant, receipt.actor_id, session.lecture_id):
        return False
    enrollment = (
        Enrollment.objects.filter(
            pk=enrollment_id,
            status="ACTIVE",
            tenant=tenant,
            lecture=session.lecture,
            student_id=student_id,
            student__tenant=tenant,
            student__deleted_at__isnull=True,
        )
        .select_related("student")
        .first()
    )
    if (
        not enrollment
        or not data.get("to")
        or student_contact_phone(enrollment.student, "parent") != data["to"]
        or not check_recipient_allowed(data["to"])
    ):
        return False
    publication = WeeklyGuidePublication.objects.filter(dispatch=receipt, enrollment=enrollment).first()
    if not publication or not publication_allowed(tenant, enrollment, publication):
        return False
    if publication.compact_parent_user_id:
        parents = reachable_report_parents(tenant, {student_id: data["to"]})
        if parents.get(student_id) != publication.compact_parent_user_id:
            return False
    roster = SessionEnrollment.objects.filter(tenant=tenant, enrollment=enrollment, session=session)
    if receipt.schedule_id is None:
        return roster.exists()
    if receipt.schedule_id == 0:
        return roster.filter(schedule_membership__isnull=True).exists()
    return roster.filter(
        schedule_membership__schedule_id=receipt.schedule_id, schedule_membership__schedule__session_id=F("session_id")
    ).exists()
