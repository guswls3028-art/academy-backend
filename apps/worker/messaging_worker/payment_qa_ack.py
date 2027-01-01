"""Bind a synthetic receipt to the actual development queue message and mock send."""

import re
from uuid import UUID

from .qa_ack import _Scope, _development_release, sealed_delivery

PREFIX = "development.qa.payment."
ACTOR = "payment-development-runner"
SCHEMA = "payment-worker/v1"
TRIGGER = "payment_complete"
ORIGIN = "fees.payment_complete"
PHONES = {"student": "01098000001", "parent": "01099000002"}


class _PaymentScope(_Scope):
    prefix = PREFIX

    def _log_target(self):
        p = self.payload
        return {
            "target_type": p["role"], "target_id": str(p["student_id"]),
            "origin_type": ORIGIN, "origin_id": p["origin_id"],
        }, TRIGGER


def payment_ack_scope(cfg, raw, data, owner_id, source_id):
    if not source_id or source_id == owner_id or owner_id != cfg.OWNER_TENANT_ID:
        return None
    from apps.core.models import OpsAuditLog

    try:
        plan = OpsAuditLog.objects.get(
            action=PREFIX + "plan", actor_username=ACTOR, result="success",
            target_tenant_id=source_id, target_tenant__code__startswith="qa-ymath-realuse-wn-",
        )
    except OpsAuditLog.DoesNotExist:
        return None

    from apps.domains.messaging.jsw_receipt import RECEIPT_TEMPLATE_ID
    from apps.domains.messaging.models import ScheduledNotification

    p = plan.payload
    role = data.get("target_type")
    target = p["targets"].get(role)
    release = _development_release(cfg.MESSAGING_SQS_QUEUE_NAME)
    if (not release or p.get("release") != release or p.get("schema") != SCHEMA
            or p.get("tenant_id") != source_id or p.get("owner_id") != owner_id
            or str(UUID(plan.summary)) != plan.summary or set(p["targets"]) != set(PHONES) or not target):
        raise ValueError("Payment QA plan does not match this candidate or recipient")
    key = data.get("business_idempotency_key") or ""
    origin = data.get("origin_id") or ""
    if (not re.fullmatch(r"[0-9a-f]{64}", key)
            or not re.fullmatch(rf"payment:{int(target['invoice_id'])}:[1-9][0-9]{{0,17}}", origin)
            or data.get("origin_type") != ORIGIN or data.get("domain_object_id") != origin
            or data.get("message_mode") != "alimtalk" or data.get("template_id") != RECEIPT_TEMPLATE_ID
            or data.get("target_id") != str(target["student_id"]) or data.get("to") != PHONES[role]):
        raise ValueError("Payment QA message does not match its sealed invoice and recipient")
    box_id = ScheduledNotification.objects.values_list("pk", flat=True).get(
        tenant_id=source_id, trigger=TRIGGER, origin_type=ORIGIN, origin_id=origin, created_at__gte=plan.created_at,
        business_idempotency_key=key, payload__tenant_id=owner_id, payload__source_tenant_id=source_id,
        payload__target_type=role,
    )
    return _PaymentScope({
        **sealed_delivery(plan, source_id, raw), "schema": SCHEMA, "release": release, "plan_id": plan.pk,
        "request_id": plan.summary, "source_tenant_id": source_id, "owner_tenant_id": owner_id,
        "role": role, "student_id": target["student_id"], "origin_id": origin,
        "outbox_id": box_id, "business_key": key,
    }, role == "student")
