"""Single-use operator procedure for the original 1628 fixture, outside the application image."""

import json
from pathlib import Path
from django.apps import apps
from django.db import connection, transaction

from .admission import digest, require, verify_approval
from .scope import (
    CROSS,
    TENANT,
    Box,
    Job,
    Log,
    OpsAuditLog,
    Result,
    Tenant,
    User,
    external_empty,
    isolated,
    retained_history,
    subject,
)


ACTION = "development.qa.operator1628"


def existing_receipt():
    return OpsAuditLog.objects.get(
        action=ACTION, actor_username="protected-1628-recovery", result="success", payload__original_run=47231040503
    )


def original_keys_absent(by_model):
    for label, keys in by_model.items():
        require(not apps.get_model(label)._base_manager.filter(pk__in=keys).exists(), "original_object_still_present")


def unchanged_neighbours(ids):
    return {
        "users": digest(
            list(
                User._base_manager.exclude(pk__in=ids["users"])
                .order_by("pk")
                .values_list("pk", "tenant_id", "is_active")
            )
        ),
        "tenants": digest(
            list(Tenant.objects.exclude(pk=TENANT).order_by("pk").values_list("pk", "code", "is_active"))
        ),
        "logs": digest(
            list(
                Log.objects.exclude(tenant_id=TENANT)
                .exclude(pk__in=ids["automatic"] + ids["retained"])
                .order_by("pk")
                .values_list("pk", "tenant_id", "source_tenant_id", "retired_source_tenant_id")
            )
        ),
    }


def ensure_absent(case, ids):
    require(
        not Tenant.objects.filter(pk__in=(TENANT, CROSS)).exists()
        and not User.objects.filter(pk__in=ids["users"]).exists()
        and not User.objects.filter(tenant_id__in=(TENANT, CROSS)).exists()
        and not Box.objects.filter(tenant_id__in=(TENANT, CROSS)).exists()
        and not Job.objects.filter(tenant_id__in=(str(TENANT), str(CROSS))).exists()
        and not Result.objects.filter(pk__in=ids["results"]).exists()
        and not Log.objects.filter(pk__in=ids["automatic"]).exists(),
        "target_readback_not_zero",
    )
    retained_history(case, ids["sender"], ids["retained"], retired=True)


def bind_plan(binding, case, ids, proof):
    return digest({"case": case, "controller": binding, "original_scope": ids, "census": proof})


