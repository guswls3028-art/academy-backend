"""Recover one failed development fixture using its original immutable API and host-local capability."""

import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path
from tempfile import gettempdir
from uuid import UUID

RELEASE = "sha-905e970217b72172c40bf7532b0c91eaec7c1669-run-47177414977-1"
CODE = "qa-ymath-realuse-wn-47177414977-1-e76ab06fe83c"
TENANT = 1622
ACTION = "development.weekly-guide.recovered-rejection"
TRIGGER = "weekly_class_guide"
REASON = "common_template_not_allowed"
STATE = "owned-scope.json"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def require_unclaimed_rejection(log):
    require(log.status == "failed" and not log.success and log.failure_reason == REASON
            and log.amount_deducted == 0 and not any((log.claimed_at, log.provider_message_id,
                log.provider_reference_kind, log.origin_type, log.origin_id, log.business_idempotency_key,
                log.recipient_fingerprint)), "Missing definitive legacy pre-provider rejection")


def load_scope(directory_fd):
    with os.fdopen(os.open(STATE, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)) as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_uid == os.geteuid() and info.st_nlink == 1 and info.st_size < 1024,
                "Unexpected recovery file ownership")
        scope = json.load(stream)
    require(set(scope) == {"code", "capability"} and scope["code"] == CODE
            and re.fullmatch("[0-9a-f]{64}", scope["capability"]), "Unexpected recovery scope")
    return scope["capability"]


def inspect_fixture(tenant, ai):
    from apps.core.services.enrollment_notice_development_scenario import cache_state, owner_id
    from apps.domains.attendance.models import ClassAttendanceAlertDelivery
    from apps.domains.messaging.models import NotificationLog, ScheduledNotification
    from apps.domains.messaging.security import build_recipient_fingerprint, sanitize_message_body_for_log
    from apps.domains.messaging.services.queue_service import build_enqueued_business_key
    from apps.domains.results.models.weekly_guide import WeeklyGuidePublication
    from apps.support.messaging.weekly_guides import _prepare

    owner = owner_id()
    require(ai.present and ai.seal.target_tenant_id == TENANT and owner != TENANT
            and not any(ai.inspect().values()), "Unexpected fixture or AI ownership")
    boxes = list(ScheduledNotification.objects.filter(tenant=tenant).order_by("pk"))
    logs = list(NotificationLog.objects.filter(source_tenant=tenant).order_by("pk"))
    triggers = {TRIGGER, "check_in_complete", "absent_occurred"}
    require(len(boxes) == len(logs) == 3 and {b.trigger for b in boxes} == triggers
            and {r.notification_type for r in logs} == triggers, "Unexpected delivery inventory")
    by_trigger = {r.notification_type: r for r in logs}
    users = list(tenant.users.order_by("pk").values_list("pk", flat=True))
    require(len(users) == 7, "Unexpected fixture user inventory")
    for box in boxes:
        log = by_trigger[box.trigger]
        require(box.status == "sent" and box.attempt_count == 1 and box.created_at >= ai.seal.created_at
                and log.sent_at >= box.created_at and log.tenant_id == owner
                and log.message_mode == "alimtalk" and log.target_type == "parent"
                and re.fullmatch("[0-9a-f]{64}", box.business_idempotency_key)
                and re.fullmatch("[0-9a-f]{64}", box.recipient_fingerprint)
                and str(UUID(log.sqs_message_id)) == log.sqs_message_id, "Unexpected delivery attribution")
        if box.trigger == TRIGGER:
            publication = WeeklyGuidePublication.objects.get(
                enrollment__tenant=tenant, enrollment__student__tenant=tenant, dispatch__session__lecture__tenant=tenant,
            )
            dispatch = publication.dispatch
            token, enrollment = box.origin_id.split(":")
            require(box.origin_type == TRIGGER and dispatch.outbox_ids == [box.pk]
                    and UUID(token) == dispatch.pk and enrollment == str(publication.enrollment_id), "Unlinked publication")
            rows, _, template = _prepare(tenant, dispatch.session, dispatch.schedule_id, [publication.enrollment_id])
            row, = rows
            require(row["eligible"] and row["full_report"] == publication.body and template == box.payload["template_id"]
                    and log.target_id == str(row["student_id"])
                    and build_recipient_fingerprint(row["phone"]) == box.recipient_fingerprint
                    and build_enqueued_business_key(tenant_id=TENANT, payload={**box.payload, "to": row["phone"]})
                    == box.business_idempotency_key
                    and sanitize_message_body_for_log(row["body"], notification_type=TRIGGER)[:2000] == log.message_body,
                    "Report, parent or worker envelope mismatch")
            require_unclaimed_rejection(log)
            failed_log, failed_box = log, box
        else:
            delivery = ClassAttendanceAlertDelivery.objects.get(
                outbox=box, enrollment__tenant=tenant, enrollment__student__tenant=tenant, session__lecture__tenant=tenant,
            )
            require(box.origin_type == log.origin_type == "class_attendance_alert" and box.origin_id == log.origin_id
                    and log.target_id == str(delivery.enrollment.student_id) and log.success and log.status == "sent"
                    and re.fullmatch("mock-[0-9a-f]{12}", log.provider_message_id)
                    and log.business_idempotency_key == box.business_idempotency_key
                    and log.recipient_fingerprint == box.recipient_fingerprint, "Unverified attendance mock receipt")
    messages = [r.sqs_message_id for r in logs]
    require(len(set(messages)) == 3, "Duplicate queue receipt")
    redis, locks, _ = cache_state({"owner_id": owner, "messages": messages})
    require(not redis.exists(*locks), "Worker lock still held")
    return failed_log, failed_box, {
        "release": RELEASE, "tenant_id": TENANT, "setup_id": ai.seal.pk, "owner_id": owner,
        "user_ids": users, "outbox_ids": [b.pk for b in boxes], "log_ids": [r.pk for r in logs], "messages": messages,
        "original_delivered": 2, "original_rejected": 1, "failure_reason": REASON,
    }


