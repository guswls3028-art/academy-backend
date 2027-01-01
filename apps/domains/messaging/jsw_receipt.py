"""One approved common-owner template reserved for new JSW full payments."""

import hashlib
import os
import re

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.core.services.jsw_academy import TENANT_CODE, TENANT_ID, jsw_enabled
from apps.shared.utils.student_contact import NO_PHONE_PLACEHOLDER, student_contact_phone

from .alimtalk_content_builders import (
    TYPE_NOTICE_PAYMENT,
    build_unified_replacements,
    render_alimtalk_preview_text,
)
from .policy import (
    get_owner_tenant_id,
    get_trigger_policy,
    is_messaging_disabled,
    is_messaging_restricted,
    is_messaging_runtime_held,
    resolve_kakao_channel,
)

TRIGGER = "payment_complete"
ORIGIN = "fees.payment_complete"
RECEIPT_TEMPLATE_ID = "KA01TP261231160819988gCcFPL8ovDR"
_CHANNEL_DIGEST = "177f194327cf0e304d00d85a0871ac1dc4bd90731c4fb891cf7774261e540637"
_PRIMARY_HOST = "xn--oj4bo6fugp3an0c.com"


def activation_time(tenant):
    """Only a post-rollout opt-in may open this route. No historical replay."""
    from apps.core.models import Program

    if not tenant or not jsw_enabled(tenant):
        return None
    if tenant.pk == TENANT_ID and tenant.code == TENANT_CODE:
        if os.environ.get("ACADEMY_RUNTIME_ENV", "") not in ("", "production"):
            return None
    elif os.getenv("SOLAPI_MOCK", "").lower() != "true":
        return None
    flags = Program.objects.filter(tenant=tenant, is_active=True).values_list("feature_flags", flat=True).first()
    stamp = flags.get("jsw_receipt_enabled_since") if isinstance(flags, dict) else None
    if not isinstance(stamp, str):
        return None
    try:
        since = parse_datetime(stamp)
    except (ValueError, OverflowError):
        return None
    if since is None or timezone.is_naive(since) or since > timezone.now():
        return None
    return since


def approved_channel(tenant_id, pf_id):
    if not pf_id or is_messaging_runtime_held(get_owner_tenant_id()):
        return False
    if tenant_id == TENANT_ID and os.getenv("ACADEMY_RUNTIME_ENV") != "development":
        return (
            settings.MESSAGING_SQS_QUEUE_NAME == "academy-v1-messaging-queue"
            and hashlib.sha256(pf_id.encode()).hexdigest() == _CHANNEL_DIGEST
        )
    return (
        os.getenv("ACADEMY_RUNTIME_ENV") == "development"
        and os.getenv("SOLAPI_MOCK", "").lower() == "true"
        and settings.MESSAGING_SQS_QUEUE_NAME == "academy-v1-development-messaging-queue"
        and pf_id == "development-mock-pfid"
    )


def receipt_template_ready(config):
    """For automatic settings only. Never advertise in the manual catalogue."""
    if config.trigger != TRIGGER or config.message_mode != "alimtalk":
        return False
    tenant = getattr(config, "tenant", None)
    return bool(
        tenant and config.tenant_id == tenant.pk
        and activation_time(tenant)
        and approved_channel(tenant.pk, resolve_kakao_channel(get_owner_tenant_id())["pf_id"])
    )


def _recipient(student):
    raw = (student.phone or "").strip().replace("-", "")
    missing = not raw or raw == NO_PHONE_PLACEHOLDER
    if student.uses_identifier and not missing:
        return None
    role = "parent" if missing else "student"
    phone = student_contact_phone(student, role)
    if not re.fullmatch(r"010[0-9]{8}", phone):
        return None
    if role == "parent":
        from apps.support.messaging.fee_receipt import registered_parent_matches

        if not registered_parent_matches(student, phone):
            return None
    return role, phone


