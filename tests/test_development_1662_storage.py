import hashlib
import json
import unittest

from infra.operations.development_1662.review_evidence import EvidenceMismatch
from infra.operations.development_1662.storage_comparison import compare


class StorageComparisonTests(unittest.TestCase):
    def setUp(self):
        self.original = [["fixture/한글", '"abc"', 12], ["fixture/other", '"def"', 0]]
        raw = json.dumps(sorted(self.original), sort_keys=True, separators=(",", ":")).encode()
        self.storage = {"objects": 2, "bytes": 12, "key_etag_size_sha256": hashlib.sha256(raw).hexdigest()}

    def test_full_partial_and_empty_supplied_lists(self):
        for supplied in (list(reversed(self.original)), self.original[:1], []):
            with self.subTest(count=len(supplied)):
                self.assertEqual(compare(self.storage, self.original, supplied), {
                    "result": "supplied_inventories_compared", "original": 2,
                    "present_in_supplied_list": len(supplied), "missing_from_supplied_list": 2 - len(supplied),
                })

    def test_changed_replacement_extra_duplicate_and_malformed_objects_fail(self):
        cases = [
            ([["fixture/한글", '"xyz"', 12]], "object_metadata_changed"),
            ([["fixture/한글", '"abc"', 13]], "object_metadata_changed"),
            ([["new", '"abc"', 12]], "unrecognized_object"),
            (self.original * 2, "duplicate_object"),
            ([["fixture/other", '"def"', False]], "invalid_inventory_row"),
        ]
        for supplied, code in cases:
            with self.subTest(code=code), self.assertRaisesRegex(EvidenceMismatch, code):
                compare(self.storage, self.original, supplied)

    def test_an_already_reduced_or_replaced_original_is_refused(self):
        for replacement in (self.original[1:], [["fixture/한글", '"new"', 12], self.original[1]]):
            with self.assertRaisesRegex(EvidenceMismatch, "original_inventory_changed"):
                compare(self.storage, replacement, [])

    def test_matching_fingerprint_with_wrong_count_or_size_fails(self):
        for field in ("objects", "bytes"):
            with self.subTest(field=field), self.assertRaisesRegex(EvidenceMismatch, "original_inventory_changed"):
                compare({**self.storage, field: self.storage[field] + 1}, self.original, self.original)
