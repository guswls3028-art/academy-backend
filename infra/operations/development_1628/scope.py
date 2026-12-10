"""Inventory the original synthetic run. Only fingerprints and counts leave development."""

import hashlib
import os
import re
from datetime import datetime

from apps.core.management.commands.setup_ymath_realuse_scenario import (
    Command,
    assert_isolated_runtime,
)
from apps.core.models import OpsAuditLog, Tenant, TenantMembership
from apps.core.services import development_qa_clinic_receipts as routes
from apps.core.services.development_qa_ai_cleanup import TERMINAL
from apps.core.services.development_qa_queue_ack import ACTION as ACK_ACTION
from apps.core.services.development_qa_queue_ack import QUEUES, WORKERS
from apps.domains.messaging.selectors import notification_logs_for_business_tenant
from apps.domains.messaging.views.log_views import _alimtalk_logs_for_business_tenant
from django.apps import apps
from django.conf import settings
from django.db import connection
from django.db.models import Q
from libs.redis.client import get_redis_client

from .census import census
from .admission import digest, require
from .weekly import weekly_proof

TENANT = 1628
CROSS = 1629
User = apps.get_model("core", "User")
Log = apps.get_model("messaging", "NotificationLog")
Box = apps.get_model("messaging", "ScheduledNotification")
Job = apps.get_model("ai_domain", "AIJobModel")
Result = apps.get_model("ai_domain", "AIResultModel")


def isolated():
    require(
        os.environ.get("ACADEMY_RUNTIME_ENV") == "development"
        and os.environ.get("SOLAPI_MOCK", "").lower() == "true"
        and os.environ.get("ACADEMY_DEVELOPMENT_RELEASE_ID") == "sha-d2e551238847517abc79170cf75df919abc27322-run-48491741495-1"
        and os.environ.get("DJANGO_SETTINGS_MODULE") == "apps.api.config.settings.development",
        "development_environment_required",
    )
    assert_isolated_runtime()
    with connection.cursor() as cur:
        cur.execute("SELECT current_database(), current_user")
        require(
            cur.fetchone() == ("academy_api_development", "academy_api_development_app"),
            "unexpected_database_role",
        )
    require(
        settings.R2_STORAGE_BUCKET == "academy-development-artifacts"
        and os.environ.get("REDIS_HOST") == "127.0.0.1"
        and os.environ.get("REDIS_PORT", "6379") == "6379"
        and os.environ.get("REDIS_DB", "0") == "0",
        "external_resource_scope",
    )


def external_empty(tid, job_ids):
    require(tid in (TENANT, CROSS), "outside_case")
    redis = get_redis_client()
    keys = [
        key
        for uid in job_ids
        for key in (
            f"tenant:{tid}:job:{uid}:status",
            f"tenant:{tid}:job:{uid}:progress",
            f"job:{uid}:status",
            f"job:{uid}:progress",
        )
    ]
    require(redis is not None, "isolated_redis_unavailable")
    require(not keys or not redis.exists(*keys), "reviewed_job_cache_present")
    require(
        next(redis.scan_iter(match=f"tenant:{tid}:job:*", count=100), None) is None,
        "tenant_job_cache_present",
    )
    client = Command._r2_storage_client()
    for prefix in Command._qa_r2_prefixes(tid):
        for op, field in (("list_objects_v2", "Contents"), ("list_multipart_uploads", "Uploads")):
            for page in client.get_paginator(op).paginate(Bucket=settings.R2_STORAGE_BUCKET, Prefix=prefix):
                require(not page.get(field), "isolated_storage_requires_separate_review")


def retained_history(case, owner, ids, *, retired=False):
    rows = list(Log.objects.filter(pk__in=ids).order_by("pk"))
    require(
        len(rows) == 23 and digest([r.pk for r in rows]) == case["retained_ids_sha256"],
        "retained_id_mismatch",
    )
    fields = sorted(
        f.attname
        for f in Log._meta.concrete_fields
        if f.attname not in {"source_tenant_id", "retired_source_tenant_id"}
    )
    hashes = [(r.pk, digest({field: getattr(r, field) for field in fields})) for r in rows]
    require(digest(hashes) == case["retained_content_sha256"], "receipt_content_changed")
    for r in rows:
        require(
            r.tenant_id == owner
            and r.status == "sent"
            and r.success
            and r.source_tenant_id == (None if retired else TENANT)
            and r.retired_source_tenant_id == (TENANT if retired else None),
            "receipt_attribution_changed",
        )
    require(
        not notification_logs_for_business_tenant(owner).filter(pk__in=ids).exists()
        and not _alimtalk_logs_for_business_tenant(owner).filter(pk__in=ids).exists(),
        "new_common_staff_access",
    )


