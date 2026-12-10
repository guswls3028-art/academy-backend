"""One reviewed synthetic cohort, executed inside the original isolated API image."""

from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Q

from apps.core.management.commands.setup_ymath_realuse_scenario import Command, assert_isolated_runtime
from apps.core.models import OpsAuditLog, Tenant, TenantMembership
from apps.core.services.development_qa_ai_cleanup import TERMINAL
from apps.core.services.development_qa_queue_ack import require_acks
from apps.core.services.enrollment_notice_development_scenario import owner_id
from libs.redis.client import get_redis_client

from .admission import PLAN, RecoveryError, authorize, digest, require
from .retention import CROSS, CROSS_CODE, PRIMARY, RELEASE, SOURCE_CODE, check_source_state, compare_receipts

if __package__ == "reviewed1662":
    from .census import census
else:
    from infra.operations.development_1596.census import census


START = datetime(2026, 12, 8, 16, 50, 54, tzinfo=timezone.utc)
END = datetime(2026, 12, 8, 18, 22, 14, tzinfo=timezone.utc)
ACTION = "development.qa.operator1662"
User = apps.get_model("core", "User")
Job = apps.get_model("ai_domain", "AIJobModel")
Result = apps.get_model("ai_domain", "AIResultModel")
Log = apps.get_model("messaging", "NotificationLog")
Box = apps.get_model("messaging", "ScheduledNotification")
Token = apps.get_model("token_blacklist", "OutstandingToken")


def isolated():
    require(os.environ.get("ACADEMY_RUNTIME_ENV") == "development"
            and os.environ.get("DJANGO_SETTINGS_MODULE") == "apps.api.config.settings.development"
            and os.environ.get("ACADEMY_DEVELOPMENT_RELEASE_ID") == RELEASE
            and settings.R2_STORAGE_BUCKET == "academy-development-artifacts"
            and os.environ.get("REDIS_HOST") == "127.0.0.1"
            and os.environ.get("REDIS_PORT", "6379") == "6379", "wrong_runtime")
    assert_isolated_runtime()
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_database(),current_user")
        require(cursor.fetchone() == ("academy_api_development", "academy_api_development_app"), "wrong_database")


def original_setup(retired):
    check_source_state("retired" if retired else "attached")
    return OpsAuditLog.objects.get(
        pk=102252, action="development.qa.setup", result="success", actor_username="frontend-release-runner",
        target_tenant_id=None if retired else PRIMARY, payload__tenant_id=PRIMARY, payload__tenant_code=SOURCE_CODE,
        created_at__range=(START, END),
    )


def manual_links(keep, users):
    links = keep["original_links"]
    boxes = Box.objects.filter(tenant_id=PRIMARY)
    manual = apps.get_model("messaging", "ManualSendRequest").objects.get(tenant_id=PRIMARY)
    require(manual.actor_user_id in users and boxes.filter(pk__in=manual.outbox_ids).count() == len(manual.outbox_ids)
            and links["manual_schedule"] == [{
                "receipt_id": manual.pk, "issuer_id": manual.actor_user_id, "outbox_ids": manual.outbox_ids,
                "request_fingerprint": digest([str(manual.request_id)]), "scope": manual.recipient_scope,
            }], "manual_links_changed")
    previews = apps.get_model("messaging", "NotificationPreviewToken").objects.filter(
        tenant_id=PRIMARY, notification_type="withdrawal_complete", used_at__isnull=False, batch_id__isnull=False,
    )
    require(previews.count() == 2, "unexpected_previews")
    for item in links["withdrawal_confirmations"]:
        log = Log.objects.get(pk=item["terminal_receipt_id"], source_tenant_id=PRIMARY,
                              notification_type="withdrawal_complete")
        box = boxes.get(pk=item["outbox_id"], business_idempotency_key=log.business_idempotency_key)
        preview = previews.get(pk=item["preview_record_id"])
        require(preview.payload["confirmation"]["outbox_ids"] == [box.pk]
                and box.payload["occurrence_key"] == f"batch_{preview.batch_id}", "withdrawal_links_changed")


