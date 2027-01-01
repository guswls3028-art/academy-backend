"""Two sealed tuition receipts on the existing isolated messaging candidate."""

import os
import re
from uuid import UUID, uuid4

import requests
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.core.models import OpsAuditLog, Program
from apps.core.services.clinic_notice_development_scenario import _actor, _login
from apps.core.services.development_qa_ownership import WRONG_NOTE_SETUP_SCHEMA, verify_setup_owner
from apps.core.services.enrollment_notice_development_scenario import (
    cache_state, check_mock, owner_id, require, setup_seal,
)
from apps.core.services.wrong_note_development_scenario import api, poll
from apps.domains.fees.models import FeePayment, StudentInvoice
from apps.domains.messaging.jsw_receipt import RECEIPT_TEMPLATE_ID
from apps.domains.messaging.models import AutoSendConfig, MessageTemplate, NotificationLog, ScheduledNotification
from apps.domains.messaging.security import build_recipient_fingerprint, redact_terminal_delivery_payload
from apps.domains.messaging.services.queue_service import build_enqueued_business_key
from apps.domains.parents.services import ensure_parent_account_for_student
from apps.domains.students.models import Student
from apps.worker.messaging_worker.payment_qa_ack import ACTOR, ORIGIN, PHONES, PREFIX, SCHEMA, TRIGGER
from apps.worker.messaging_worker.qa_ack import QUEUE, WORKER


def _scope(tenant, capability):
    check_mock()
    seal = setup_seal(tenant.code)
    verify_setup_owner(tenant.code, tenant.pk, capability, seal.payload, schema=WRONG_NOTE_SETUP_SCHEMA)
    require(seal.target_tenant_id == tenant.pk != owner_id(), "Invalid tuition QA ownership.")
    return seal


@transaction.atomic
def _prepare(tenant, capability, release, password):
    seal = _scope(tenant, capability)
    actor = _actor(tenant)
    program = Program.objects.select_for_update().get(tenant=tenant, is_active=True)
    require(tenant.is_active and tenant.messaging_is_active and not StudentInvoice.objects.filter(tenant=tenant).exists()
            and not OpsAuditLog.objects.filter(target_tenant=tenant, action__startswith=PREFIX).exists()
            and not ScheduledNotification.objects.filter(tenant=tenant, trigger=TRIGGER).exists()
            and not NotificationLog.objects.filter(source_tenant=tenant, notification_type=TRIGGER).exists(),
            "Expected a fresh tuition fixture.")
    students = list(Student.objects.select_for_update().filter(
        tenant=tenant, deleted_at__isnull=True, user__tenant=tenant, user__is_active=True,
    ).order_by("ps_number"))
    require([(s.ps_number, s.phone, s.parent_phone, s.uses_identifier) for s in students] == [
        ("QA-0001", PHONES["student"], "01099000001", False),
        ("QA-0002", "01098000002", PHONES["parent"], False),
    ], "Unexpected synthetic contacts.")
    # The preceding weekly guide intentionally moved the sibling phone after enqueue.
    # Rebind the sealed fixture to the corresponding active guardian for this scenario.
    students[1].parent = ensure_parent_account_for_student(
        tenant=tenant, parent_phone=PHONES["parent"], student_name=students[1].name, initial_password=password,
    ).parent
    students[1].phone = None
    students[1].uses_identifier = True
    students[1].save(update_fields=["phone", "uses_identifier", "parent"])
    require(tenant.domains.filter(host=tenant.code, is_primary=True, is_active=True).exists(),
            "Expected the primary domain of the synthetic tuition tenant.")
    program.feature_flags = {
        **program.feature_flags, "jsw_academy": True, "jsw_receipt_enabled_since": timezone.now().isoformat(),
    }
    program.save(update_fields=["feature_flags"])
    template = MessageTemplate.objects.create(tenant=tenant, category="payment", name="QA 수납", body="납부 확인")
    AutoSendConfig.objects.update_or_create(
        tenant=tenant, trigger=TRIGGER,
        defaults={"enabled": True, "template": template, "message_mode": "alimtalk", "delay_mode": "immediate"},
    )
    today = timezone.localdate()
    targets = {}
    for role, student in zip(PHONES, students):
        invoice = StudentInvoice.objects.create(
            tenant=tenant, student=student, created_by=actor, invoice_number=f"QA-{role}",
            billing_year=today.year, billing_month=today.month, due_date=today, total_amount=30000,
        )
        targets[role] = {"student_id": student.pk, "invoice_id": invoice.pk}
    return OpsAuditLog.objects.create(
        action=PREFIX + "plan", summary=str(uuid4()), actor_username=ACTOR, target_tenant=tenant, result="success",
        payload={"schema": SCHEMA, "release": release, "setup_id": seal.pk, "tenant_id": tenant.pk,
                 "owner_id": owner_id(), "actor_id": actor.pk, "targets": targets},
    )


