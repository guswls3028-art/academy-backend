"""Enrollment credential recipients shared by registration and the sending worker."""

from apps.core.services.jsw_academy import jsw_enabled
from apps.shared.utils.student_contact import contact_phone, student_contact_phone


ENROLLMENT_NOTICE_PREFIX = "enrollment-notice:"


def registration_notice_contact(student, role, *, student_first=None):
    if student_first is None:
        student_first = jsw_enabled(student.tenant)
    phone = student_contact_phone(student, role, student_first=student_first)
    if not phone:
        return "", None
    if role == "student":
        return phone, student.user_id
    parent = student.parent
    if not parent or parent.tenant_id != student.tenant_id or contact_phone(parent.phone) != phone:
        return "", None
    return phone, parent.user_id


def assert_legacy_student_welcome_contact(data, *, business_tenant_id):
    """First enrollment without a registration receipt still needs a current destination."""
    from apps.core.models import Tenant
    from apps.core.services.jsw_academy import TENANT_CODE, TENANT_ID
    from apps.domains.students.models import Student

    tenant = Tenant.objects.filter(pk=business_tenant_id).only("code", "is_active").first()
    if tenant is None:
        raise ValueError("recipient_contact_changed")
    if not jsw_enabled(tenant):
        if tenant.pk == TENANT_ID and tenant.code == TENANT_CODE:
            raise ValueError("recipient_contact_changed")
        return

    target = str(data.get("target_id") or "")
    prefix, _, student_id = target.partition(":")
    destination = contact_phone(data.get("to")) if isinstance(data.get("to"), str) else ""
    if (not destination or prefix != "student" or not student_id.isascii() or not student_id.isdecimal()
            or len(student_id) > 19 or not 0 < int(student_id) <= 2**63 - 1
            or target != f"student:{int(student_id)}"):
        raise ValueError("recipient_contact_changed")

    student = Student.objects.filter(
        tenant=tenant, pk=int(student_id), deleted_at__isnull=True,
        user__tenant=tenant, user__is_active=True,
        enrollments__tenant=tenant, enrollments__status="ACTIVE",
        enrollments__lecture__tenant=tenant, enrollments__lecture__is_system=False,
    ).only("phone", "parent_phone", "uses_identifier").first()
    if not student or student_contact_phone(student, "student", student_first=True) != destination:
        raise ValueError("recipient_contact_changed")


def assert_enrollment_notice_delivery(data, *, business_tenant_id, recipient_id):
    """Bind this worker job to the role, account and destination approved on its receipt."""
    from apps.domains.enrollment.models import EnrollmentNoticeRecipient
    from apps.domains.messaging.security import build_recipient_fingerprint_candidates
    from apps.domains.students.models import Student

    raw_destination = data.get("to")
    destination = contact_phone(raw_destination) if isinstance(raw_destination, str) else ""
    business_key = data.get("business_idempotency_key")
    if (not destination or not business_key or data.get("target_type") != "account"
            or not recipient_id.isascii() or not recipient_id.isdecimal() or len(recipient_id) > 19
            or not 0 < int(recipient_id) <= 2**63 - 1):
        raise ValueError("recipient_contact_changed")
    recipient = EnrollmentNoticeRecipient.objects.filter(
        pk=int(recipient_id), registration__tenant_id=business_tenant_id, status="admitted",
        business_key=business_key, outbox_id__isnull=False,
    ).select_related("registration").only(
        "registration__lecture_id", "role", "student_id", "account_id", "recipient_fingerprint",
    ).first()
    if (not recipient or recipient.role not in ("student", "parent")
            or data.get("event_type") != f"registration_approved_{recipient.role}"
            or data.get("target_id") != f"{recipient.role}:{recipient.student_id}"):
        raise ValueError("recipient_contact_changed")

    students = Student.objects.filter(
        pk=recipient.student_id, tenant_id=business_tenant_id, deleted_at__isnull=True,
        enrollments__tenant_id=business_tenant_id, enrollments__lecture_id=recipient.registration.lecture_id,
        enrollments__status="ACTIVE", user__tenant_id=business_tenant_id, user__is_active=True,
    )
    if recipient.role == "parent":
        students = students.filter(parent__user__tenant_id=business_tenant_id, parent__user__is_active=True)
    student = students.select_related("parent", "tenant").only(
        "tenant__code", "tenant__is_active",
        "phone", "parent_phone", "uses_identifier", "tenant_id", "user_id",
        "parent__tenant_id", "parent__phone", "parent__user_id",
    ).first()
    if not student:
        raise ValueError("recipient_contact_changed")
    phone, account_id = registration_notice_contact(student, recipient.role)
    fingerprints = build_recipient_fingerprint_candidates(destination)
    if (not account_id or account_id != recipient.account_id or phone != destination
            or recipient.recipient_fingerprint not in fingerprints or data.get("recipient_fingerprint") not in fingerprints):
        raise ValueError("recipient_contact_changed")