def original_scope(case):
    seal = original_setup(False)
    tenant = Tenant.objects.get(pk=PRIMARY)
    members = TenantMembership.objects.filter(tenant=tenant)
    detached = sorted(members.filter(
        user__tenant__isnull=True, is_active=False, user__is_active=False, user__is_superuser=False,
        role__in=("staff", "teacher"), user__username__startswith="t1662_",
    ).values_list("user_id", flat=True))
    direct = list(User.objects.filter(tenant=tenant).values_list("pk", flat=True))
    users = sorted(set(direct + detached))
    require(len(direct) == 36 and len(detached) == 8 and len(users) == 44
            and digest(users) == case["account_ids_sha256"]
            and sorted(members.values_list("user_id", flat=True)) == users
            and not TenantMembership.objects.filter(user_id__in=users).exclude(tenant=tenant).exists()
            and not User.objects.filter(pk__in=users, is_superuser=True).exists(), "accounts_changed")
    owner = owner_id()
    compare_receipts(case["keep"], owner, retired=False)
    manual_links(case["keep"], users)
    jobs = list(Job.objects.filter(tenant_id=str(PRIMARY)).order_by("job_id"))
    ids = [job.job_id for job in jobs]
    require(len(ids) == 39 and digest(ids) == case["job_ids_sha256"]
            and Result.objects.filter(job__tenant_id=str(PRIMARY)).count() == 39
            and all(job.status in TERMINAL and job.completed_at and job.completed_at <= END and not (
                job.locked_by or job.locked_at or job.lease_expires_at
            ) and isinstance(job.payload, dict) and str(job.payload.get("tenant_id", PRIMARY)) == str(PRIMARY)
                    for job in jobs), "jobs_changed_or_active")
    require_acks(seal, jobs, wait_seconds=0)
    phases = [
        ("activity", Command._owned_activity_rows(tenant=tenant, user_ids=users)),
        ("tokens", Token.objects.filter(user_id__in=users)),
        ("work", apps.get_model("staffs", "WorkRecord").objects.filter(tenant=tenant)),
        ("ai", Job.objects.filter(tenant_id=str(PRIMARY))),
        ("tenant", Tenant.objects.filter(pk=PRIMARY)),
        # Materialize before deleting memberships during the tenant cascade.
        ("staff", User.objects.filter(pk__in=detached)),
    ]
    deleted, modified, projection = census(phases)
    require(projection == case["database"] and deleted[User] == set(users)
            and {m._meta.label: len(pks) for m, pks in deleted.items()} == case["per_model_counts"]
            and {m._meta.label: len(pks) for m, pks in modified.items()} == case["fk_impact_by_model"],
            "original_row_or_fk_scope_changed")
    require(modified[Log] == set(case["keep"]["original_links"]["common_terminal_receipt_ids"])
            and not deleted.get(Log) and not OpsAuditLog.objects.filter(
                pk__in=modified[OpsAuditLog]).exclude(target_tenant_id=PRIMARY).exists(), "unrelated_data")
    for model, pks in deleted.items():
        rows = model._base_manager.filter(pk__in=pks)
        outside = Q()
        for field in model._meta.concrete_fields:
            if field.attname == "tenant_id":
                outside |= Q(tenant_id__isnull=False) & ~Q(tenant_id=PRIMARY)
            if field.name in ("created_at", "updated_at", "date_joined") and field.get_internal_type() == "DateTimeField":
                outside |= Q(**{field.name + "__lt": START}) | Q(**{field.name + "__gt": END})
        if outside:
            require(not rows.filter(outside).exists(), "outside_original_test")
    return phases, deleted, modified, {"users": users, "jobs": ids, "owner": owner}


def check_cross():
    require(not User.objects.filter(tenant_id=CROSS).exists()
            and not Job.objects.filter(tenant_id=str(CROSS)).exists()
            and not Box.objects.filter(tenant_id=CROSS).exists(), "cross_residue")


def inspect_storage(case):
    client = Command._r2_storage_client()
    keys = []
    allowed = set(case["objects"])
    bucket = settings.R2_STORAGE_BUCKET
    for tenant in (PRIMARY, CROSS):
        for prefix in Command._qa_r2_prefixes(tenant):
            for page in client.get_paginator("list_multipart_uploads").paginate(Bucket=bucket, Prefix=prefix):
                require(not page.get("Uploads"), "active_upload")
            for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
                for row in page.get("Contents", []):
                    key = row["Key"]
                    require(tenant == PRIMARY and key.startswith(prefix) and key not in keys
                            and START <= row["LastModified"] <= END
                            and digest([key, row["ETag"], row["Size"]]) in allowed, "unexpected_storage")
                    keys.append(key)
    return client, keys


def cache_keys(ids):
    client = get_redis_client()
    keys = [key for job in ids for key in (
        f"tenant:1662:job:{job}:status", f"tenant:1662:job:{job}:progress", f"job:{job}:status", f"job:{job}:progress",
    )]
    for tenant in (PRIMARY, CROSS):
        for key in client.scan_iter(match=f"tenant:{tenant}:job:*", count=100):
            require((key.decode() if isinstance(key, bytes) else key) in keys, "unknown_cache_key")
    count = client.exists(*keys)
    require(count <= 57, "unexpected_cache_growth")
    return client, keys, count


