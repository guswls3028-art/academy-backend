"""Prepare a local review specification from the sealed 1662 census and two supplied inventories."""

import argparse
import json
from pathlib import Path

from . import review_evidence
from .storage_comparison import compare


def prepare(plan_raw, readback_raw, original_rows, observed_rows):
    plan = review_evidence.load_plan(plan_raw)
    evidence = review_evidence.verify(plan_raw, readback_raw)
    storage = plan["r2"]
    counts = compare(storage, original_rows, observed_rows)
    present = counts["present_in_supplied_list"]
    missing = counts["missing_from_supplied_list"]
    list_state = "partial"
    if missing == 0:
        list_state = "complete"
    elif present == 0:
        list_state = "empty"
    # Use the same sorted, ASCII-escaped tuple encoding as the original R2 census.
    observed_bytes = json.dumps(sorted(observed_rows), sort_keys=True, separators=(",", ":")).encode()

    models = plan["per_model_counts"]
    work = plan["external_work"]
    keep = plan["keep"]
    if (models["ai_domain.AIJobModel"] != work["terminal_jobs"]
            or models["ai_domain.AIResultModel"] != work["results"]
            or models["core.User"] != evidence["accounts"]
            or models["messaging.ManualSendRequest"] != evidence["manual_schedules"]
            or models["messaging.NotificationPreviewToken"] < evidence["withdrawal_confirmations"]
            or plan["fk_impact_by_model"]["messaging.NotificationLog"] != evidence["common_receipts"]):
        raise review_evidence.EvidenceMismatch("projected_scope")

    spec = {
        "schema": 1,
        "purpose": "expected_effects_for_review",
        "case": {key: plan[key] for key in review_evidence.CASE},
        "source": {"plan_sha256": evidence["plan_sha256"], "historical_census_sha256": evidence["readback_sha256"]},
        "database_projection": {
            **plan["database"],
            "delete_rows_by_model": models,
            "fk_impact_by_model": plan["fk_impact_by_model"],
            "accounts_in_delete_rows": {**plan["accounts"], "total": evidence["accounts"],
                                        "ids_sha256": evidence["account_ids_sha256"]},
            "ai_in_delete_rows": {"terminal_jobs": work["terminal_jobs"], "results": work["results"],
                                  "job_ids_sha256": work["job_ids_sha256"]},
        },
        "storage": {
            "original": storage,
            "proposed_scope": "only_original_objects_still_matching_key_etag_and_size",
            "supplied_list_state": list_state,
            "present_in_supplied_list": present,
            "missing_from_supplied_list": missing,
            "present_bytes": sum(row[2] for row in observed_rows),
            "present_key_etag_size_sha256": review_evidence.digest(observed_bytes),
        },
        "external_cache": {
            "proposed_scope": "only_still_present_recognized_keys_of_exact_reviewed_ai_jobs",
            "job_ids_sha256": work["job_ids_sha256"],
            "recognized_at_census": work["originally_observed_ai_keys"],
            "unknown_at_census": work["unknown_keys"],
            "shared_weekly_progress_expiry_only": work["shared_weekly_progress_expiry_only"],
        },
        "preserve": {
            "common_terminal_receipts": evidence["common_receipts"],
            "common_receipt_ids_sha256": keep["common_receipt_ids_sha256"],
            "receipt_content_excluding_attribution_sha256": keep["public_receipt_content_sha256"],
            "receipt_source_before": {"source_tenant_id": plan["primary"], "retired_source_tenant_id": None},
            "receipt_source_after": {"source_tenant_id": None, "retired_source_tenant_id": plan["primary"]},
            "common_staff_visible": evidence["staff_visible"],
            "common_alimtalk_visible": evidence["alimtalk_visible"],
            "archived_source_links": {
                "manual_schedules": evidence["manual_schedules"],
                "withdrawal_confirmations": evidence["withdrawal_confirmations"],
                "withdrawal_relationships_sha256": keep["withdrawal_relationships_sha256"],
                "all_original_links_sha256": evidence["links_sha256"],
            },
        },
        "required_sequence": [
            {"stage": "storage_writer_quiescence", "requirements": [
                "Establish that tenant API, worker and queued writes remain quiescent through independent readback.",
                "Establish that no in-flight write, outstanding PUT or part URL, or reissuance can modify the reviewed objects.",
            ]},
            {"stage": "storage_inventory", "requirements": [
                "Enumerate every page of the exact primary and cross-tenant prefixes and all open multipart uploads.",
                "Reconcile the current list with the sealed original. Stop on new keys or changed ETags or sizes.",
                "Limit the proposed effect to matching objects still present. Preserve every other key.",
            ]},
            {"stage": "external_cache", "requirements": [
                "Reconcile exact recognized keys with the reviewed terminal job identities and current ownership.",
                "Allow natural expiration. Preserve shared weekly progress keys for expiry and leave unrelated keys untouched.",
            ]},
            {"stage": "database_transaction", "requirements": [
                "Repeat the model, row identity and FK projection in the same transaction as the proposed change.",
                "Compare the 58 common receipts before and after the attribution change within that transaction.",
                "Require equal identities, owner, content and staff visibility, correct source attribution, and the archived manual links.",
                "Roll back the entire transaction on any difference from the reviewed effects.",
            ]},
            {"stage": "independent_post_state", "requirements": [
                "Independently read back the original host and both tenant scopes after all preceding stages.",
                "Verify the required zero counts, retained shared receipts, attribution, visibility and archived manual links.",
                "Confirm that shared keys were left to their own expiry.",
            ]},
        ],
        "required_readback": plan["required_readback"],
    }
    return {"specification": spec, "specification_sha256": review_evidence.digest(review_evidence.canonical(spec))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("plan", "readback", "original-list", "observed-list"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = prepare(args.plan.read_bytes(), args.readback.read_bytes(),
                         json.loads(args.original_list.read_bytes()), json.loads(args.observed_list.read_bytes()))
    except review_evidence.EvidenceMismatch as exc:
        result = {"result": "mismatch", "reason": str(exc)}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        result = {"result": "mismatch", "reason": "invalid_input"}
    print(json.dumps(result, sort_keys=True))
    return int("specification" not in result)


if __name__ == "__main__":
    raise SystemExit(main())
