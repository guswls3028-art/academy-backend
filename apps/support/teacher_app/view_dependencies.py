"""Cross-domain dependencies for teacher app BFF views."""

from __future__ import annotations

from typing import Any


def notification_summary_counts(*, tenant: Any) -> dict[str, int]:
    from apps.domains.clinic.contracts import participant_tenant_scope
    from apps.domains.clinic.models import SessionParticipant
    from apps.domains.community.selectors.post_selector import get_pending_post_counts
    from apps.domains.students.models import StudentRegistrationRequest
    from apps.domains.students.services.registration_policy import is_student_self_registration_enabled

    post_counts = get_pending_post_counts(tenant, include_staff_qna=False)
    registration_pending = 0
    if is_student_self_registration_enabled(tenant):
        registration_pending = StudentRegistrationRequest.objects.filter(
            tenant=tenant, status="pending",
        ).count()
    clinic_pending = SessionParticipant.objects.filter(
        participant_tenant_scope(tenant=tenant), tenant=tenant,
        student__deleted_at__isnull=True, status="pending",
    ).count()

    return {
        **post_counts,
        "registration_pending": registration_pending,
        "clinic_pending": clinic_pending,
    }
