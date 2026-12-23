"""Protected, single-incident recovery. Never issue or adopt a runner capability."""

from collections import defaultdict

from django.apps import apps
from django.db import connection, transaction
from django.db.models.signals import post_delete

from .admission import digest, require, validate_request, verify_approval
from .scope import (
    RELEASE, SCOPES, SOURCE, Box, Command, Job, Log, OpsAuditLog, Tenant, TenantMembership, Token, User,
    delivery_cache_clear, history, inventory, isolated, preservation, preserved_audits, runtime_clear,
    setup_record, storage,
)

ACTION = "development.qa.operator1859"
ACTOR = "protected-1859-recovery"
RUN = 51312132544
EXPECTED_ROWS = 878


def checked_storage(case):
    client, objects = storage()
    observed = {row[0] for row in objects.values()}
    approved = set(case["objects"])
    # A previous attempt can have removed a subset before the database committed.
    require(len(observed) == len(objects) and len(approved) == len(case["objects"]) == 86
            and observed.issubset(approved), "storage_identity_changed")
    if observed == approved:
        require(sum(row[1] for row in objects.values()) == case["bytes"] == 9176954, "wrong_storage_size")
    return client, list(objects)


def remove_files(case):
    client, keys = checked_storage(case)
    if keys:
        result = client.delete_objects(Bucket="academy-development-artifacts",
                                       Delete={"Objects": [{"Key": k} for k in keys]})
        require(not result.get("Errors"), "storage_cleanup_incomplete")
    require(not checked_storage(case)[1], "storage_remaining")


def targets(case):
    tables, keys, identities = set(), {}, {}
    for tid in SCOPES:
        deleted, modified, ids, proof = inventory(tid)
        require(proof == case["database"][str(tid)], "census_changed")
        runtime_clear(tid, ids["jobs"])
        tables.update(set(deleted) | set(modified))
        for model, pks in deleted.items():
            target = keys.setdefault(model._meta.label, set())
            require(target.isdisjoint(pks), "overlapping_targets")
            target.update(pks)
        identities[str(tid)] = {**ids, "preservation": preservation(tid, modified, ids)}
    return tables, {label: sorted(map(str, pks)) for label, pks in keys.items()}, identities


def neighbours(identities):
    # No names, phone numbers, bodies or other academies' row data leave this invocation.
    users = [pk for group in identities.values() for pk in group["users"]]
    return digest([
        list(Tenant.objects.exclude(pk__in=SCOPES).order_by("pk").values_list("pk", "is_active")),
        list(User._base_manager.exclude(pk__in=users).order_by("pk").values_list("pk", "tenant_id", "is_active")),
        list(Log.objects.exclude(source_tenant_id__in=SCOPES).exclude(retired_source_tenant_id__in=SCOPES)
             .order_by("pk").values_list("pk", "tenant_id", "source_tenant_id", "retired_source_tenant_id")),
    ])


def check_database(case, keys, identities):
    require(len(identities) == 2 and not Tenant.objects.filter(pk__in=SCOPES).exists()
            and not Tenant.objects.filter(code__in=[value[0] for value in SCOPES.values()]).exists()
            and not User.objects.filter(tenant_id__in=SCOPES).exists()
            and not Job.objects.filter(tenant_id__in=[str(t) for t in SCOPES]).exists()
            and not Box.objects.filter(tenant_id__in=SCOPES).exists()
            and not Log.objects.filter(source_tenant_id__in=SCOPES).exists(), "remaining_scenario")
    for label, pks in keys.items():
        require(not apps.get_model(label)._base_manager.filter(pk__in=pks).exists(), "original_key_remains")
    for tid in SCOPES:
        proof = case["database"][str(tid)]
        ids = dict(identities[str(tid)])
        expected = ids.pop("preservation")
        require(preserved_audits(expected["audits"], tid, ids["users"], retired=True) == expected["after"],
                "preserved_audit_changed")
        delivery_cache_clear(expected["messages"])
        require(digest(ids) == proof["ids_sha256"]
                and digest(setup_record(tid, True).payload) == proof["setup_sha256"]
                and not TenantMembership.objects.filter(user_id__in=ids["users"]).exists()
                and not Token.objects.filter(user_id__in=ids["users"]).exists()
                and history(tid, ids["retained"], True) == proof["history"], "retention_changed")
        runtime_clear(tid, ids["jobs"])


def check_zero(case, keys, identities):
    check_database(case, keys, identities)
    require(not checked_storage(case)[1], "storage_not_empty")


def reviewed_exam_link(keys):
    # Django skips pre/post_delete for its implicit many-to-many tables.
    through = apps.get_model("exams.Exam").sessions.through
    label = through._meta.label
    link_ids = keys.get(label, [])
    require(through._meta.auto_created and len(link_ids) == 1, "unexpected_exam_link_count")
    links = through._base_manager.filter(pk__in=link_ids)
    require(links.filter(exam_id__in=keys["exams.Exam"], exam__tenant_id=1859,
                         session_id__in=keys["lectures.Session"], session__lecture__tenant_id=1859).exists(),
            "foreign_exam_link")
    return label, links


