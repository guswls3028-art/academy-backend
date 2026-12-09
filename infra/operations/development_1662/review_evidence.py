"""Compare the two historical files for the development academy 1662 review, offline."""

import argparse
import hashlib
import json
from pathlib import Path


PLAN_SHA256 = "00bd0f4ceda00a6497a3bf7ee95e0f34da92c8c16bcaf357f1ece71333704097"
READBACK_SHA256 = "7b341748713e9ae33b408d592b24e4a85e98d85cc62c8a660616517baa88310a"
CASE = {
    "schema": 1, "stage": "review-proposal", "original_run": "48111009694/1",
    "primary": 1662, "cross_absent": 1663, "original_host": "i-0e4c1c879b9d39ecf",
    "setup_receipt": 102252,
    "backend_api_digest": "sha256:7f0c5a245f88665a041a98b31113428cc41643e25baa7d7a7b10b5b1b2b5c01b",
    "frontend_sha": "6d10558218fd4477998e5555b2b5f913c7e9e267",
}


class EvidenceMismatch(ValueError):
    """Only fixed diagnostic codes may leave this module."""


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def check_fields(record, expected, reason):
    if not isinstance(record, dict) or not expected.keys() <= record.keys():
        raise EvidenceMismatch(reason)
    # JSON distinguishes false from 0 and true from 1.
    if canonical({key: record[key] for key in expected}) != canonical(expected):
        raise EvidenceMismatch(reason)


def load_plan(raw: bytes) -> dict:
    if digest(raw) != PLAN_SHA256:
        raise EvidenceMismatch("plan_fingerprint")
    plan = json.loads(raw)
    check_fields(plan, CASE, "plan_identity")
    return plan


