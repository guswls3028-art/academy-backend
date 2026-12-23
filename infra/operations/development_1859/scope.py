"""Read-only inventory of the two synthetic academies created by 51312132544/1."""

from datetime import datetime, timezone
import os
import re

from django.apps import apps
from django.conf import settings
from django.db import connection
from django.db.models import Q

from apps.core.management.commands.setup_ymath_realuse_scenario import Command, assert_isolated_runtime
from apps.core.models import OpsAuditLog, Tenant, TenantMembership
from apps.core.services.development_qa_clinic_receipts import TRIGGERS, verified_route
from apps.core.services.development_qa_queue_ack import ACTION, CURRENT_WORKERS, QUEUES
from apps.core.services.development_qa_weekly_receipts import ORIGINS
from apps.core.services.enrollment_notice_development_scenario import cache_state, owner_id
from apps.domains.messaging.selectors import notification_logs_for_business_tenant
from apps.domains.messaging.views.log_views import _alimtalk_logs_for_business_tenant
from libs.redis.client import get_redis_client

from .admission import digest, require

if __package__ == "reviewed1859":
    from .census import census
else:
    from infra.operations.development_1628.census import census

SOURCE = "sha-5dd6d975d924c3f2b14aecbcad27b2eba97492b6-run-51289960842-1"
RELEASE = "sha-f56062ff672c4556c7b54888587f1c9e75b9a646-run-51325964933-1"
SCOPES = {1859: ("qa-ymath-realuse-fe-51312132544-1-8976104f61dc", 127549),
          1860: ("qa-ymath-realuse-fe-51312132544-1-efeca14436ff", 127551)}
START = datetime(2026, 12, 23, 10, 51, tzinfo=timezone.utc)
END = datetime(2026, 12, 23, 12, 12, 7, tzinfo=timezone.utc)
User = apps.get_model("core", "User")
Job = apps.get_model("ai_domain", "AIJobModel")
Result = apps.get_model("ai_domain", "AIResultModel")
Box = apps.get_model("messaging", "ScheduledNotification")
Log = apps.get_model("messaging", "NotificationLog")
Token = apps.get_model("token_blacklist", "OutstandingToken")
Outbox = apps.get_model("core", "PlatformPushOutbox")


def isolated():
    require(os.environ.get("ACADEMY_RUNTIME_ENV") == "development"
            and os.environ.get("DJANGO_SETTINGS_MODULE") == "apps.api.config.settings.development"
            and os.environ.get("ACADEMY_DEVELOPMENT_RELEASE_ID") == RELEASE
            and os.environ.get("SOLAPI_MOCK", "").lower() == "true"
            and settings.R2_STORAGE_BUCKET == "academy-development-artifacts"
            and os.environ.get("REDIS_HOST") == "127.0.0.1"
            and os.environ.get("REDIS_PORT", "6379") == "6379"
            and os.environ.get("REDIS_DB", "0") == "0", "wrong_runtime")
    assert_isolated_runtime()
    with connection.cursor() as cur:
        cur.execute("SELECT current_database(),current_user")
        require(cur.fetchone() == ("academy_api_development", "academy_api_development_app"), "wrong_database")


def setup_record(tid, retired):
    code, pk = SCOPES[tid]
    row = OpsAuditLog.objects.get(action="development.qa.setup", result="success", payload__tenant_id=tid)
    require(row.pk == pk and row.actor_username == "frontend-release-runner"
            and row.target_tenant_id == (None if retired else tid)
            and START <= row.created_at <= END and row.payload["tenant_code"] == code
            and set(row.payload) == {"schema", "tenant_id", "tenant_code", "owner_sha256"}
            and row.payload["schema"] == "frontend-development-qa/v1"
            and re.fullmatch("[0-9a-f]{64}", row.payload["owner_sha256"]), "wrong_setup_record")
    return row