def receipt_sets(case, tenant, retired_users):
    owner = int(settings.OWNER_TENANT_ID)
    require(owner not in (TENANT, CROSS), "invalid_sender")
    origins = ["clinic." + s for s in routes.TRIGGERS]
    common = Log.objects.filter(source_tenant=tenant).exclude(tenant=tenant)
    automatic = list(common.filter(origin_type__in=origins).order_by("pk"))
    require(
        bool(automatic) and digest([r.pk for r in automatic]) == case["automatic_receipt_ids_sha256"],
        "automatic_receipt_set_changed",
    )
    boxes = []
    for r in automatic:
        box = Box.objects.get(tenant=tenant, business_idempotency_key=r.business_idempotency_key)
        p = box.payload
        require(
            r.tenant_id == owner == p.get("tenant_id")
            and p.get("source_tenant_id") == TENANT
            and r.status == box.status == "sent"
            and r.success
            and re.fullmatch(r"mock-[0-9a-f]{12}", r.provider_message_id or "")
            and r.origin_id == box.origin_id == p.get("origin_id")
            and r.origin_type == box.origin_type == p.get("origin_type")
            and r.target_type == p.get("target_type")
            and r.target_id == str(p.get("target_id"))
            and r.recipient_fingerprint == box.recipient_fingerprint
            and routes.verified_route(box, r, retired_staff_ids={str(pk) for pk in retired_users}),
            "mock_receipt_provenance_failed",
        )
        boxes.append(box.pk)
    require(digest(sorted(boxes)) == case["automatic_outbox_ids_sha256"], "automatic_outbox_set_changed")
    kept = sorted(common.exclude(origin_type__in=origins).values_list("pk", flat=True))
    retained_history(case, owner, kept)
    previews = apps.get_model("messaging", "NotificationPreviewToken").objects.filter(
        tenant=tenant, notification_type="withdrawal_complete", used_at__isnull=False, batch_id__isnull=False
    )
    pairs = []
    for r in common.filter(pk__in=kept, notification_type="withdrawal_complete").order_by("pk"):
        box = Box.objects.get(tenant=tenant, business_idempotency_key=r.business_idempotency_key)
        matches = [
            p.pk
            for p in previews
            if p.payload.get("confirmation", {}).get("outbox_ids") == [box.pk]
            and box.payload.get("occurrence_key") == f"batch_{p.batch_id}"
        ]
        require(len(matches) == 1, "manual_confirmation_mismatch")
        pairs.append(
            {
                "receiptId": r.pk,
                "outboxId": box.pk,
                "confirmationId": matches[0],
                "singletonOutboxAndBatchMatched": True,
            }
        )
    require(
        len(pairs) == 2 and digest(pairs) == case["withdrawal_confirmations_sha256"],
        "manual_approval_changed",
    )
    return [r.pk for r in automatic], kept, owner, pairs


def account_ids(case, tenant, start, end):
    direct = list(User.objects.filter(tenant=tenant).values_list("pk", flat=True))
    memberships = TenantMembership.objects.filter(tenant=tenant)
    detached = list(
        memberships.filter(
            is_active=False,
            role__in=("teacher", "staff"),
            user__tenant__isnull=True,
            user__is_active=False,
            user__is_superuser=False,
            user__username__startswith=f"t{TENANT}_",
        ).values_list("user_id", flat=True)
    )
    ids = sorted(direct + detached)
    require(
        len(set(ids)) == len(ids) == 42
        and digest(ids) == case["account_ids_sha256"]
        and memberships.count() == 42
        and not memberships.exclude(user_id__in=ids).exists()
        and not TenantMembership.objects.filter(user_id__in=ids).exclude(tenant=tenant).exists()
        and User.objects.filter(pk__in=ids, is_superuser=False, date_joined__range=(start, end)).count()
        == 42,
        "account_graph_changed",
    )
    return ids, detached


def original_worker_receipts(case, seal, jobs, end):
    expected = {j.job_id: j.job_type for j in jobs if j.job_type in WORKERS}
    # These jobs were consumed by the original image. A receipt from the recovery image cannot prove that delivery.
    rows = OpsAuditLog.objects.filter(
        action=ACK_ACTION,
        result="success",
        payload__tenant_id=TENANT,
        payload__setup_id=seal.pk,
    )
    identities = []
    proven = set()
    for row in rows:
        kind = expected.get(row.summary)
        p = row.payload
        require(
            kind
            and p.get("release") == case["original_backend_release"]
            and seal.created_at <= row.created_at <= end
            and row.summary not in proven
            and WORKERS[kind] == row.actor_username
            and QUEUES[row.actor_username] == p.get("queue")
            and p.get("job_type") == kind
            and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", str(p.get("message_id"))),
            "worker_receipt_mismatch",
        )
        proven.add(row.summary)
        identities.append(
            (row.pk, row.summary, row.actor_username, p["queue"], p["message_id"], p["release"])
        )
    require(
        len(expected) == 6 and proven == set(expected) and len({row[4] for row in identities}) == 6,
        "original_consumer_receipts_incomplete",
    )
    return len(identities), digest(sorted(identities))