def remove_external(case, ids):
    client, keys = inspect_storage(case)
    redis, names, _ = cache_keys(ids["jobs"])
    if keys:
        result = client.delete_objects(Bucket=settings.R2_STORAGE_BUCKET,
                                       Delete={"Objects": [{"Key": key} for key in keys]})
        require(not result.get("Errors"), "storage_partial_retry_after_reconciliation")
    require(not inspect_storage(case)[1], "storage_residue")
    redis.delete(*names)
    require(not cache_keys(ids["jobs"])[2], "job_cache_residue")


def check_retired(case, receipt):
    original_setup(True)
    check_cross()
    ids = receipt["ids"]
    require(receipt["plan"] == PLAN and digest(ids["jobs"]) == case["job_ids_sha256"]
            and digest(ids["users"]) == case["account_ids_sha256"] and ids["owner"] == owner_id(), "receipt_mismatch")
    require(not User.objects.filter(Q(pk__in=ids["users"]) | Q(tenant_id=PRIMARY)).exists()
            and not Token.objects.filter(user_id__in=ids["users"]).exists()
            and not TenantMembership.objects.filter(user_id__in=ids["users"]).exists()
            and not Job.objects.filter(tenant_id=str(PRIMARY)).exists()
            and not Box.objects.filter(tenant_id=PRIMARY).exists(), "remaining_target_rows")
    for model, pks in receipt["deleted_keys"].items():
        require(not apps.get_model(model)._base_manager.filter(pk__in=pks).exists(), "remaining_original_key")
    compare_receipts(case["keep"], ids["owner"], retired=True)
    require(not cache_keys(ids["jobs"])[2] and not inspect_storage(case)[1], "external_residue")
    return {"primary": 0, "cross": 0, "accounts": 0, "tokens": 0, "jobs": 0, "objects": 0,
            "cache": 0, "retained": 58, "staff_visible": 0, "alimtalk_visible": 0, "deleted": 805}


def execute(stage, case, review, document):
    require(stage in ("Plan", "Apply", "Inspect"), "invalid_stage")
    writing = stage == "Apply"
    if writing:
        authorize(review, case["source"], document)
    with transaction.atomic():
        with connection.cursor() as cursor:
            if not writing:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cursor.execute("SET LOCAL lock_timeout = '3s'")
            cursor.execute("SET LOCAL statement_timeout = '20s'")
        isolated()
        check_cross()
        for tid, code in ((PRIMARY, SOURCE_CODE), (CROSS, CROSS_CODE)):
            runtime = Command._non_database_residue(tenant_id=tid, tenant_code=code)
            require(not runtime["listeners"] and not runtime["processes"], "qa_runtime_active")
        completed = OpsAuditLog.objects.filter(action=ACTION, actor_username="protected-1662-recovery", result="success")
        if completed.exists():
            receipt = completed.get().payload
            require(receipt["document"] == document, "different_registered_document")
            return check_retired(case, receipt)
        require(stage != "Inspect", "no_commit_receipt")
        _, deleted, modified, ids = original_scope(case)
        if not writing:
            return {"objects": len(inspect_storage(case)[1]), "cache": cache_keys(ids["jobs"])[2],
                    "accounts": 44, "jobs": 39, "delete_rows": 805, "retained": 58, "cross": 0}
        tables = sorted(connection.ops.quote_name(m._meta.db_table) for m in set(deleted) | set(modified))
        with connection.cursor() as cursor:
            cursor.execute("LOCK TABLE " + ", ".join(tables) + " IN SHARE ROW EXCLUSIVE MODE NOWAIT")
        phases, deleted, _, ids = original_scope(case)
        remove_external(case, ids)
        removed = Counter()
        for _, queryset in phases:
            removed.update(queryset.delete()[1])
        require(removed == Counter(case["per_model_counts"]), "unexpected_delete_counts")
        receipt = {
            "plan": PLAN, "document": document, "review": int(review), "ids": ids,
            "deleted_keys": {model._meta.label: sorted(map(str, pks)) for model, pks in deleted.items()},
        }
        result = check_retired(case, receipt)
        OpsAuditLog.objects.create(action=ACTION, actor_username="protected-1662-recovery",
                                   result="success", summary="Reviewed recovery 48111009694/1", payload=receipt)
        return result


def run():
    try:
        case = json.loads((Path(__file__).parent / "case.json").read_text())
        stage = os.environ["OP_STAGE"]
        result = execute(stage, case, os.environ["OP_REVIEW"], os.environ["OP_DOCUMENT"])
        print("RECOVERY_1662 " + json.dumps({"stage": stage, "plan": PLAN, **result}, sort_keys=True))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, RecoveryError) else type(exc).__name__
        print("RECOVERY_1662_ERROR " + reason)
        raise SystemExit(1) from None
