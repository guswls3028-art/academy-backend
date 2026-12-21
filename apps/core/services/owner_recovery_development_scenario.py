"""Exercise the public owner proof request on a sealed, mock-only development release."""

import re
from uuid import UUID

import requests
from django.db import transaction

from apps.core.models import OwnerRecovery, TenantMembership
from apps.core.models.user import user_internal_username
from apps.core.services.development_qa_ownership import WRONG_NOTE_SETUP_SCHEMA, verify_setup_owner
from apps.core.services.enrollment_notice_development_scenario import (
    cache_state, check_mock, owner_id, require, setup_seal,
)
from apps.core.services.owner_recovery import enroll_owner_contact
from apps.core.services.weekly_guide_development_scenario import worker_receipts
from apps.core.services.wrong_note_development_scenario import api, poll
from apps.domains.messaging.models import AutoSendConfig, NotificationLog, ScheduledNotification
from apps.domains.messaging.services.queue_service import build_enqueued_business_key
from apps.domains.messaging.security import (
    SENSITIVE_MESSAGE_PLACEHOLDER, build_recipient_fingerprint, redact_terminal_delivery_payload,
)

PATH = "auth/owner-recovery/"
TRIGGER = "password_find_otp"
TEMPLATE = "development-mock-password_find_otp"
PHONE = "01099000991"


def _scope(tenant, capability):
    check_mock()
    seal = setup_seal(tenant.code)
    verify_setup_owner(tenant.code, tenant.pk, capability, seal.payload, schema=WRONG_NOTE_SETUP_SCHEMA)
    sender = owner_id()
    require(seal.target_tenant_id == tenant.pk != sender, "Invalid owner recovery QA scope.")
    member = TenantMembership.objects.select_related("user").get(
        tenant=tenant, role="owner", is_active=True, user__tenant=tenant, user__is_active=True,
        user__username=user_internal_username(tenant, "ymath-qa-organization-owner"),
    )
    return seal, sender, member


def _verified_receipt(tenant, capability):
    """Bind one terminal owner log to the sealed academy before reading or pruning it."""
    seal, sender, member = _scope(tenant, capability)
    boxes = list(ScheduledNotification.objects.select_for_update().filter(tenant=tenant, trigger=TRIGGER)[:2])
    logs = list(NotificationLog.objects.select_for_update().filter(
        source_tenant=tenant, notification_type=TRIGGER,
    )[:2])
    if not boxes and not logs and not OwnerRecovery.objects.filter(membership=member, sent_at__isnull=False).exists():
        return None
    require(len(boxes) == len(logs) == 1, "Missing or ambiguous owner recovery delivery.")
    box, log = boxes[0], logs[0]
    fingerprint = build_recipient_fingerprint(PHONE)
    require(
        member.user.phone == PHONE and box.created_at >= seal.created_at and log.sent_at >= seal.created_at
        and box.status == "sent" and log.tenant_id == sender and log.status == "sent" and log.success
        and log.message_mode == "alimtalk" and log.target_type == "account"
        and log.target_id == f"owner:{member.user_id}"
        and log.origin_type == box.origin_type == "recovery" and log.origin_id == box.origin_id
        and re.fullmatch(r"owner:[0-9a-f]{32}", log.origin_id)
        and re.fullmatch(r"[0-9a-f]{64}", box.business_idempotency_key)
        and log.business_idempotency_key == box.business_idempotency_key
        and fingerprint and log.recipient_fingerprint == box.recipient_fingerprint == fingerprint
        and re.fullmatch(r"mock-[0-9a-f]{12}", log.provider_message_id or "")
        and str(UUID(log.sqs_message_id)) == log.sqs_message_id
        and log.message_body == SENSITIVE_MESSAGE_PLACEHOLDER
        and isinstance(box.payload, dict) and box.payload.get("template_id") == TEMPLATE
        and box.payload == redact_terminal_delivery_payload(trigger=TRIGGER, payload=box.payload)
        and box.payload.get("tenant_id") == sender and box.payload.get("source_tenant_id") == tenant.pk
        and box.payload.get("target_id") == log.target_id and box.payload.get("origin_id") == log.origin_id
        and box.payload.get("occurrence_key") == f"dispatch:{box.dispatch_key.hex}"
        and box.business_idempotency_key == build_enqueued_business_key(
            tenant_id=tenant.pk, payload={**box.payload, "to": PHONE},
        ),
        "Owner recovery did not match its terminal mock receipt.",
    )
    return box, log, cache_state({"owner_id": sender, "messages": [log.sqs_message_id]})