def run(tenant, password, capability, *, release, production_database):
    from apps.core.management.commands.verify_development_wrong_notes import check_boundary

    check_boundary(release, production_database)
    plan = _prepare(tenant, capability, release, password)
    path = "fees/payments/"
    with requests.Session() as admin:
        require(_login(admin, tenant, "ymath-qa-teacher", password) == plan.payload["actor_id"],
                "Wrong tuition fixture admin.")
        for role, target in plan.payload["targets"].items():
            body = {"invoice_id": target["invoice_id"], "payment_method": "CASH", "expected_paid_amount": 0}
            if role == "student":
                api(admin, "POST", path, 201, json={**body, "amount": 10000, "idempotency_key": plan.summary})
                require(not ScheduledNotification.objects.filter(tenant=tenant, trigger=TRIGGER).exists(),
                        "Partial tuition payment unexpectedly created a receipt.")
                body["expected_paid_amount"] = 10000
            body.update(amount=30000 - body["expected_paid_amount"], idempotency_key=f"{plan.summary}:{role}")
            saved = api(admin, "POST", path, 201, json=body)
            require(api(admin, "POST", path, 201, json=body)["id"] == saved["id"]
                    and api(admin, "GET", f"{path}{saved['id']}/")["status"] == "SUCCESS",
                    "Tuition payment did not persist or replay.")
    poll(lambda: OpsAuditLog.objects.filter(target_tenant=tenant, action=PREFIX + "ack", summary=plan.summary).count(),
         lambda n: n == 2, lambda n: n > 2, "Tuition payment worker acknowledgements", 180)
    with transaction.atomic():
        inventory = _inventory(tenant, capability)
    require(len(inventory["logs"]) == 2 and len(inventory["payments"]) == 3, "Incomplete tuition payments.")
    redis, locks, _ = cache_state(inventory)
    poll(lambda: redis.exists(*locks), lambda n: not n, lambda _: False, "Tuition worker lock release", 30)
    return {"student": 1, "parent": 1, "mock_calls": 2, "acks": 2, "deduplicated": 1,
            "outbox_ids": inventory["boxes"], "log_ids": inventory["logs"]}


def _verify_events(plan, box, log, events):
    role = log.target_type
    retry = role == "student"
    expected = {"mock-send": {"provider_message_id": log.provider_message_id}, "ack": {"deduplicated": retry}}
    if retry:
        expected["redelivery"] = {}
    for row in events:
        kind = row.action.removeprefix(PREFIX)
        require(kind in expected and row.result == "success" and row.summary == plan.summary
                and row.actor_username == WORKER and row.target_tenant_id == plan.target_tenant_id
                and row.payload == {
                    "setup_id": plan.payload["setup_id"], "plan_id": plan.pk, "request_id": plan.summary,
                    "source_tenant_id": plan.target_tenant_id, "owner_tenant_id": plan.payload["owner_id"],
                    "schema": SCHEMA, "release": plan.payload["release"], "queue": QUEUE,
                    "message_id": log.sqs_message_id, "log_id": log.pk, "outbox_id": box.pk,
                    "business_key": box.business_idempotency_key, "origin_id": box.origin_id,
                    "role": role, "student_id": int(log.target_id),
                    "receive_count": 2 if retry and kind == "ack" else 1, **expected.pop(kind),
                }, "Unexpected payment worker evidence.")
    require(not expected, "Missing payment worker mock, redelivery or ACK.")


