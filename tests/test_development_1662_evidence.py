"""Check the historical census using synthetic identities and offline source artifacts."""

import copy
import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from infra.operations.development_1662 import review_evidence as review


def fixture():
    marker = "private-fixture-content"
    fingerprint = "a" * 64
    public = list(range(10001, 10059))
    public_digest = review.digest(review.canonical(public))
    links = {
        "common_terminal_receipt_ids": public,
        "manual_schedule": [{"receipt_id": 30001, "issuer_id": 40001, "scope": "parent",
                             "outbox_ids": [50001], "request_fingerprint": fingerprint}],
        "withdrawal_confirmations": [
            {"preview_record_id": 60000 + n, "outbox_id": 70000 + n, "terminal_receipt_id": pk}
            for n, pk in enumerate(public[:2])
        ],
    }
    plan = {
        **review.CASE, "census_receipt": "synthetic-census", "accounts": {"direct": 36, "detached": 8},
        "account_ids_sha256": fingerprint,
        "r2": {"objects": 78, "bytes": 6271251, "key_etag_size_sha256": fingerprint, "multipart": 0},
        "database": {"delete_rows": 805, "delete_ids_sha256": fingerprint, "fk_updates_sha256": fingerprint},
        "per_model_counts": {"synthetic.Rows": 805}, "fk_impact_by_model": {"synthetic.ForeignKey": 3},
        "external_work": {"terminal_jobs": 39, "results": 39, "job_ids_sha256": fingerprint,
                          "originally_observed_ai_keys": 57, "unknown_keys": 0, "shared_weekly_progress_expiry_only": 2},
        "keep": {"common_receipt_ids_sha256": public_digest, "public_receipt_content_sha256": fingerprint,
                 "withdrawal_relationships_sha256": fingerprint, "common_view_visibility": 0, "original_links": links},
        "synthetic_action_match": {
            "manual_schedule_e2e": [{"actor_of_original_tenant": True, "cancelled": True, "exactly_one": True,
                                     "parent": True, "request_producer": True, "scheduled_delta_hours": [168.0]}],
            "withdrawal_e2e": [{"batch_outbox_exact": True, "confirmed_by_account_field": False,
                                "fixture_student_label": True, "mock_sent": True, "source_and_parent_target": True}] * 2,
        },
    }
    records = [
        {"original_run": plan["original_run"], "host": plan["original_host"], "tenant": 1662, "seal": plan["setup_receipt"],
         "cross_tenant_absent": True, "output": "counts_and_fingerprints_only",
         "direct_users": 36, "detached": 8, "users_sha256": fingerprint, "original_accounts_total": 44,
         "memberships": 44, "foreign_memberships": 0, "privileged_users": 0,
         "objects": 78, "storage_bytes": 6271251, "objects_sha256": fingerprint,
         "objects_after_run": 0, "objects_before_run": 0, "postrun_outboxes": 0, "postrun_receipts": 0,
         "foreign_receipt_tenants": 0, "common_source_receipts": 58, "confirmed_withdrawal_previews": 2,
         "withdrawal_receipts": 2, "users_outside_window": 5, "inspected_at": marker},
        {"user_graph": {"created_before_workflow": 0, "created_after_workflow": 0, "created_before_tenant": 0,
                        "before_setup_receipt": 5, "before_setup_receipt_detached": 0}},
        {"read_only_projection": plan["database"].copy(), "delete_counts": plan["per_model_counts"].copy(),
         "fk_update_counts": plan["fk_impact_by_model"].copy(), "outside_run_timestamps": {},
         "other_tenants_in_delete_set": {}, "common_receipts_in_delete_set": 0, "common_receipt_total_to_preserve": 58},
        {"scope_verification": {"multipart_uploads": 0, "cross_storage_objects": 0, "ai_completed": 39, "ai_results": 39,
         "job_ids_sha256": fingerprint, "recognized_redis_keys": 57, "unknown_redis_keys": 0,
         "weekly_message_progress": 2, "weekly_message_locks": 0, "fk_scope": {"unrelated_audits": 0},
         "common_receipts": 58, "unsettled_receipts": 0, "common_staff_visible": 0, "common_alimtalk_visible": 0,
         "all_receipt_content_sha256": fingerprint, "all_receipt_ids_sha256": public_digest,
         "confirmed_relationships_sha256": fingerprint, "linked_manual_confirmations": 2,
         "manual_receipt_count": 1, "manual_receipt_owned": True}},
        {"case_links": copy.deepcopy(links)},
        {"tenant": 1662, "seal_id": plan["setup_receipt"], "cross_present": False, "users": 36,
         "runtime": {"listeners": 0, "processes": 0, "r2_objects": 78}},
    ]
    return plan, records