def _payload(payment):
    from .models import AutoSendConfig

    tenant, invoice, student = payment.tenant, payment.invoice, payment.student
    since = activation_time(tenant)
    owner = get_owner_tenant_id()
    if (
        not since or payment.status != "SUCCESS" or payment.amount <= 0
        or invoice.status != "PAID" or invoice.paid_amount != invoice.total_amount
        or not invoice.paid_at or invoice.student_id != student.pk
        or student.deleted_at or student.tenant_id != tenant.pk or invoice.tenant_id != tenant.pk
        or not since <= payment.paid_at <= payment.created_at <= invoice.paid_at <= timezone.now()
        or owner == tenant.pk or get_trigger_policy(TRIGGER) == "DISABLED"
        or is_messaging_disabled(tenant.pk) or is_messaging_restricted(tenant.pk)
        or not approved_channel(tenant.pk, resolve_kakao_channel(owner)["pf_id"])
    ):
        return None
    config = AutoSendConfig.objects.filter(
        tenant=tenant, trigger=TRIGGER, enabled=True, message_mode="alimtalk",
        template__tenant=tenant,
    ).first()
    contact = _recipient(student)
    if not config or not contact:
        return None
    host = tenant.domains.filter(is_primary=True, is_active=True).values_list("host", flat=True).first()
    if not host or (tenant.code == TENANT_CODE and host != _PRIMARY_HOST):
        return None
    name, academy = student.name.strip(), tenant.name.strip()
    if not name or not academy:
        return None
    role, phone = contact
    replacements = build_unified_replacements(TRIGGER, "", {}, academy, name, "https://" + host)
    reference = f"payment:{invoice.pk}:{payment.pk}"
    return config, {
        "source_tenant_id": tenant.pk, "tenant_id": owner, "to": phone,
        "text": render_alimtalk_preview_text(TYPE_NOTICE_PAYMENT, replacements),
        "message_mode": "alimtalk", "template_id": RECEIPT_TEMPLATE_ID,
        "alimtalk_replacements": replacements, "event_type": TRIGGER,
        "target_type": role, "target_id": str(student.pk), "target_name": name[:50],
        "source_domain": "fees", "source_use_case": ORIGIN, "origin_type": ORIGIN,
        "domain_object_id": reference, "origin_id": reference,
        "occurrence_key": f"{TRIGGER}:{reference}",
    }


def persist_receipt(payment):
    """Called once under the locked invoice, only on the new-payment path."""
    from .scheduled import dispatch_notification_now, schedule_notification

    result = _payload(payment)
    if not result:
        return
    config, payload = result
    args = dict(tenant_id=payment.tenant_id, trigger=TRIGGER, payload=payload)
    if config.delay_mode == "immediate":
        dispatch_notification_now(**args)
    elif config.delay_mode in ("delay_minutes", "scheduled_hour") and config.delay_value is not None:
        schedule_notification(**args, delay_mode=config.delay_mode, delay_value=config.delay_value)


def assert_current_receipt(data, tenant_id, business_key, *, channel_source, pf_id, template_id):
    """Rebuild from live scoped rows just before sending. Never retarget a queued receipt."""
    from apps.support.messaging.fee_receipt import current_payment

    from .models import ScheduledNotification
    from .services.queue_service import build_enqueued_business_key

    rejected = "payment_receipt_changed"
    if (
        channel_source != "common_owner" or template_id != RECEIPT_TEMPLATE_ID
        or not approved_channel(tenant_id, pf_id)
        or not business_key or data.get("event_type") != TRIGGER
    ):
        raise ValueError(rejected)
    payment = current_payment(tenant_id, data.get("domain_object_id"))
    result = _payload(payment) if payment else None
    if not result:
        raise ValueError(rejected)
    _, expected = result
    if (
        any(data.get(k) != v for k, v in expected.items())
        or build_enqueued_business_key(tenant_id=tenant_id, payload=expected) != business_key
        or not ScheduledNotification.objects.filter(
            tenant_id=tenant_id, trigger=TRIGGER, origin_type=ORIGIN, origin_id=expected["origin_id"],
            business_idempotency_key=business_key, created_at__gte=payment.invoice.paid_at,
            status__in=(ScheduledNotification.Status.DISPATCHING, ScheduledNotification.Status.SENT),
        ).exists()
    ):
        raise ValueError(rejected)