def remove_rows(keys, identities):
    seen = defaultdict(set)
    link_label, links = reviewed_exam_link(keys)

    def observe(sender, instance, **kwargs):
        label = sender._meta.label
        require(str(instance.pk) in keys.get(label, ()), "unexpected_cascade")
        seen[label].add(str(instance.pk))

    # The normal development deletion path still enforces the route, payroll, manual and staff checks.
    post_delete.connect(observe, weak=False)
    try:
        for tid, (code, _) in SCOPES.items():
            tenant = Tenant.objects.select_for_update().get(pk=tid, code=code)
            Job.objects.filter(tenant_id=str(tid), job_id__in=identities[str(tid)]["jobs"]).delete()
            Command._delete_scenario_tenant(tenant)
    finally:
        post_delete.disconnect(observe)
    require(not links.exists(), "exam_link_remaining")
    seen[link_label].update(keys[link_label])
    require({k: sorted(v) for k, v in seen.items()} == keys, "deleted_keys_changed")


def plan_for(binding, case, keys, identities):
    return digest({"binding": binding, "case": case, "keys": keys, "identities": identities})


def execute(action, binding, case, plan_id, document_id, review):
    validate_request(action, plan_id, document_id, review)
    require(case["frontend_run"] == RUN and case["attempt"] == 1
            and case["original_backend_release"] == SOURCE and binding["release"] == RELEASE
            and binding["original_host"] == case["original_host"] != binding["host"], "wrong_incident")
    writing = action == "Apply"
    if writing:
        verify_approval(review, binding["controller_source"], plan_id, document_id)
    with transaction.atomic():
        with connection.cursor() as cur:
            if not writing:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute("SET LOCAL statement_timeout = '30s'")
            if writing:
                cur.execute("SELECT pg_try_advisory_xact_lock(513121325,1859)")
                require(cur.fetchone()[0], "recovery_in_progress")
                for code, _ in SCOPES.values():
                    Command._lock_tenant_code(code)
        isolated()
        completed = OpsAuditLog.objects.filter(action=ACTION)
        if completed.exists():
            receipt = completed.get(actor_username=ACTOR, result="success").payload
            keys, ids = receipt["keys"], receipt["identities"]
            require(receipt["document"] == document_id and receipt["binding"] == binding
                    and receipt["plan"] == plan_id == plan_for(binding, case, keys, ids)
                    and (not writing or int(review) == receipt["review"]), "different_authorization")
            check_zero(case, keys, ids)
            return {"stage": action, "plan": plan_id, "review": receipt["review"], "deleted": EXPECTED_ROWS,
                    "tenants": 0, "users": 0, "tokens": 0, "jobs": 0, "results": 0, "cache": 0, "files": 0,
                    "processes": 0, "listeners": 0, "retained": 25, "common_visible": 0}
        require(action != "Inspect", "no_completed_receipt")
        tables, keys, ids = targets(case)
        plan = plan_for(binding, case, keys, ids)
        planned = sum(len(pks) for pks in keys.values())
        require(planned == EXPECTED_ROWS, "wrong_count")
        reviewed_exam_link(keys)
        if not writing:
            return {"stage": action, "plan": plan, "run": RUN, "targets": list(SCOPES),
                    "delete_rows": planned, "users": 48, "jobs": 45, "retained": 25,
                    "mock_delivery": 34, "remaining_files": len(checked_storage(case)[1])}
        require(plan == plan_id, "wrong_plan")
        with connection.cursor() as cur:
            names = sorted({connection.ops.quote_name(m._meta.db_table) for m in tables})
            cur.execute("LOCK TABLE " + ", ".join(names) + " IN SHARE ROW EXCLUSIVE MODE NOWAIT")
        locked, keys, ids = targets(case)
        require(locked == tables and plan_for(binding, case, keys, ids) == plan_id, "changed_under_lock")
        before = neighbours(ids)
        checked_storage(case)
        remove_rows(keys, ids)
        require(neighbours(ids) == before, "unrelated_change")
        check_database(case, keys, ids)
        OpsAuditLog.objects.create(action=ACTION, actor_username=ACTOR, result="success",
                                   summary="Reviewed development recovery 51312132544/1",
                                   payload={"plan": plan, "document": document_id, "binding": binding,
                                            "review": int(review), "keys": keys, "identities": ids})
        # Resolve deferred database errors while the original files are still intact.
        with connection.cursor() as cur:
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
        remove_files(case)
        check_zero(case, keys, ids)
        return {"stage": action, "plan": plan, "deleted": planned, "retained": 25, "files": 0}