def accounts(tenant):
    members = TenantMembership.objects.filter(tenant=tenant)
    detached = sorted(members.filter(
        user__tenant__isnull=True, is_active=False, user__is_active=False, user__is_superuser=False,
        role__in=("staff", "teacher"), user__username__startswith=f"t{tenant.pk}_",
    ).values_list("user_id", flat=True))
    direct = list(User.objects.filter(tenant=tenant).values_list("pk", flat=True))
    users = sorted(direct + detached)
    require((len(direct), len(detached)) == ((36, 8) if tenant.pk == 1859 else (4, 0))
            and sorted(members.values_list("user_id", flat=True)) == users
            and not TenantMembership.objects.filter(user_id__in=users).exclude(tenant=tenant).exists()
            and not User.objects.filter(pk__in=users, is_superuser=True).exists(), "account_scope_changed")
    return users, detached


def finished_jobs(seal, tid):
    jobs = list(Job.objects.filter(tenant_id=str(tid)).order_by("job_id"))
    ids = [j.job_id for j in jobs]
    require(len(ids) == (45 if tid == 1859 else 0)
            and Result.objects.filter(job__tenant_id=str(tid)).count() == len(ids)
            and all(j.status == "DONE" and j.completed_at and seal.created_at <= j.created_at <= j.completed_at <= END
                    and not (j.locked_by or j.locked_at or j.lease_expires_at)
                    and isinstance(j.payload, dict) and str(j.payload.get("tenant_id", tid)) == str(tid)
                    for j in jobs), "unexpected_jobs")
    # The original consumer release owns these delivery receipts. The replacement host cannot issue them.
    expected = {j.job_id: j.job_type for j in jobs if j.job_type in CURRENT_WORKERS}
    rows = OpsAuditLog.objects.filter(action=ACTION, result="success", payload__setup_id=seal.pk)
    receipts = {}
    for row in rows:
        kind = expected.get(row.summary)
        p = row.payload
        require(kind and row.summary not in receipts and p.get("tenant_id") == tid
                and p.get("release") == SOURCE and seal.created_at <= row.created_at <= END
                and row.actor_username == CURRENT_WORKERS[kind] and p.get("queue") == QUEUES[row.actor_username]
                and p.get("job_type") == kind and re.fullmatch("[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
                                                              str(p.get("message_id"))), "unproven_consumer")
        receipts[row.summary] = (row.pk, p["message_id"])
    require(set(expected) == set(receipts) and len(set(v[1] for v in receipts.values())) == len(expected)
            and len(receipts) == (7 if tid == 1859 else 0), "missing_original_ack")
    return ids, digest(receipts)


def history(tid, ids, retired):
    owner = owner_id()
    rows = list(Log.objects.filter(pk__in=ids).order_by("pk"))
    require(len(rows) == len(ids) == (25 if tid == 1859 else 0)
            and all(r.tenant_id == owner and r.success and r.status == "sent"
                    and r.source_tenant_id == (None if retired else tid)
                    and r.retired_source_tenant_id == (tid if retired else None) for r in rows),
            "shared_history_scope_changed")
    require(not notification_logs_for_business_tenant(owner).filter(pk__in=ids).exists()
            and not _alimtalk_logs_for_business_tenant(owner).filter(pk__in=ids).exists(), "new_shared_access")
    return digest([{f.attname: getattr(r, f.attname) for f in Log._meta.concrete_fields
                    if f.attname not in {"source_tenant_id", "retired_source_tenant_id"}} for r in rows])