def execute(action, binding, case, plan_id, document_id, review):
    isolated()
    require(action in ("Plan", "Apply", "Inspect"), "invalid_operator_stage")
    if action == "Inspect":
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            receipt = existing_receipt().payload
            require(
                receipt["plan"] == plan_id and receipt["binding"] == binding and receipt["document"] == document_id,
                "receipt_for_different_plan",
            )
            original_keys_absent(receipt["deleted_keys"])
            ensure_absent(case, receipt["ids"])
            external_empty(TENANT, receipt["ids"]["jobs"])
            external_empty(CROSS, [])
            return {
                "stage": action,
                "plan": plan_id,
                "review": receipt["review"],
                "deleted": receipt["deleted"],
                "primary": 0,
                "cross": 0,
                "retained": 23,
                "common_visible": 0,
            }

    if action == "Apply":
        verify_approval(review, binding["controller_source"], plan_id, document_id)
    with transaction.atomic():
        with connection.cursor() as cur:
            if action == "Plan":
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute("SET LOCAL statement_timeout = '35s'")
            if action == "Apply":
                cur.execute("SELECT pg_try_advisory_xact_lock(472310405,1628)")
                require(cur.fetchone()[0], "operator_recovery_in_progress")
                if not Tenant.objects.filter(pk=TENANT).exists():
                    receipt = existing_receipt().payload
                    require(
                        receipt["plan"] == plan_id
                        and receipt["binding"] == binding
                        and receipt["review"] == int(review)
                        and receipt["document"] == document_id,
                        "absent_without_matching_operator_receipt",
                    )
                    original_keys_absent(receipt["deleted_keys"])
                    ensure_absent(case, receipt["ids"])
                    external_empty(TENANT, receipt["ids"]["jobs"])
                    external_empty(CROSS, [])
                    return {"stage": action, "plan": plan_id, "already_committed": True}
        require(not OpsAuditLog.objects.filter(action=ACTION).exists(), "operator_receipt_already_present")
        phases, deleted, modified, ids, proof = subject(case)
        external_empty(TENANT, ids["jobs"])
        external_empty(CROSS, [])
        actual_plan = bind_plan(binding, case, ids, proof)
        if action == "Plan":
            return {
                "stage": action,
                "plan": actual_plan,
                "source": binding["controller_source"],
                "api": binding["api_digest"],
                "original_run": 47231040503,
                "target": TENANT,
                "delete_rows": proof["delete_rows"],
                "retained": 23,
                "unattempted_weekly": 2,
                "automatic_mock": 23,
                "original_users": 42,
                "terminal_jobs": 34,
                "cross": 0,
            }
        require(actual_plan == plan_id, "plan_changed_since_review")
        # Lock the reviewed database closure in a fixed order before taking the final census.
        # Unknown rows, changed field-update targets and contention abort the transaction.
        tables = sorted({model._meta.db_table for model in set(deleted) | set(modified)})
        with connection.cursor() as cur:
            names = ", ".join(connection.ops.quote_name(table) for table in tables)
            cur.execute("LOCK TABLE " + names + " IN SHARE ROW EXCLUSIVE MODE NOWAIT")
        phases, deleted, modified, ids, proof = subject(case)
        require(bind_plan(binding, case, ids, proof) == plan_id, "locked_census_changed")
        before = unchanged_neighbours(ids)
        removed = {}
        for _phase, qs in phases:
            _, counts = qs.delete()
            for label, count in counts.items():
                if count:
                    removed[label] = removed.get(label, 0) + count
        require(
            removed == {model._meta.label: len(pks) for model, pks in deleted.items()}, "actual_deletion_count_changed"
        )
        deleted_keys = {model._meta.label: sorted(str(pk) for pk in pks) for model, pks in deleted.items()}
        original_keys_absent(deleted_keys)
        ensure_absent(case, ids)
        require(unchanged_neighbours(ids) == before, "unrelated_scope_changed")
        external_empty(TENANT, ids["jobs"])
        external_empty(CROSS, [])
        OpsAuditLog.objects.create(
            action=ACTION,
            actor_username="protected-1628-recovery",
            result="success",
            summary="Original isolated development fixture recovery",
            payload={
                "original_run": 47231040503,
                "plan": plan_id,
                "review": int(review),
                "document": document_id,
                "binding": binding,
                "ids": ids,
                "weekly_outboxes": case.get("weekly_outboxes"),
                "weekly_routes_sha256": case.get("weekly_routes_sha256"),
                "observation_sha256": case.get("plan_sha256"),
                "deleted_keys": deleted_keys,
                "deleted": sum(removed.values()),
            },
        )
    return {"stage": action, "plan": plan_id, "deleted": sum(removed.values()), "retained": 23, "common_visible": 0}


if __name__ == "__main__":
    import os

    root = Path(__file__).parent
    try:
        output = execute(
            os.environ["OP_STAGE"],
            json.loads((root / "binding.json").read_text()),
            json.loads((root / "case.json").read_text()),
            os.environ.get("OP_PLAN", ""),
            os.environ.get("OP_DOCUMENT", ""),
            os.environ.get("OP_REVIEW", ""),
        )
        print("OPERATOR_1628 " + json.dumps(output, sort_keys=True))
    except Exception as exc:
        from .admission import RecoveryError

        print("OPERATOR_1628_ERROR " + (str(exc) if isinstance(exc, RecoveryError) else type(exc).__name__))
        raise SystemExit(1) from None