def check_dates(deleted, start, end):
    for model, ids in deleted.items():
        fields = {f.name for f in model._meta.concrete_fields if f.get_internal_type() == "DateTimeField"}
        timed = fields & {"created_at", "updated_at", "date_joined"}
        if timed:
            outside = Q()
            for f in sorted(timed):
                outside |= Q(**{f + "__lt": start}) | Q(**{f + "__gt": end})
            require(
                not model._base_manager.filter(pk__in=ids).filter(outside).exists(),
                "outside_original_run_window",
            )


def subject(case):
    require(
        case["tenant"] == TENANT
        and case["cross_tenant"] == CROSS
        and case["source_run"] == 47231040503
        and case["attempt"] == 1
        and case["setup_audit_id"] == 98057
        and case["weekly_outboxes"] == [9757, 9758]
        and case["delete_rows"] == 703
        and case["source_sha"] == "e4039af4eb15e0616e93f146a497f9660b00c952",
        "unrecognized_case",
    )
    start, end = (datetime.fromisoformat(case[key]) for key in ("run_from", "run_to"))
    tenant = Tenant.objects.get(pk=TENANT)
    require(
        re.fullmatch(r"qa-ymath-realuse-fe-47231040503-1-[0-9a-f]{12}", tenant.code)
        and hashlib.sha256(tenant.code.encode()).hexdigest() == case["source_code_sha256"]
        and not Tenant.objects.filter(pk=CROSS).exists(),
        "wrong_academy_identity",
    )
    seal = OpsAuditLog.objects.get(
        action="development.qa.setup",
        result="success",
        payload__tenant_id=TENANT,
        payload__tenant_code=tenant.code,
    )
    require(
        seal.pk == case["setup_audit_id"]
        and seal.target_tenant_id == TENANT
        and start <= seal.created_at <= end
        and seal.actor_username == "frontend-release-runner"
        and seal.payload.get("schema") == "frontend-development-qa/v1"
        and re.fullmatch(r"[0-9a-f]{64}", str(seal.payload.get("owner_sha256"))),
        "original_creation_not_proven",
    )
    users, detached = account_ids(case, tenant, start, end)
    automatic, kept, owner, confirmations = receipt_sets(case, tenant, detached)
    jobs = list(Job.objects.filter(tenant_id=str(TENANT)).order_by("job_id"))
    job_ids = sorted(j.job_id for j in jobs)
    require(
        len(jobs) == 34
        and digest(job_ids) == case["ai_job_ids_sha256"]
        and Result.objects.filter(job__tenant_id=str(TENANT)).count() == 34
        and all(
            j.status in TERMINAL
            and j.completed_at
            and not (j.locked_by or j.locked_at or j.lease_expires_at)
            and seal.created_at <= j.created_at <= end
            and isinstance(j.payload, dict)
            and str(j.payload.get("tenant_id", TENANT)) == str(TENANT)
            for j in jobs
        ),
        "ai_scope_changed",
    )
    ack_count, ack_hash = original_worker_receipts(case, seal, jobs, end)
    week_hash = weekly_proof(tenant, detached, start, end, case["weekly_outboxes"])
    phases = [
        Command._owned_activity_rows(tenant=tenant, user_ids=users),
        apps.get_model("token_blacklist", "OutstandingToken").objects.filter(user_id__in=users),
        Log.objects.filter(pk__in=automatic, tenant_id=owner, source_tenant=tenant),
        apps.get_model("staffs", "WorkRecord").objects.filter(tenant=tenant),
        Job.objects.filter(tenant_id=str(TENANT), job_id__in=job_ids),
    ]
    phases = [(qs.model._meta.label, qs) for qs in phases]
    phases.extend(
        [("tenant", Tenant.objects.filter(pk=TENANT)), ("retired", User.objects.filter(pk__in=detached))]
    )
    deleted, modified, proof = census(phases)
    require(
        all(case[k] == proof[k] for k in ("delete_rows", "delete_ids_sha256", "fk_updates_sha256")),
        "reviewed_delete_or_fk_set_changed",
    )
    check_dates(deleted, start, end)
    require(not (set(kept) & deleted.get(Log, set())), "retained_rows_in_deletion_set")
    require(modified.get(Log, set()).issuperset(kept), "retained_source_attribution_missing")
    require(
        deleted[User] == set(users) and deleted[Tenant] == {TENANT}, "foreign_account_or_tenant_in_closure"
    )
    require(
        ack_count == 6
        and ack_hash == case["worker_ack_ids_sha256"]
        and week_hash == case["weekly_routes_sha256"],
        "original_delivery_evidence_changed",
    )
    ids = {
        "users": users,
        "retained": kept,
        "sender": owner,
        "jobs": job_ids,
        "results": sorted(deleted[Result]),
        "confirmations": confirmations,
        "automatic": automatic,
    }
    require(digest(ids) == case["scope_sha256"], "observed_scope_changed")
    return phases, deleted, modified, ids, proof
