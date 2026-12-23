"""Minute scheduler for one-shot student reminders.

The caller holds a dedicated advisory lock. Reserve per-device delivery before
calling the provider. A crash with an uncertain outcome must not send twice.
"""

import json
import logging
import time

from django.conf import settings
from django.db import transaction
from django.db.models import Case, Exists, F, OuterRef, Q, Value, When
from django.utils import timezone

from apps.core.models import TenantMembership
from apps.core.services.tenant_access import STAFF_ROLES
from apps.support.teacher_app.reminder_targets import pending_devices

from .models import (
    StudentReminder, StudentReminderDelivery, StudentReminderSelection, PushSubscription, StudentPushDevice,
)
from .security import is_allowed_web_push_endpoint

logger = logging.getLogger(__name__)
State = StudentReminder.State
Delivery = StudentReminderDelivery.State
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
    if device_id is not None:
        devices = devices.filter(pk=device_id)
    return pending_devices(reminder, devices, before_send=device_id is not None)


def _send(device, reminder_id):
    from pywebpush import webpush

    webpush(
        subscription_info={
            "endpoint": device.endpoint,
            "keys": {"p256dh": device.p256dh_key, "auth": device.auth_key},
        },
        data=json.dumps({"type": "student-reminder", "tag": f"reminder-{reminder_id}"}),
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


def _due():
    # A legacy worker sees the preclaim as running with no deliveries.
    # Its empty completion is recoverable only with no evidence of any attempt.
    return StudentReminder.objects.filter(
        Q(state__in=[State.SCHEDULED, State.RUNNING])
        | (Q(state=State.FINISHED, selected_count__gt=0, selection_claimed_at__isnull=True, attempts=0)
           & ~Exists(StudentReminderDelivery.objects.filter(reminder_id=OuterRef("pk")))),
        send_at__lte=timezone.now(),
    )


@transaction.atomic
def _claim(pk):
    reminder = StudentReminder.objects.select_for_update(of=("self",)).select_related(
        "tenant",
    ).filter(pk=pk, pk__in=_due().values("pk")).first()
    if not reminder:
        return None
    if reminder.state == State.FINISHED:
        if (
            reminder.attempts or reminder.selection_claimed_at or reminder.deliveries.exists()
            or StudentReminder.objects.filter(
                tenant_id=reminder.tenant_id, kind=reminder.kind, target_key=reminder.target_key,
            ).filter(Q(pk__gt=pk) | Q(state__in=[State.SCHEDULED, State.RUNNING])).exists()
        ):
            reminder.selection.all().delete()
            reminder.state = State.CANCELLED
            reminder.save(update_fields=["state", "updated_at"])
            return None
    if reminder.public_state == State.SCHEDULED:
        if reminder.selected_count is not None:
            if reminder.deliveries.exists():
                # Inconsistent prior claim: never generate a second receipt.
                reminder.state = State.FAILED
                reminder.save(update_fields=["state", "updated_at"])
                reminder.selection.all().delete()
                return None
            reminder.selection_claimed_at = timezone.now()
        StudentReminderDelivery.objects.bulk_create([
            StudentReminderDelivery(reminder=reminder, device_id=device_id)
            for device_id in _eligible_devices(reminder).values_list("pk", flat=True)
        ])
        reminder.state = State.RUNNING
        reminder.save(update_fields=["state", "selection_claimed_at", "updated_at"])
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
    with transaction.atomic():
        reminder.save(update_fields=["state", "updated_at"])
        if reminder.selected_count is not None:
            reminder.selection.all().delete()
    return failures


def run_due_student_reminders():
    deadline = time.monotonic() + 35
    failures = 0
    # Terminal jobs left by a rolled-back scheduler may predate selection
    # cleanup. Retain only the never-claimed records eligible for recovery.
    terminal = StudentReminderSelection.objects.filter(
        reminder__state__in=[State.FINISHED, State.FAILED, State.CANCELLED],
    ).filter(
        ~Q(reminder__state=State.FINISHED) | Q(reminder__selection_claimed_at__isnull=False)
        | Q(reminder__attempts__gt=0) | Exists(StudentReminderDelivery.objects.filter(
            reminder_id=OuterRef("reminder_id"),
        )),
    )
    expired_ids = list(terminal.values_list("pk", flat=True)[:500])
    if expired_ids:
        StudentReminderSelection.objects.filter(pk__in=expired_ids).delete()
    due = _due().order_by(
        Case(When(
            Q(state=State.SCHEDULED) | Q(selected_count__isnull=False, selection_claimed_at__isnull=True),
            then="send_at",
        ), default="updated_at"), "pk",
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
            pending = StudentReminder.objects.filter(pk=pk, pk__in=_due().values("pk"))
            with transaction.atomic():
                pending.update(
                    attempts=F("attempts") + 1,
                    state=Case(When(state=State.FINISHED, then=Value(State.RUNNING)), default=F("state")),
                )
                if pending.filter(attempts__gte=MAX_ATTEMPTS).update(state=State.FAILED):
                    StudentReminderSelection.objects.filter(reminder_id=pk).delete()
            failures += 1
    return failures
