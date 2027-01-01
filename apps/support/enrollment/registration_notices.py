"""Register a lecture roster and its staff-selected account notices as one decision."""

from django.db import transaction
from rest_framework.exceptions import APIException, NotFound, ValidationError

from apps.domains.enrollment.models import EnrollmentNoticeRegistration
from apps.domains.enrollment.selectors import get_lecture_for_tenant_or_404
from apps.domains.enrollment.services.lifecycle import bulk_create_enrollments
from apps.domains.messaging.models import ScheduledNotification
from apps.domains.messaging.permissions import can_send_messages
from apps.domains.messaging.selectors import notification_logs_for_business_tenant
from apps.domains.students.models import Student
from .registration_decision import InvalidRoster, ReceiptConflict, record_registration


class RegistrationRequestConflict(APIException):
    status_code = 409
    default_detail = "이미 다른 등록 조건에 사용한 요청입니다. 기존 등록 결과를 확인해 주세요."


def can_select_notice_modes(request):
    return can_send_messages(request, request.tenant)


@transaction.atomic
def register_with_notices(*, tenant, actor_id, lecture, students, request_id, student_notice, parent_notice):
    lecture_obj = get_lecture_for_tenant_or_404(tenant=tenant, lecture_id=lecture)

    def enroll(ids):
        bulk_create_enrollments(tenant=tenant, lecture_id=lecture, student_ids=ids, schedule_account_notice=False)

    try:
        return record_registration(tenant=tenant, actor_id=actor_id, lecture_obj=lecture_obj, students=students,
                                   request_id=request_id, student_notice=student_notice, parent_notice=parent_notice,
                                   enroll=enroll, eager=True)
    except ReceiptConflict as exc:
        raise RegistrationRequestConflict() from exc
    except InvalidRoster as exc:
        raise ValidationError({"students": "현재 학원의 활성 학생만 선택할 수 있습니다."}) from exc


def find_registration(*, tenant, actor_id, lecture, request_id=None):
    get_lecture_for_tenant_or_404(tenant=tenant, lecture_id=lecture)
    rows = EnrollmentNoticeRegistration.objects.filter(tenant=tenant, actor_id=actor_id, lecture_id=lecture)
    if request_id:
        rows = rows.filter(request_id=request_id)
    return rows.order_by("-pk").first()


def _delivery(recipient, outboxes, logs):
    status = recipient.status
    log = logs.get(recipient.business_key)
    if status in ("delivered", "provider_failed"):
        status = "delivered" if status == "delivered" else "failed"
    elif log:
        if log.status == "sent":
            confirmed = bool(log.provider_message_id) or log.provider_reference_kind == "none"
            status = "accepted" if log.success and confirmed else "ambiguous"
        elif log.status in ("failed", "ambiguous"):
            status = log.status
        elif log.status in ("processing", "sending", "retryable_failed"):
            status = "processing"
        else:
            status = "ambiguous"
    elif status == "admitted":
        state = outboxes.get(recipient.outbox_id)
        if state in ("failed", "cancelled"):
            status = "failed"
        elif state == "sent":
            status = "processing"
        elif state in ("pending", "dispatching"):
            status = "queued"
        else:
            status = "ambiguous"
    return {"status": status, "log_id": log.pk if log else None}


def verify_registration_notice(*, tenant, actor_id, lecture, request_id, log_id):
    from apps.domains.messaging.provider_delivery import get_provider_delivery_status

    registration = find_registration(tenant=tenant, actor_id=actor_id, lecture=lecture, request_id=request_id)
    if not registration:
        raise NotFound("등록 결과를 찾을 수 없습니다.")
    log = notification_logs_for_business_tenant(tenant).filter(
        pk=log_id, message_mode="alimtalk",
    ).exclude(business_idempotency_key="").first()
    if not log:
        raise NotFound("발송 이력을 찾을 수 없습니다.")
    recipient = registration.recipients.filter(business_key=log.business_idempotency_key).first()
    if not recipient:
        raise NotFound("이 수강 등록에 해당하는 발송 이력이 없습니다.")
    provider = get_provider_delivery_status(log)
    terminal = {"delivered": "delivered", "failed": "provider_failed"}.get(provider["status"])
    if terminal:
        registration.recipients.filter(pk=recipient.pk, status="admitted").update(status=terminal)
    return {
        "provider_delivery_status": provider["status"], "provider_status_code": provider["status_code"],
        "provider_delivery_checked_at": provider["checked_at"], "provider_delivery_updated_at": provider["updated_at"],
        "provider_delivery_failure_reason": provider["failure_reason"],
    }


def registration_result(registration):
    recipients = list(registration.recipients.all())
    tenant_id = registration.tenant_id
    names = dict(Student.objects.filter(tenant_id=tenant_id, pk__in=registration.student_ids, deleted_at__isnull=True)
                 .values_list("pk", "name"))
    outboxes = dict(ScheduledNotification.objects.filter(
        tenant_id=tenant_id, pk__in=[r.outbox_id for r in recipients if r.outbox_id],
    ).values_list("pk", "status"))
    keys = [r.business_key for r in recipients if r.business_key]
    logs = {row.business_idempotency_key: row for row in notification_logs_for_business_tenant(tenant_id).filter(
        message_mode="alimtalk", business_idempotency_key__in=keys,
    ).only("id", "business_idempotency_key", "status", "success", "provider_message_id", "provider_reference_kind")}
    students = {sid: {"id": sid, "name": names.get(sid, "삭제된 학생")} for sid in registration.student_ids}
    for recipient in recipients:
        students[recipient.student_id][recipient.role] = _delivery(recipient, outboxes, logs)
    return {"request_id": str(registration.request_id), "lecture": registration.lecture_id,
            "students": list(students.values())}
