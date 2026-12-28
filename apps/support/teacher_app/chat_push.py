"""Deliver generic, opt-in chat signals under the student scheduler lock."""
import json
import logging
import time
from datetime import timedelta

from django.conf import settings
from django.db.models import F, Q
from django.http import Http404
from django.utils import timezone

from apps.core.services.jsw_academy import jsw_enabled
from apps.core.services.tenant_access import STAFF_ROLES
from apps.domains.community.models import ReviewChatMessage, ReviewChatRead
from apps.domains.community.services.review_chat import active_members, room_lookup
from apps.domains.teacher_app.push.models import ChatPushDelivery, PushSubscription, ChatPushDevice
from apps.domains.teacher_app.push.security import is_allowed_web_push_endpoint
from apps.support.community.review_chat_access import student_recipients


logger = logging.getLogger(__name__)


def queue(message, sender, room):
    devices = ChatPushDevice.objects.filter(tenant_id=sender.tenant_id)
    if room.first_id:
        peer = room.second if room.first_id == sender.pk else room.first
        if peer.role not in {"student", "parent"} or peer.tenant_id != sender.tenant_id:
            return
        devices = devices.filter(user_id=peer.user_id, learning_device__isnull=peer.role == "parent")
    elif room.lecture_id or room.section_id:
        devices = devices.filter(learning_device__isnull=False, user_id__in=student_recipients(room))
    else:
        return
    ChatPushDelivery.objects.bulk_create([
        ChatPushDelivery(device_id=pk, message_id=message.pk)
        for pk in devices.exclude(user_id=sender.user_id).values_list("pk", flat=True)
    ], batch_size=500)


def eligible(device, message_id):
    tenant = device.tenant
    if not jsw_enabled(tenant) or not is_allowed_web_push_endpoint(device.endpoint):
        return False
    if PushSubscription.objects.filter(endpoint=device.endpoint).exists():
        return False
    recipients = active_members(tenant.pk).filter(user_id=device.user_id)
    if device.learning_device_id:
        origin = device.learning_device
        if (origin.user_id, origin.tenant_id, origin.endpoint) != (device.user_id, device.tenant_id, device.endpoint):
            return False
        member = recipients.filter(role="student", user__student_profile__pk=origin.student_id).first()
    else:
        member = recipients.filter(role="parent").first()
    if not member:
        return False
    message = ReviewChatMessage.objects.filter(
        pk=message_id, room__tenant=tenant, sender__tenant=tenant, sender__is_active=True,
        sender__user__is_active=True, sender__role__in=STAFF_ROLES,
    ).exclude(sender=member).select_related("room").first()
    if not message or ReviewChatRead.objects.filter(
        room_id=message.room_id, member=member, last_read_id__gte=message_id,
    ).exists():
        return False
    try:
        room = room_lookup(member, message.room.key)
    except Http404:
        return False
    return bool(room and room.pk == message.room_id)


def deliver(device):
    from pywebpush import webpush

    webpush(
        subscription_info={
            "endpoint": device.endpoint,
            "keys": {"p256dh": device.p256dh_key, "auth": device.auth_key},
        },
        data=json.dumps({"type": "chat-message"}),
        vapid_private_key=settings.STUDENT_VAPID_PRIVATE_KEY,
        vapid_claims={"sub": f"mailto:{settings.VAPID_CONTACT_EMAIL}"},
        timeout=4, ttl=300,
    )


def dispatch_chat_pushes(*, tenant_id=None):
    # Caller holds student.reminders lock. Reserve first, retry only known rejections.
    deadline = time.monotonic() + 12
    now = timezone.now()
    pending = ChatPushDelivery.objects.all()
    if tenant_id is not None:
        pending = pending.filter(device__tenant_id=tenant_id)
    stale = pending.filter(
        Q(claimed_at__lt=now - timedelta(minutes=2)) | Q(created_at__lt=now - timedelta(minutes=15))
    )
    failures = stale.delete()[0]
    ids = list(pending.filter(claimed_at=None).order_by("pk").values_list("pk", flat=True)[:100])
    notified = set()
    for pk in ids:
        if time.monotonic() >= deadline:
            break
        job = pending.filter(pk=pk, claimed_at=None).select_related("device__tenant", "device__learning_device").first()
        if not job:
            continue
        row = pending.filter(pk=pk)
        if job.device_id in notified or not eligible(job.device, job.message_id):
            row.delete()
            continue
        if not row.filter(claimed_at=None).update(claimed_at=timezone.now(), attempts=F("attempts") + 1):
            continue
        try:
            deliver(job.device.learning_device or job.device)
            notified.add(job.device_id)
        except Exception as exc:
            code = getattr(getattr(exc, "response", None), "status_code", None)
            if code in (404, 410):
                ChatPushDevice.objects.filter(
                    tenant_id=job.device.tenant_id, pk=job.device_id, endpoint=job.device.endpoint,
                ).delete()
                continue
            logger.warning("Chat push not accepted: job=%s status=%s", pk, code)
            if code in (429, 500, 502, 503, 504) and job.attempts < 2:
                row.update(claimed_at=None)
                continue
            failures += 1
        row.delete()
    return failures
