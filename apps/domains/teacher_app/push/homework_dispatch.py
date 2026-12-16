"""Minute scheduler for one-shot student homework reminders.

The caller holds a dedicated advisory lock. Reserve per-device delivery before
calling the provider. A crash with an uncertain outcome must not send twice.
"""

import json
import logging
import time

from django.conf import settings
from django.db import transaction
from django.db.models import Case, F, When
from django.utils import timezone

from apps.core.models import TenantMembership
from apps.core.services.tenant_access import STAFF_ROLES
from apps.support.attendance.learning_todo_eligibility import eligible_learning_todo_enrollment_ids
from apps.support.messaging.assignment_not_submitted_dependencies import (
    missing_homework_assignments,
    missing_homework_target,
)
from apps.support.student_app.learning_todo_policy import lecture_has_current_learning_todos

from .models import HomeworkPush, HomeworkPushDelivery, PushSubscription, StudentPushDevice
from .security import is_allowed_web_push_endpoint

logger = logging.getLogger(__name__)
State = HomeworkPush.State
Delivery = HomeworkPushDelivery.State
MAX_ATTEMPTS = 3


def _eligible_devices(reminder, device_id=None):
    tenant = reminder.tenant
    devices = StudentPushDevice.objects.filter(
        tenant=tenant, student__tenant=tenant, student__deleted_at__isnull=True,
        student__user_id=F("user_id"), user__is_active=True,
        user_id__in=TenantMembership.objects.filter(
            tenant=tenant, role="student", is_active=True,
        ).values("user_id"),
    )
    # Re-read account, tenant and staff role even within a long multi-device batch.
    if not TenantMembership.objects.filter(
        tenant=tenant, tenant__is_active=True, user_id=reminder.teacher_id, user__is_active=True,
        role__in=STAFF_ROLES, is_active=True,
    ).exists():
        return devices.none()
    homework = missing_homework_target(tenant, reminder.homework_id)
    if not homework or not lecture_has_current_learning_todos(
        homework.session.lecture, today=timezone.localdate(),
    ):
        return devices.none()
    if device_id is not None:
        devices = devices.filter(pk=device_id)
    student_ids = list(devices.values_list("student_id", flat=True))
    if not student_ids:
        return devices.none()
    eligible = eligible_learning_todo_enrollment_ids(tenant=tenant, session=homework.session)
    missing = missing_homework_assignments(tenant=tenant, homework=homework, student_ids=student_ids)
    return devices.filter(student_id__in=[
        row.enrollment.student_id for row in missing if row.enrollment_id in eligible
    ])


def _send(device, reminder_id):
    from pywebpush import webpush

    webpush(
        subscription_info={
            "endpoint": device.endpoint,
            "keys": {"p256dh": device.p256dh_key, "auth": device.auth_key},
        },
        data=json.dumps({"type": "homework", "tag": f"homework-{reminder_id}"}),
        vapid_private_key=settings.STUDENT_VAPID_PRIVATE_KEY,
        vapid_claims={"sub": f"mailto:{settings.VAPID_CONTACT_EMAIL}"},
        timeout=5,
        ttl=300,
    )


def _deliver(reminder, receipt):
    device = _eligible_devices(reminder, receipt.device_id).first()
    if (
        not device or not is_allowed_web_push_endpoint(device.endpoint)
        or PushSubscription.objects.filter(endpoint=device.endpoint).exists()
    ):
        return Delivery.SKIPPED
    receipt.attempts += 1
    receipt.state = Delivery.SENDING
    receipt.save(update_fields=["state", "attempts", "updated_at"])
    try:
        _send(device, reminder.pk)
        return Delivery.ACCEPTED
    except Exception as exc:
        code = getattr(getattr(exc, "response", None), "status_code", None)
        if code in (404, 410):
            StudentPushDevice.objects.filter(tenant=reminder.tenant, pk=device.pk).delete()
            return Delivery.SKIPPED
        logger.warning("Student push rejected or unconfirmed: reminder=%s receipt=%s status=%s",
                       reminder.pk, receipt.pk, code)
        if code in (429, 500, 502, 503, 504) and receipt.attempts < MAX_ATTEMPTS:
            return Delivery.READY
        return Delivery.FAILED


@transaction.atomic
def _claim(pk):
    reminder = HomeworkPush.objects.select_for_update(of=("self",)).select_related(
        "tenant",
    ).filter(pk=pk, state__in=[State.SCHEDULED, State.RUNNING], send_at__lte=timezone.now()).first()
    if not reminder:
        return None
    if reminder.state == State.SCHEDULED:
        HomeworkPushDelivery.objects.bulk_create([
            HomeworkPushDelivery(reminder=reminder, device_id=device_id)
            for device_id in _eligible_devices(reminder).values_list("pk", flat=True)
        ])
        reminder.state = State.RUNNING
        reminder.save(update_fields=["state", "updated_at"])
    else:
        # A previous process exited between reservation and the provider response.
        reminder.deliveries.filter(state=Delivery.SENDING).update(state=Delivery.FAILED)
    return reminder


def _run_one(pk, deadline):
    reminder = _claim(pk)
    if not reminder:
        return False
    for receipt in reminder.deliveries.filter(state=Delivery.READY).order_by("pk")[:100]:
        if time.monotonic() >= deadline:
            break
        receipt.state = _deliver(reminder, receipt)
        receipt.save(update_fields=["state", "updated_at"])
    if reminder.deliveries.filter(state=Delivery.READY).exists():
        # Give the next scheduler tick to reminders that have been waiting longer.
        reminder.save(update_fields=["updated_at"])
        return False
    failures = reminder.deliveries.filter(state=Delivery.FAILED).exists()
    reminder.state = State.FAILED if failures else State.FINISHED
    reminder.save(update_fields=["state", "updated_at"])
    return failures


def run_due_homework_pushes():
    deadline = time.monotonic() + 35
    failures = 0
    due = HomeworkPush.objects.filter(
        state__in=[State.SCHEDULED, State.RUNNING], send_at__lte=timezone.now(),
    ).order_by(
        Case(When(state=State.SCHEDULED, then="send_at"), default="updated_at"), "pk",
    ).values_list("pk", flat=True)[:50]
    ids = list(due)
    for index, pk in enumerate(ids):
        now = time.monotonic()
        if now >= deadline:
            break
        try:
            # Reserve a share for the remaining jobs, including unrelated tenants.
            share = (deadline - now) / (len(ids) - index)
            failures += int(_run_one(pk, now + share))
        except Exception as exc:
            # Never log provider payloads, URLs, device secrets or student data.
            logger.error("Student push processing failed: reminder=%s error=%s", pk, type(exc).__name__)
            pending = HomeworkPush.objects.filter(pk=pk, state__in=[State.SCHEDULED, State.RUNNING])
            pending.update(attempts=F("attempts") + 1)
            pending.filter(attempts__gte=MAX_ATTEMPTS).update(state=State.FAILED)
            failures += 1
    return failures