def transcript(records, header="synthetic-census Success"):
    return ("\r\n".join([header] + ["REVIEW_CENSUS " + json.dumps(row) for row in records]) + "\r\n").encode()


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.plan, self.records = fixture()
        self.raw = review.canonical(self.plan)
        self.transcript = transcript(self.records)
        self.enterContext(patch.object(review, "PLAN_SHA256", review.digest(self.raw)))
        self.enterContext(patch.object(review, "READBACK_SHA256", review.digest(self.transcript)))

    def cli(self, plan, readback):
        stream = io.StringIO()
        with patch("sys.argv", ["review", "--plan", "plan", "--readback", "readback"]), \
                patch.object(review.Path, "read_bytes", side_effect=[plan, readback]), redirect_stdout(stream):
            code = review.main()
        return code, json.loads(stream.getvalue())

    def test_valid_pair_returns_only_counts_and_fingerprints(self):
        code, result = self.cli(self.raw, self.transcript)
        self.assertEqual(code, 0)
        self.assertEqual(result.pop("result"), "historical_evidence_matched")
        self.assertEqual([result[k] for k in ("accounts", "objects", "delete_rows", "ai_jobs", "ai_results",
                                              "common_receipts", "withdrawal_confirmations", "manual_schedules")],
                         [44, 78, 805, 39, 39, 58, 2, 1])
        for key, value in result.items():
            if key.endswith("_sha256"):
                self.assertRegex(value, r"^[a-f0-9]{64}$")
            else:
                self.assertIs(type(value), int)

    def test_raw_plan_and_readback_are_independently_bound(self):
        self.assertEqual(self.cli(self.raw + b" ", self.transcript)[1]["reason"], "plan_fingerprint")
        altered = self.transcript.replace(b"private-fixture-content", b"changed-fixture-content")
        self.assertEqual(self.cli(self.raw, altered)[1]["reason"], "readback_fingerprint")

    def test_wrong_source_is_refused_at_plan_loading(self):
        for key in ("original_run", "original_host", "primary", "cross_absent", "setup_receipt", "backend_api_digest", "frontend_sha"):
            with self.subTest(key=key):
                raw = review.canonical({**self.plan, key: "private-fixture-content"})
                with patch.object(review, "PLAN_SHA256", review.digest(raw)):
                    self.assertEqual(self.cli(raw, self.transcript)[1]["reason"], "plan_identity")

    def test_wrong_receipt_missing_section_and_invalid_data_do_not_echo_input(self):
        for data in (transcript(self.records, "wrong Success"), transcript(self.records[:-1]),
                     transcript(self.records + self.records[:1]), self.transcript.replace(b'"original_run":', b'"bad":,', 1)):
            code, result = self.cli(self.raw, data)
            self.assertEqual(code, 1)
            self.assertIn(result["reason"], ("readback_envelope", "invalid_input"))
            self.assertEqual(set(result), {"result", "reason"})

    def test_census_drift_fails_even_when_transcript_fingerprint_is_updated(self):
        changes = [
            (0, ["host"]), (0, ["objects_sha256"]), (0, ["privileged_users"]),
            (1, ["user_graph", "created_before_workflow"]), (2, ["read_only_projection", "fk_updates_sha256"]),
            (2, ["delete_counts"]), (2, ["common_receipts_in_delete_set"]),
            (3, ["scope_verification", "ai_results"]), (3, ["scope_verification", "weekly_message_progress"]),
            (3, ["scope_verification", "unknown_redis_keys"]), (3, ["scope_verification", "common_staff_visible"]),
            (3, ["scope_verification", "all_receipt_content_sha256"]), (4, ["case_links", "manual_schedule"]),
            (4, ["case_links", "withdrawal_confirmations"]), (5, ["cross_present"]), (5, ["runtime", "r2_objects"]),
        ]
        for index, path in changes:
            for mode in ("missing", "changed"):
                with self.subTest(field=path[-1], mode=mode):
                    records = copy.deepcopy(self.records)
                    field = records[index]
                    for key in path[:-1]:
                        field = field[key]
                    if mode == "missing":
                        del field[path[-1]]
                    else:
                        field[path[-1]] = "private-fixture-content"
                    raw = transcript(records)
                    with patch.object(review, "READBACK_SHA256", review.digest(raw)):
                        code, result = self.cli(self.raw, raw)
                    self.assertEqual(code, 1)
                    self.assertEqual(set(result), {"result", "reason"})

    def test_census_does_not_imply_a_human_confirmed_withdrawal(self):
        self.plan["synthetic_action_match"]["withdrawal_e2e"][0]["confirmed_by_account_field"] = True
        raw = review.canonical(self.plan)
        with patch.object(review, "PLAN_SHA256", review.digest(raw)):
            self.assertEqual(self.cli(raw, self.transcript)[1]["reason"], "synthetic_actions")

    def test_boolean_is_not_an_account_count(self):
        self.records[0]["privileged_users"] = False
        self.assertEqual(self.cli(self.raw, transcript(self.records))[1]["reason"], "inventory")


if __name__ == "__main__":
    unittest.main()