def _inventory(tenant, capability):
    """Lock the source and its exact common-owner evidence. Missing ACKs retain the fixture."""
    seal = _scope(tenant, capability)
    rows = list(OpsAuditLog.objects.select_for_update().filter(target_tenant=tenant, action__startswith=PREFIX))
    boxes = list(ScheduledNotification.objects.select_for_update().filter(tenant=tenant).filter(
        Q(trigger=TRIGGER) | Q(origin_type=ORIGIN)))
    logs = list(NotificationLog.objects.select_for_update().filter(source_tenant=tenant).filter(
        Q(notification_type=TRIGGER) | Q(origin_type=ORIGIN)))
    payments = list(FeePayment.objects.select_for_update().filter(tenant=tenant))
    invoices = list(StudentInvoice.objects.select_for_update().filter(tenant=tenant))
    inventory = {"owner_id": owner_id(), "messages": [log.sqs_message_id for log in logs],
                 "logs": [log.pk for log in logs], "boxes": [box.pk for box in boxes],
                 "events": [row.pk for row in rows], "payments": [p.pk for p in payments],
                 "invoices": [invoice.pk for invoice in invoices]}
    if not any((rows, boxes, logs, payments, invoices)):
        return inventory
    plans = [row for row in rows if row.action == PREFIX + "plan"]
    require(len(plans) == 1, "Missing or ambiguous tuition plan.")
    plan = plans[0]
    p = plan.payload
    require(plan.actor_username == ACTOR and plan.result == "success" and plan.created_at >= seal.created_at
            and p["schema"] == SCHEMA and p["release"] == os.environ["ACADEMY_DEVELOPMENT_RELEASE_ID"]
            and p["setup_id"] == seal.pk and p["tenant_id"] == tenant.pk and p["owner_id"] == owner_id()
            and p["actor_id"] == _actor(tenant).pk and set(p["targets"]) == set(PHONES)
            and len(invoices) == 2 and len(boxes) == len(logs) == len(set(inventory["messages"]))
            and len(logs) == len({log.provider_message_id for log in logs}),
            "Tuition QA ownership or delivery count changed.")
    pending = {row.pk for row in rows if row.pk != plan.pk}
    verified = set()
    for role, target in p["targets"].items():
        invoice = next(item for item in invoices if item.pk == target["invoice_id"])
        require(invoice.student_id == target["student_id"] and invoice.created_by_id == p["actor_id"]
                and invoice.invoice_number == f"QA-{role}" and invoice.total_amount == 30000
                and invoice.created_at >= seal.created_at, "Unexpected tuition invoice.")
        for payment in [item for item in payments if item.invoice_id == invoice.pk]:
            partial = role == "student" and payment.idempotency_key == plan.summary
            require(payment.created_at >= plan.created_at and payment.student_id == invoice.student_id
                    and payment.recorded_by_id == p["actor_id"] and payment.status == "SUCCESS"
                    and payment.payment_method == "CASH"
                    and payment.amount == (10000 if partial else 20000 if role == "student" else 30000)
                    and (partial or payment.idempotency_key == f"{plan.summary}:{role}"),
                    "Unexpected tuition payment.")
            verified.add(payment.pk)
            if partial:
                continue
            origin = f"payment:{invoice.pk}:{payment.pk}"
            pair = [box for box in boxes if box.origin_id == origin]
            receipts = [log for log in logs if log.origin_id == origin]
            require(invoice.status == "PAID" and invoice.paid_amount == invoice.total_amount
                    and len(pair) == len(receipts) == 1, "Missing or ambiguous tuition receipt.")
            box, log = pair[0], receipts[0]
            fingerprint = build_recipient_fingerprint(PHONES[role])
            require(box.status == "sent" and box.created_at >= plan.created_at and log.tenant_id == owner_id()
                    and box.trigger == log.notification_type == TRIGGER and box.origin_type == log.origin_type == ORIGIN
                    and log.status == "sent" and log.success and log.provider_reference_kind == "group"
                    and log.message_mode == "alimtalk" and log.target_type == role
                    and log.target_id == str(invoice.student_id) and str(UUID(log.sqs_message_id)) == log.sqs_message_id
                    and re.fullmatch(r"mock-[0-9a-f]{12}", log.provider_message_id or "")
                    and fingerprint and log.recipient_fingerprint == box.recipient_fingerprint == fingerprint
                    and box.payload.get("template_id") == RECEIPT_TEMPLATE_ID
                    and box.payload == redact_terminal_delivery_payload(trigger=TRIGGER, payload=box.payload)
                    and box.business_idempotency_key == log.business_idempotency_key == build_enqueued_business_key(
                        tenant_id=tenant.pk, payload={**box.payload, "to": PHONES[role]}),
                    "Unverified tuition worker receipt.")
            events = [row for row in rows if row.payload.get("outbox_id") == box.pk]
            _verify_events(plan, box, log, events)
            pending.difference_update(row.pk for row in events)
            boxes.remove(box)
            logs.remove(log)
    require(not pending and not boxes and not logs and verified == set(inventory["payments"]),
            "Unbound tuition work must be preserved.")
    return inventory


def prune(tenant, capability):
    inventory = _inventory(tenant, capability)
    if inventory["messages"]:
        redis, locks, progress = cache_state(inventory)
        require(not redis.exists(*locks), "Tuition receipt is still leased.")
        redis.delete(*progress)
        require(not redis.exists(*locks, *progress), "Tuition worker cache is not empty.")
    for model, field, scope in ((NotificationLog, "logs", {"tenant_id": owner_id(), "source_tenant": tenant}),
                                (OpsAuditLog, "events", {"target_tenant": tenant})):
        count, _ = model.objects.filter(pk__in=inventory[field], **scope).delete()
        require(count == len(inventory[field]), "Tuition cleanup count changed.")
    return inventory


def verify_deleted(inventory):
    for model, field in ((ScheduledNotification, "boxes"), (NotificationLog, "logs"), (OpsAuditLog, "events"),
                         (FeePayment, "payments"), (StudentInvoice, "invoices")):
        require(not model.objects.filter(pk__in=inventory[field]).exists(), "Tuition QA rows remain.")