def run(tenant, capability, *, release, production_database):
    from apps.core.management.commands.verify_development_wrong_notes import check_boundary

    check_boundary(release, production_database)
    _, sender, member = _scope(tenant, capability)
    require(AutoSendConfig.objects.filter(
        tenant_id=sender, trigger=TRIGGER, template__tenant_id=sender,
        template__solapi_status="APPROVED", template__solapi_template_id=TEMPLATE,
    ).exists(), "Expected the development-only owner recovery template.")
    user = member.user
    require(not user.phone and not OwnerRecovery.objects.filter(membership=member).exists(),
            "Expected a fresh synthetic owner.")
    user.phone = PHONE
    user.save(update_fields=["phone"])
    require(enroll_owner_contact(tenant, user), "Synthetic owner contact could not be enrolled.")
    account_before = (user.password, user.token_version)
    with requests.Session() as public:
        public.trust_env = False
        public.headers["X-Tenant-Code"] = tenant.code
        require(api(public, "GET", PATH) == {"available": True}, "Owner recovery is unavailable.")
        response = api(public, "POST", PATH, json={"mode": "password", "name": user.name, "phone": PHONE})
        require(set(response) == {"challenge"}, "Unexpected owner recovery response.")
        # Deliberately use a different purpose. Even a coincidental digit match cannot pass.
        denied = api(public, "POST", PATH + "confirm/", 400, json={
            "mode": "username", "challenge": response["challenge"], "code": "00000000",
        })
        require(set(denied) == {"detail"}, "Owner recovery did not reject an unrelated proof.")
    user.refresh_from_db()
    require(
        (user.password, user.token_version) == account_before
        and OwnerRecovery.objects.filter(
            membership=member, challenge__isnull=False, tries_left=4, window_count=1, sent_at__isnull=False,
        ).exclude(proof="").exists(),
        "Rejected proof did not preserve the owner account and consume one attempt.",
    )
    queued = ScheduledNotification.objects.only("business_idempotency_key").get(
        tenant=tenant, trigger=TRIGGER, status="sent",
    )
    worker_receipts(tenant, [queued])
    with transaction.atomic():
        receipt = _verified_receipt(tenant, capability)
        require(receipt, "Owner recovery worker receipt missing.")
        box, log, (redis, locks, _) = receipt
    poll(lambda: redis.exists(*locks), lambda count: count == 0, lambda _: False, "Owner recovery lock release", 30)
    return {"outbox_id": box.pk, "log_id": log.pk, "mock_calls": 1, "rejected_proofs": 1}


def prune(tenant, capability):
    """Called inside the locked scenario cleanup transaction, before the source FK can be cleared."""
    receipt = _verified_receipt(tenant, capability)
    if not receipt:
        return None
    box, log, (redis, locks, progress) = receipt
    require(not redis.exists(*locks), "Owner recovery delivery still leased.")
    redis.delete(*progress)
    require(not redis.exists(*progress), "Owner recovery progress cleanup incomplete.")
    ids = box.pk, log.pk
    deleted, _ = log.delete()
    require(deleted == 1, "Owner recovery receipt count changed.")
    return ids


def verify_deleted(ids):
    if ids:
        box_id, log_id = ids
        require(not ScheduledNotification.objects.filter(pk=box_id).exists()
                and not NotificationLog.objects.filter(pk=log_id).exists(),
                "Owner recovery delivery remains after cleanup.")