def independent_zero(inventory, *, clear_finished_progress):
    from django.contrib.auth import get_user_model
    from django.db.models import Q
    from apps.core.management.commands.setup_ymath_realuse_scenario import Command as Scenario
    from apps.core.models import Tenant
    from apps.core.services.enrollment_notice_development_scenario import cache_state, owner_id, setup_seal
    from apps.domains.ai.models import AIJobModel, AIResultModel
    from apps.domains.messaging.models import NotificationLog, ScheduledNotification

    require(inventory["release"] == RELEASE and inventory["tenant_id"] == TENANT
            and inventory["setup_id"] == setup_seal(CODE).pk and inventory["owner_id"] == owner_id()
            and inventory["failure_reason"] == REASON
            and (inventory["original_delivered"], inventory["original_rejected"]) == (2, 1),
            "Incorrect recovery receipt")
    for field, size in (("user_ids", 7), ("outbox_ids", 3), ("log_ids", 3)):
        ids = inventory[field]
        require(len(ids) == len(set(ids)) == size and all(type(x) is int and x > 0 for x in ids),
                "Incorrect sealed identifier count")
    messages = inventory["messages"]
    require(len(messages) == len(set(messages)) == 3 and all(str(UUID(m)) == m for m in messages),
            "Incorrect sealed queue identifiers")
    redis, locks, progress = cache_state(inventory)
    require(not redis.exists(*locks), "Worker lock still held")
    remaining = {
        **Scenario._remaining_for_code(CODE), **Scenario._non_database_residue(tenant_id=TENANT, tenant_code=CODE),
        "tenant_ids": Tenant.objects.filter(pk=TENANT).count(),
        "user_ids": get_user_model().objects.filter(pk__in=inventory["user_ids"]).count(),
        "outboxes": ScheduledNotification.objects.filter(Q(tenant_id=TENANT) | Q(pk__in=inventory["outbox_ids"])).count(),
        "owner_logs": NotificationLog.objects.filter(
            Q(source_tenant_id=TENANT) | Q(retired_source_tenant_id=TENANT) | Q(pk__in=inventory["log_ids"])
        ).count(),
        "ai_jobs": AIJobModel.objects.filter(tenant_id=str(TENANT)).count(),
        "ai_results": AIResultModel.objects.filter(job__tenant_id=str(TENANT)).count(),
        "ai_redis_keys": sum(1 for _ in redis.scan_iter(match=f"tenant:{TENANT}:job:*")),
    }
    require(not any(remaining.values()), "Owned fixture residue remains")
    if clear_finished_progress:
        redis.delete(*progress)
    remaining["messaging_redis"] = redis.exists(*locks, *progress)
    require(not remaining["messaging_redis"], "Worker progress remains")
    return remaining