def messages(tenant, users, detached):
    tid = tenant.pk
    owner = owner_id()
    require(owner not in SCOPES, "bad_sender")
    rows = Log.objects.filter(source_tenant_id=tid).order_by("pk")
    boxes = Box.objects.filter(tenant_id=tid)
    require(not boxes.exclude(status__in=("sent", "cancelled")).exists()
            and (rows.count(), boxes.count()) == ((59, 60) if tid == 1859 else (0, 0)), "delivery_in_progress")
    clinic, weekly, kept, manual = [], [], [], []
    origins = {f"clinic.{trigger}" for trigger in TRIGGERS}
    for row in rows:
        require(row.tenant_id == owner and row.success and row.status == "sent"
                and START <= row.sent_at <= END, "wrong_message")
        if row.origin_type in origins or row.origin_type in ORIGINS:
            box = boxes.get(business_idempotency_key=row.business_idempotency_key)
            require(box.status == "sent" and box.trigger == row.notification_type and box.origin_type == row.origin_type
                    and row.origin_id == box.origin_id and box.recipient_fingerprint == row.recipient_fingerprint
                    and re.fullmatch("mock-[0-9a-f]{12}", row.provider_message_id or ""), "mock_only")
            if row.origin_type in origins:
                require(verified_route(box, row, retired_staff_ids={str(k) for k in detached}), "wrong_clinic_route")
                clinic.append(row.pk)
            else:
                weekly.append(row.pk)
        else:
            kept.append(row.pk)
            if row.notification_type == "withdrawal_complete":
                box = boxes.get(business_idempotency_key=row.business_idempotency_key)
                previews = apps.get_model("messaging", "NotificationPreviewToken").objects.filter(
                    tenant=tenant, notification_type="withdrawal_complete", used_at__isnull=False, batch_id__isnull=False)
                preview, = [p for p in previews if p.payload.get("confirmation", {}).get("outbox_ids") == [box.pk]
                            and box.payload.get("occurrence_key") == f"batch_{p.batch_id}"]
                manual.append([preview.pk, box.pk, row.pk])
    require((len(clinic), len(weekly), len(manual)) == ((32, 2, 2) if tid == 1859 else (0, 0, 0)), "unexpected_messages")
    scheduled = list(apps.get_model("messaging", "ManualSendRequest").objects.filter(tenant_id=tid))
    require(len(scheduled) == (1 if tid == 1859 else 0), "unexpected_schedules")
    if scheduled:
        receipt, = scheduled
        require(receipt.actor_user_id in users and len(receipt.outbox_ids) == 1
                and boxes.filter(pk__in=receipt.outbox_ids, status="cancelled").count() == 1, "manual_delivery")
        manual.append([receipt.pk, receipt.actor_user_id, *receipt.outbox_ids])
    return clinic + weekly, kept, manual


def delivery_cache_clear(messages):
    if messages:
        redis, locks, progress = cache_state({"messages": messages, "owner_id": owner_id()})
        require(not redis.exists(*locks, *progress), "outstanding_delivery")


def preserved_audits(pks, tid, users, *, retired):
    rows = list(OpsAuditLog.objects.filter(pk__in=pks).order_by("pk").values())
    require(len(rows) == len(pks), "audit_missing")
    for row in rows:
        require(row["target_tenant_id"] == (None if retired else tid), "unexpected_audit_owner")
        row["target_tenant_id"] = None
        if not retired:
            for key in ("actor_user_id", "target_user_id"):
                if row[key] in users:
                    row[key] = None
    # Worker receipts reference the immutable setup ID rather than a tenant FK.
    acks = list(OpsAuditLog.objects.filter(action=ACTION, payload__setup_id=SCOPES[tid][1]).order_by("pk").values())
    require(len(acks) == (7 if tid == 1859 else 0), "missing_preserved_ack")
    return digest([rows, acks])


def preservation(tid, modified, ids):
    audits = sorted(modified[OpsAuditLog])
    require(len(audits) == (373 if tid == 1859 else 2), "unexpected_audit_count")
    messages = sorted({mid for mid in Log.objects.filter(source_tenant_id=tid)
                       .values_list("sqs_message_id", flat=True) if mid})
    delivery_cache_clear(messages)
    return {"audits": audits, "after": preserved_audits(audits, tid, ids["users"], retired=False),
            "messages": messages}


