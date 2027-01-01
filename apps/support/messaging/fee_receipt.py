"""Read only the payment that completed this invoice for this student."""

import re

from django.db.models import F


def current_payment(tenant_id, reference):
    from apps.domains.fees.models import FeePayment

    match = re.fullmatch(r"payment:([1-9][0-9]{0,17}):([1-9][0-9]{0,17})", str(reference or ""))
    if not match:
        return None
    return FeePayment.objects.filter(
        tenant_id=tenant_id, invoice__tenant_id=tenant_id, student__tenant_id=tenant_id,
        invoice_id=int(match[1]), pk=int(match[2]), invoice__student_id=F("student_id"),
    ).select_related("tenant", "invoice", "student").first()


def registered_parent_matches(student, phone):
    """A stale phone field alone cannot authorize disclosure to a guardian."""
    from apps.domains.parents.models import Parent
    from apps.shared.utils.student_contact import contact_phone

    number = Parent.objects.filter(
        pk=student.parent_id, tenant_id=student.tenant_id,
        user__tenant_id=student.tenant_id, user__is_active=True,
        user__tenant_memberships__tenant_id=student.tenant_id,
        user__tenant_memberships__role="parent", user__tenant_memberships__is_active=True,
    ).values_list("phone", flat=True).first()
    return bool(number and contact_phone(number) == phone)