def recover(mode, directory_fd):
    from django.db import connection, transaction
    from apps.core.management.commands.verify_development_wrong_notes import Scenario, cleanup
    from apps.core.models import OpsAuditLog, Tenant
    from apps.core.services.development_qa_ai_cleanup import OwnedQaAI

    with transaction.atomic():
        if mode in ("Plan", "Verify"):
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        else:
            Scenario._lock_tenant_code(CODE)
        receipts = OpsAuditLog.objects.filter(action=ACTION, actor_username="wrong-note-development-runner",
                                              result="failed", payload__release=RELEASE, payload__tenant_id=TENANT)
        receipt = receipts.get() if receipts.exists() else None
        if receipt is None:
            require(mode != "Verify", "Recovery receipt absent")
            capability = load_scope(directory_fd)
            ai = OwnedQaAI(CODE, TENANT, capability, wrong_note_smoke=True)
            source = Tenant.objects if mode == "Plan" else Tenant.objects.select_for_update()
            tenant = source.get(pk=TENANT, code=CODE, is_active=True)
            rejected, box, inventory = inspect_fixture(tenant, ai)
            require(not any(Scenario._non_database_residue(tenant_id=TENANT, tenant_code=CODE).values()),
                    "Unexpected fixture storage or processes")
            if mode == "Plan":
                return {"original_delivered": 2, "original_rejected": 1, "owned_users": 7, "outboxes": 3}
            # Only the two legacy records lack a join key. The prior image verifies and removes both
            # successful attendance receipts and enforces all existing tenant, user and storage cleanup gates.
            require(rejected.delete()[0] == 1 and box.delete()[0] == 1, "Legacy rejection count changed")
            deleted = {}
            cleanup(CODE, capability, deleted_counts=deleted)
            require(deleted.get("weekly_mock_receipts") == 2, "Unexpected successful attendance receipt count")
            OpsAuditLog.objects.create(action=ACTION, result="failed", actor_username="wrong-note-development-runner",
                                       payload=inventory)
        else:
            require(mode != "Plan", "Original fixture already recovered")
            inventory = receipt.payload
    # The audit is committed. A retry can finish cache/file cleanup even if the process was interrupted here.
    try:
        capability = load_scope(directory_fd)
    except FileNotFoundError:
        capability = None
    else:
        require(mode == "Apply", "Host-local capability remains")
        OwnedQaAI(CODE, TENANT, capability, wrong_note_smoke=True)
    remaining = independent_zero(inventory, clear_finished_progress=mode == "Apply")
    if capability is not None:
        os.unlink(STATE, dir_fd=directory_fd)
        os.fsync(directory_fd)
    return {"original_delivered": 2, "original_rejected": 1, "remaining": remaining}


def main(mode, production_database):
    import fcntl
    import django
    django.setup()
    from apps.core.management.commands.verify_development_wrong_notes import check_boundary
    from apps.core.services.enrollment_notice_development_scenario import check_mock

    require(mode in ("Plan", "Apply", "Verify"), "Unexpected recovery operation")
    require(production_database == "postgres", "Original candidate database-denial target required")
    check_boundary(RELEASE, production_database)
    check_mock()
    directory = Path(gettempdir()) / ("academy-weekly-guide-" + hashlib.sha256(RELEASE.encode()).hexdigest()[:24])
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700, "Unsafe ownership directory")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        receipt = recover(mode, fd)
    finally:
        os.close(fd)
    print(json.dumps({"status": "WEEKLY_GUIDE_REJECTION_" + mode.upper(), **receipt}))


if __name__ == "__main__":
    main(*sys.argv[1:])