def inventory(tid):
    tenant = Tenant.objects.get(pk=tid, code=SCOPES[tid][0])
    seal = setup_record(tid, False)
    users, detached = accounts(tenant)
    jobs, acks = finished_jobs(seal, tid)
    mock, retained, links = messages(tenant, users, detached)
    posts = apps.get_model("community", "PostEntity").objects.filter(
        tenant=tenant, post_type="board", support_kind="feedback", author_role="staff")
    feedback = Outbox.objects.filter(kind="feedback", item_id__in=posts.values("pk"))
    require(not feedback.filter(status="processing").exists(), "feedback_processing")
    phases = [
        ("activity", Command._owned_activity_rows(tenant=tenant, user_ids=users)),
        ("tokens", Token.objects.filter(user_id__in=users)),
        ("automatic", Log.objects.filter(pk__in=mock, tenant_id=owner_id(), source_tenant_id=tid)),
        ("feedback", feedback),
        ("payroll", apps.get_model("staffs", "WorkRecord").objects.filter(tenant=tenant)),
        ("ai", Job.objects.filter(tenant_id=str(tid))),
        ("tenant", Tenant.objects.filter(pk=tid)),
        ("staff", User.objects.filter(pk__in=detached)),
    ]
    deleted, modified, proof = census(phases)
    require(deleted[Tenant] == {tid} and deleted[User] == set(users)
            and deleted.get(Log, set()) == set(mock)
            and modified.get(Log, set()) - set(mock) == set(retained), "outside_academy")
    require(not OpsAuditLog.objects.filter(pk__in=modified.get(OpsAuditLog, set())).exclude(
        target_tenant_id=tid).exists(), "foreign_audit")
    for model, pks in modified.items():
        if model not in (OpsAuditLog, Log):
            require(pks.issubset(deleted.get(model, set())), "external_link_" + model._meta.label)
    for model, pks in deleted.items():
        outside = Q()
        for field in model._meta.concrete_fields:
            if field.attname == "tenant_id" and model is not Log:
                outside |= Q(tenant_id__isnull=False) & ~Q(tenant_id=tid)
            if field.name in ("created_at", "updated_at", "date_joined") and field.get_internal_type() == "DateTimeField":
                outside |= Q(**{field.name + "__lt": START}) | Q(**{field.name + "__gt": END})
        if outside:
            require(not model._base_manager.filter(pk__in=pks).filter(outside).exists(),
                    "outside_original_run_" + model._meta.label)
    ids = {"users": users, "jobs": jobs, "retained": retained, "manual": links}
    proof.update({"accounts": len(users), "jobs": len(jobs), "retained": len(retained), "mock": len(mock),
                  "original_acks": acks, "ids_sha256": digest(ids), "history": history(tid, retained, False),
                  "setup_sha256": digest(seal.payload), "models": {m._meta.label: len(pks) for m, pks in deleted.items()},
                  "modified": {m._meta.label: len(pks) for m, pks in modified.items() if pks}})
    return deleted, modified, ids, proof


def runtime_clear(tid, jobs):
    require(tid in SCOPES, "outside_target")
    redis = get_redis_client()
    keys = [key for job in jobs for key in (
        f"tenant:{tid}:job:{job}:status", f"tenant:{tid}:job:{job}:progress", f"job:{job}:status", f"job:{job}:progress",
    )]
    require(redis is not None and redis.ping() and (not keys or not redis.exists(*keys))
            and next(redis.scan_iter(match=f"tenant:{tid}:job:*", count=100), None) is None, "cache_present")
    runtime = Command._non_database_residue(tenant_id=tid, tenant_code=SCOPES[tid][0])
    require(not runtime["processes"] and not runtime["listeners"], "qa_session_active")


def storage():
    client = Command._r2_storage_client()
    bucket = settings.R2_STORAGE_BUCKET
    objects = {}
    for tid in SCOPES:
        for prefix in Command._qa_r2_prefixes(tid):
            for page in client.get_paginator("list_multipart_uploads").paginate(Bucket=bucket, Prefix=prefix):
                require(not page.get("Uploads"), "unfinished_upload")
            for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
                for row in page.get("Contents", []):
                    key = row["Key"]
                    require(tid == 1859 and key.startswith(prefix) and START <= row["LastModified"] <= END
                            and key not in objects and 0 <= row["Size"] <= 9176954, "unexpected_object")
                    objects[key] = (digest([key, row["ETag"], row["Size"], row["LastModified"]]), row["Size"])
    return client, objects
