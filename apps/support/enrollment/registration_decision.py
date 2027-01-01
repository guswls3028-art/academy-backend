"""Atomic receipt and first-account decision shared by API and Tools. No HTTP dependencies."""
from django.db import transaction
from django.utils import timezone

from apps.core.services.jsw_academy import jsw_enabled
from apps.domains.enrollment.models import Enrollment, EnrollmentNoticeRecipient, EnrollmentNoticeRegistration
from apps.domains.messaging.security import build_recipient_fingerprint
from apps.domains.students.models import Student
from apps.domains.students.services.account_notice import PENDING_NOTICE_CLEARED
from .notice_contacts import registration_notice_contact


class ReceiptConflict(ValueError):
    pass


class InvalidRoster(ValueError):
    pass


def _recipient(registration, student, role, first, now, *, student_first):
    mode = getattr(registration, role + "_notice")
    phone, account_id = registration_notice_contact(student, role, student_first=student_first)
    status = "queued"
    if mode == "skip" or (student_first and role == "parent" and mode == "auto"):
        status = "skipped"
    elif mode == "auto" and not first:
        status = "not_first"
    elif not phone or not account_id:
        status = "no_recipient"
    elif (role == "student" and mode == "auto" and registration.parent_notice != "skip"
          and (not student_first or registration.parent_notice == "send")
          and phone == registration_notice_contact(student, "parent", student_first=student_first)[0]):
        status = "shared_recipient"
    initial = mode == "auto" and first and status == "queued"
    return EnrollmentNoticeRecipient(
        registration=registration, student_id=student.pk, role=role, status=status,
        recipient_fingerprint=build_recipient_fingerprint(phone) if status == "queued" else "",
        account_id=account_id if status == "queued" else None,
        initial_notice_since=student.pending_account_notice_since if initial else None,
        source_origin_type=student.pending_account_notice_origin_type if initial else "",
        source_origin_id=student.pending_account_notice_origin_id if initial else "",
        next_attempt_at=now if status == "queued" else None,
    )


@transaction.atomic
def record_registration(*, tenant, actor_id, lecture_obj, students, request_id, student_notice, parent_notice,
                        enroll, eager=False):
    if lecture_obj.tenant_id != tenant.pk:
        raise InvalidRoster()
    lecture = lecture_obj.pk
    ids = sorted(set(students))
    registration, new = EnrollmentNoticeRegistration.objects.get_or_create(
        tenant=tenant, actor_id=actor_id, request_id=request_id,
        defaults=dict(lecture=lecture_obj, student_ids=ids, student_notice=student_notice, parent_notice=parent_notice),
    )
    if not new:
        if (registration.lecture_id, registration.student_ids, registration.student_notice, registration.parent_notice) != (
            lecture, ids, student_notice, parent_notice,
        ):
            raise ReceiptConflict()
        return registration

    # Serialize decisions across lectures and legacy write paths, before observing first enrollment.
    roster = list(Student.objects.select_for_update(of=("self",)).select_related("parent")
                  .filter(tenant=tenant, pk__in=ids, deleted_at__isnull=True).order_by("pk"))
    if len(roster) != len(ids):
        raise InvalidRoster()
    already_active = set(Enrollment.objects.filter(
        tenant=tenant, lecture__tenant=tenant, lecture__is_system=False, student_id__in=ids, status="ACTIVE",
    ).values_list("student_id", flat=True))
    enroll(ids)
    recipients = []
    consumed = []
    now = timezone.now()
    student_first = jsw_enabled(tenant)
    for student in roster:
        first = not lecture_obj.is_system and student.pk not in already_active and bool(
            student.pending_account_notice_since or student.pending_account_notice_student_password_ciphertext
            or student.pending_account_notice_parent_password_ciphertext
        )
        if first:
            consumed.append(student.pk)
        for role in ("student", "parent"):
            recipients.append(_recipient(registration, student, role, first, now, student_first=student_first))
    EnrollmentNoticeRecipient.objects.bulk_create(recipients)
    if consumed:
        # A later lecture, retry of the old API, or initial-notice recovery must respect this decision.
        Student.objects.filter(tenant=tenant, pk__in=consumed).update(**PENDING_NOTICE_CLEARED, updated_at=now)
    if eager and len(ids) == 1 and any(recipient.status == "queued" for recipient in recipients):
        # Preserve prompt delivery for the ordinary single-student flow. A process restart
        # or admission failure leaves the exact same durable jobs for the periodic consumer.
        from .notice_dispatch import process_registration_notices
        transaction.on_commit(lambda: process_registration_notices(registration=registration, limit=2), robust=True)
    return registration