def verify(plan_raw: bytes, readback_raw: bytes) -> dict:
    plan = load_plan(plan_raw)
    markers = readback_raw.decode("utf-8-sig").splitlines()
    prefix = "REVIEW_CENSUS "
    if (len(markers) != 7 or markers[0] != plan["census_receipt"] + " Success"
            or any(not line.startswith(prefix) for line in markers[1:])):
        raise EvidenceMismatch("readback_envelope")
    census, graph, db, scoped, records, runtime = [json.loads(line[len(prefix):]) for line in markers[1:]]
    accounts, storage, work, keep = (plan[k] for k in ("accounts", "r2", "external_work", "keep"))
    check_fields(census, {
        "original_run": plan["original_run"], "host": plan["original_host"], "tenant": plan["primary"],
        "seal": plan["setup_receipt"], "cross_tenant_absent": True, "output": "counts_and_fingerprints_only",
        "direct_users": accounts["direct"], "detached": accounts["detached"], "users_sha256": plan["account_ids_sha256"],
        "original_accounts_total": 44, "memberships": 44, "foreign_memberships": 0, "privileged_users": 0,
        "objects": storage["objects"], "storage_bytes": storage["bytes"], "objects_sha256": storage["key_etag_size_sha256"],
        "objects_after_run": 0, "objects_before_run": 0, "postrun_outboxes": 0, "postrun_receipts": 0,
        "foreign_receipt_tenants": 0, "common_source_receipts": 58, "confirmed_withdrawal_previews": 2,
        "withdrawal_receipts": 2,
    }, "inventory")
    check_fields(graph["user_graph"], {
        "created_before_workflow": 0, "created_after_workflow": 0, "created_before_tenant": 0,
        "before_setup_receipt": census["users_outside_window"], "before_setup_receipt_detached": 0,
    }, "account_window")
    check_fields(db, {
        "read_only_projection": plan["database"], "delete_counts": plan["per_model_counts"],
        "fk_update_counts": plan["fk_impact_by_model"], "outside_run_timestamps": {},
        "other_tenants_in_delete_set": {}, "common_receipts_in_delete_set": 0,
        "common_receipt_total_to_preserve": 58,
    }, "database_projection")
    if sum(db["delete_counts"].values()) != plan["database"]["delete_rows"]:
        raise EvidenceMismatch("database_count")
    scope = scoped["scope_verification"]
    check_fields(scope, {
        "multipart_uploads": storage["multipart"], "cross_storage_objects": 0,
        "ai_completed": work["terminal_jobs"], "ai_results": work["results"], "job_ids_sha256": work["job_ids_sha256"],
        "recognized_redis_keys": work["originally_observed_ai_keys"], "unknown_redis_keys": work["unknown_keys"],
        "weekly_message_progress": work["shared_weekly_progress_expiry_only"], "weekly_message_locks": 0,
        "fk_scope": {"unrelated_audits": 0}, "common_receipts": 58, "unsettled_receipts": 0,
        "common_staff_visible": keep["common_view_visibility"], "common_alimtalk_visible": keep["common_view_visibility"],
        "all_receipt_content_sha256": keep["public_receipt_content_sha256"],
        "all_receipt_ids_sha256": keep["common_receipt_ids_sha256"],
        "confirmed_relationships_sha256": keep["withdrawal_relationships_sha256"],
        "linked_manual_confirmations": 2, "manual_receipt_count": 1, "manual_receipt_owned": True,
    }, "external_and_shared_scope")
    links = records["case_links"]
    check_fields(records, {"case_links": keep["original_links"]}, "manual_and_public_links")
    common_ids = links["common_terminal_receipt_ids"]
    if (len(set(common_ids)) != 58 or digest(canonical(common_ids)) != keep["common_receipt_ids_sha256"]
            or len(links["manual_schedule"]) != 1 or len(links["withdrawal_confirmations"]) != 2
            or any(link["terminal_receipt_id"] not in common_ids for link in links["withdrawal_confirmations"])):
        raise EvidenceMismatch("receipt_relationships")
    # The browser action details are sealed in the plan. The census independently supplies their row links.
    actions = plan["synthetic_action_match"]
    check_fields(actions, {
        "manual_schedule_e2e": [{"actor_of_original_tenant": True, "cancelled": True, "exactly_one": True,
                                 "parent": True, "request_producer": True, "scheduled_delta_hours": [168.0]}],
        "withdrawal_e2e": [{"batch_outbox_exact": True, "confirmed_by_account_field": False,
                            "fixture_student_label": True, "mock_sent": True, "source_and_parent_target": True}] * 2,
    }, "synthetic_actions")
    check_fields(runtime, {
        "tenant": plan["primary"], "seal_id": plan["setup_receipt"], "cross_present": False, "users": accounts["direct"],
        "runtime": {"listeners": 0, "processes": 0, "r2_objects": storage["objects"]},
    }, "runtime_scope")
    # Anchor the complete original inspection, including its timestamps and fields not repeated in the plan.
    if digest(readback_raw) != READBACK_SHA256:
        raise EvidenceMismatch("readback_fingerprint")
    return {
        "result": "historical_evidence_matched", "plan_sha256": PLAN_SHA256, "readback_sha256": READBACK_SHA256,
        "accounts": census["original_accounts_total"], "objects": storage["objects"], "object_bytes": storage["bytes"],
        "account_ids_sha256": census["users_sha256"], "objects_sha256": census["objects_sha256"],
        "delete_rows": plan["database"]["delete_rows"], "delete_ids_sha256": plan["database"]["delete_ids_sha256"],
        "fk_updates_sha256": plan["database"]["fk_updates_sha256"], "job_ids_sha256": scope["job_ids_sha256"],
        "ai_jobs": scope["ai_completed"], "ai_results": scope["ai_results"], "recognized_redis_keys": scope["recognized_redis_keys"],
        "unknown_redis_keys": scope["unknown_redis_keys"], "shared_expiry_only_keys": scope["weekly_message_progress"],
        "common_receipts": scope["common_receipts"], "receipt_content_sha256": scope["all_receipt_content_sha256"],
        "staff_visible": scope["common_staff_visible"], "alimtalk_visible": scope["common_alimtalk_visible"],
        "manual_schedules": scope["manual_receipt_count"], "withdrawal_confirmations": scope["linked_manual_confirmations"],
        "links_sha256": digest(canonical(links)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--readback", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = verify(args.plan.read_bytes(), args.readback.read_bytes())
    except EvidenceMismatch as error:
        result = {"result": "mismatch", "reason": str(error)}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        result = {"result": "mismatch", "reason": "invalid_input"}
    print(json.dumps(result, sort_keys=True))
    return int(result["result"] == "mismatch")


if __name__ == "__main__":
    raise SystemExit(main())
