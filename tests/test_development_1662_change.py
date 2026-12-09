import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from infra.operations.development_1662 import prepare_change as change
from infra.operations.development_1662 import review_evidence as review
from tests.test_development_1662_evidence import fixture, transcript


class SubmittedChangeTests(unittest.TestCase):
    def test_submitted_specification_binds_the_original_sources_and_reviewed_effects(self):
        path = Path(__file__).resolve().parents[1] / "infra/operations/development_1662/change-proposal.json"
        packet = json.loads(path.read_bytes())
        spec = packet["specification"]
        self.assertEqual(packet["specification_sha256"], review.digest(review.canonical(spec)))
        self.assertEqual(packet["specification_sha256"], "5fc352f808741a31fe733770f1c6b7fe472630abf9cbc7516ea8f00daf49006c")
        self.assertEqual(spec["source"], {"plan_sha256": review.PLAN_SHA256, "historical_census_sha256": review.READBACK_SHA256})
        self.assertEqual(spec["storage"]["original"]["key_etag_size_sha256"], spec["storage"]["present_key_etag_size_sha256"])


class ChangeSpecificationTests(unittest.TestCase):
    def setUp(self):
        self.plan, records = fixture()
        self.original = [[f"fixture/연습-{i}", f"fixture-etag-{i}", i] for i in range(78)]
        inventory_bytes = json.dumps(sorted(self.original), separators=(",", ":")).encode()
        self.plan["r2"].update(bytes=sum(row[2] for row in self.original),
                               key_etag_size_sha256=review.digest(inventory_bytes))
        records[0].update(storage_bytes=self.plan["r2"]["bytes"], objects_sha256=self.plan["r2"]["key_etag_size_sha256"])
        models = {"ai_domain.AIJobModel": 39, "ai_domain.AIResultModel": 39, "core.User": 44,
                  "messaging.ManualSendRequest": 1, "messaging.NotificationPreviewToken": 5, "fixture.Other": 677}
        self.plan["per_model_counts"] = models
        records[2]["delete_counts"] = models
        counts = {"messaging.NotificationLog": 58, "fixture.ForeignKey": 3}
        self.plan["fk_impact_by_model"] = counts
        records[2]["fk_update_counts"] = counts
        self.plan["required_readback"] = ["independent fixture readback"]
        self.raw = review.canonical(self.plan)
        self.readback = transcript(records)
        self.enterContext(patch.object(review, "PLAN_SHA256", review.digest(self.raw)))
        self.enterContext(patch.object(review, "READBACK_SHA256", review.digest(self.readback)))

    def prepare(self, observed):
        return change.prepare(self.raw, self.readback, self.original, observed)

    def test_declares_effects_and_retention_without_adding_ai_rows_or_printing_raw_inputs(self):
        result = self.prepare(self.original)
        spec = result["specification"]
        self.assertEqual(result["specification_sha256"], review.digest(review.canonical(spec)))
        self.assertEqual(spec["purpose"], "expected_effects_for_review")
        self.assertEqual(spec["case"], review.CASE)
        self.assertEqual(spec["source"], {"plan_sha256": review.digest(self.raw),
                                          "historical_census_sha256": review.digest(self.readback)})
        db = spec["database_projection"]
        self.assertEqual(sum(db["delete_rows_by_model"].values()), db["delete_rows"])
        self.assertEqual(db["delete_rows"], 805)
        self.assertEqual(db["delete_rows_by_model"], self.plan["per_model_counts"])
        self.assertEqual(db["fk_impact_by_model"], self.plan["fk_impact_by_model"])
        self.assertEqual(db["fk_updates_sha256"], self.plan["database"]["fk_updates_sha256"])
        self.assertEqual(db["ai_in_delete_rows"], {"terminal_jobs": 39, "results": 39,
                                                   "job_ids_sha256": self.plan["external_work"]["job_ids_sha256"]})
        self.assertEqual(db["accounts_in_delete_rows"]["total"], 44)
        cache = spec["external_cache"]
        self.assertEqual((cache["recognized_at_census"], cache["unknown_at_census"],
                          cache["shared_weekly_progress_expiry_only"]), (57, 0, 2))
        keep = spec["preserve"]
        self.assertEqual((keep["common_terminal_receipts"], keep["common_staff_visible"],
                          keep["common_alimtalk_visible"]), (58, 0, 0))
        self.assertEqual(keep["receipt_source_before"], {"source_tenant_id": review.CASE["primary"],
                                                        "retired_source_tenant_id": None})
        self.assertEqual(keep["receipt_source_after"], {"source_tenant_id": None,
                                                       "retired_source_tenant_id": review.CASE["primary"]})
        self.assertEqual(keep["common_receipt_ids_sha256"], self.plan["keep"]["common_receipt_ids_sha256"])
        links = keep["archived_source_links"]
        self.assertEqual((links["withdrawal_confirmations"], links["manual_schedules"]), (2, 1))
        self.assertEqual(links["all_original_links_sha256"], review.digest(review.canonical(self.plan["keep"]["original_links"])))
        self.assertEqual(spec["required_readback"], self.plan["required_readback"])
        output = json.dumps(result, ensure_ascii=False)
        for text in ("fixture/연습", "fixture-etag", "private-fixture-content", "issuer_id", "terminal_receipt_id",
                     "request_fingerprint", "outbox_ids", "preview_record_id"):
            self.assertNotIn(text, output)

    def test_complete_partial_and_empty_are_bound_to_supplied_lists_only(self):
        inventories = [
            ("complete", self.original, "6a13020b25ee8f7aee9d00b693b4dffff386407ea624fbeed8ce078e92bd9331"),
            ("partial", self.original[::3], "5c5ac61b5d1894ed5e88cd48f1e0ada4b4d11b168f3b1956a58a6940a7a20971"),
            ("empty", [], "372533e564f53fae332ff6d7d60043fe4709daa098bfc2e3f32d2d66729a7a51"),
        ]
        for state, rows, fixture_sha256 in inventories:
            with self.subTest(state=state):
                result = self.prepare(rows)
                self.assertEqual(result["specification_sha256"], fixture_sha256)
                storage = result["specification"]["storage"]
                self.assertEqual(storage["original"], self.plan["r2"])
                self.assertEqual(storage["supplied_list_state"], state)
                self.assertEqual(storage["present_in_supplied_list"], len(rows))
                self.assertEqual(storage["missing_from_supplied_list"], len(self.original) - len(rows))
                self.assertEqual(storage["present_bytes"], sum(row[2] for row in rows))
                raw = json.dumps(sorted(rows), separators=(",", ":")).encode()
                self.assertEqual(storage["present_key_etag_size_sha256"], review.digest(raw))
                self.assertEqual(result, change.prepare(self.raw, self.readback, self.original[::-1], rows[::-1]))
                self.assertEqual(result["specification"]["database_projection"]["delete_rows"], 805)
        self.assertNotEqual(self.prepare(self.original[:1])["specification_sha256"],
                            self.prepare(self.original[1:2])["specification_sha256"])

    def test_sequence_is_requested_in_order_without_claiming_completion(self):
        steps = self.prepare([])["specification"]["required_sequence"]
        self.assertEqual([step["stage"] for step in steps], [
            "storage_writer_quiescence", "storage_inventory", "external_cache", "database_transaction", "independent_post_state",
        ])
        for step in steps:
            self.assertEqual(set(step), {"stage", "requirements"})
            self.assertTrue(step["requirements"])

    def test_missing_incomplete_changed_original_or_changed_observation_fails(self):
        for original, observed, reason in (
            (None, [], "invalid_inventory"), ([], [], "original_inventory_changed"),
            (self.original[1:], [], "original_inventory_changed"),
            (self.original, [self.original[0], self.original[0]], "duplicate_object"),
            (self.original, [["new", "private-fixture-content", 0]], "unrecognized_object"),
            (self.original, [[self.original[0][0], "changed", self.original[0][2]]], "object_metadata_changed"),
            (self.original, [[*self.original[0][:2], self.original[0][2] + 1]], "object_metadata_changed"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(review.EvidenceMismatch, reason):
                change.prepare(self.raw, self.readback, original, observed)

    def test_other_plan_and_changed_historical_census_fail(self):
        with self.assertRaisesRegex(review.EvidenceMismatch, "plan_fingerprint"):
            change.prepare(self.raw + b" ", self.readback, self.original, [])
        wrong_case = review.canonical({**self.plan, "primary": -1})
        with patch.object(review, "PLAN_SHA256", review.digest(wrong_case)), self.assertRaisesRegex(
            review.EvidenceMismatch, "plan_identity"
        ):
            change.prepare(wrong_case, self.readback, self.original, [])
        with self.assertRaisesRegex(review.EvidenceMismatch, "readback_fingerprint"):
            change.prepare(self.raw, self.readback.replace(b"\r\n", b"\n"), self.original, [])

    def test_cli_reads_four_local_files_and_emits_the_expected_specification(self):
        observed = self.original[:2]
        with TemporaryDirectory() as local:
            args = ["prepare"]
            for name, raw in (("plan", self.raw), ("readback", self.readback),
                              ("original-list", json.dumps(self.original).encode()),
                              ("observed-list", json.dumps(observed).encode())):
                path = Path(local) / name
                path.write_bytes(raw)
                args.extend([f"--{name}", str(path)])
            with patch("sys.argv", args), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(change.main(), 0)
        self.assertEqual(json.loads(output.getvalue()), self.prepare(observed))

    def test_cli_file_error_and_malformed_input_hide_paths_and_values(self):
        args = ["prepare", "--plan", "p", "--readback", "r", "--original-list", "o", "--observed-list", "v"]
        for original in (FileNotFoundError("private-fixture-content"), b"private-fixture-content"):
            with patch("sys.argv", args), patch.object(change.Path, "read_bytes", side_effect=[
                self.raw, self.readback, original, b"[]"
            ]), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(change.main(), 1)
                self.assertEqual(json.loads(output.getvalue()), {"result": "mismatch", "reason": "invalid_input"})


if __name__ == "__main__":
    unittest.main()
