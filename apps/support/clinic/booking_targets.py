"""Narrow the existing remediation projection to active, signed-in student accounts."""

from django.db.models import F

from academy.adapters.db.django.repositories_clinic_targets import clinic_links_for_admin_targets
from apps.core.models import TenantMembership
from apps.domains.results.utils.clinic import filter_current_clinic_links, filter_tenant_consistent_source_links
from apps.support.attendance.learning_todo_eligibility import ineligible_learning_todo_pairs


def open_targets(tenant, *, student=None, selected=None, lecture_ids=None):
    qs = clinic_links_for_admin_targets(tenant=tenant, include_resolved=False).filter(
        session__lecture_id=F("enrollment__lecture_id"), enrollment__status="ACTIVE",
        enrollment__student__deleted_at__isnull=True, enrollment__student__user__is_active=True,
        enrollment__student__user_id__in=TenantMembership.objects.filter(
            tenant=tenant, is_active=True, role="student",
        ).values("user_id"),
    )
    if student is not None:
        qs = qs.filter(enrollment__student=student, booking_prompt__active=True)
    if lecture_ids:
        qs = qs.filter(enrollment__lecture_id__in=lecture_ids)
    if selected is not None:
        qs = qs.filter(pk__in=selected).select_for_update(of=("self",))
    rows = list(qs.order_by("pk"))
    if not rows:
        return []
    consistent = filter_tenant_consistent_source_links(rows, tenant=tenant)
    links = filter_current_clinic_links(consistent, tenant=tenant)
    absent = ineligible_learning_todo_pairs(
        tenant=tenant, enrollment_session_pairs={(link.enrollment_id, link.session_id) for link in links},
    )
    return [link for link in links if (link.enrollment_id, link.session_id) not in absent]
