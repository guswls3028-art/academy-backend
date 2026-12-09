import json
import os
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase

from apps.core.models import Tenant
from apps.domains.messaging.models import NotificationLog
from infra.operations.development_1662.retention import (
    CROSS, CROSS_CODE, PRIMARY, SOURCE_CODE, RetentionMismatch,
    check_source_state, compare_receipts, fingerprint, observe,
)


class RetentionObservationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = Tenant.objects.create(code="fixture-owner", name="Fixture sender")
        cls.source = Tenant.objects.create(pk=PRIMARY, code=SOURCE_CODE, name="Fixture source")
        NotificationLog.objects.bulk_create([
            NotificationLog(tenant=cls.owner, source_tenant=cls.source, message_body=f"fixture-{i}",
                            message_mode="alimtalk", status="sent", success=True)
            for i in range(58)
        ])
        originals = NotificationLog.objects.filter(source_tenant=cls.source).order_by("pk")
        ids = list(originals.values_list("pk", flat=True))
        fields = sorted(f.attname for f in NotificationLog._meta.concrete_fields
                        if f.attname not in {"source_tenant_id", "retired_source_tenant_id"})
        cls.keep = {"original_links": {"common_terminal_receipt_ids": ids},
                    "common_receipt_ids_sha256": fingerprint(ids),
                    "public_receipt_content_sha256": fingerprint(originals.values_list(*fields))}

    def test_original_links_and_retired_attribution_both_preserve_content(self):
        attached = compare_receipts(self.keep, self.owner.pk, retired=False)
        self.assertEqual(attached["receipts"], 58)
        self.assertEqual(attached["common_staff_visible"], 0)
        self.assertNotIn("fixture-", json.dumps(attached))
        self.source.delete()
        self.assertEqual(check_source_state("retired"), "retired")
        retired = compare_receipts(self.keep, self.owner.pk, retired=True)
        self.assertEqual(retired, {**attached, "source_state": "retired"})

    def test_failed_postcondition_rolls_back_source_retirement_and_all_receipts(self):
        attached = compare_receipts(self.keep, self.owner.pk, retired=False)
        first_id = self.keep["original_links"]["common_terminal_receipt_ids"][0]
        with self.assertRaisesRegex(RetentionMismatch, "receipt_content_changed"):
            with transaction.atomic():
                self.source.delete()
                NotificationLog.objects.filter(pk=first_id).update(message_body="simulated drift")
                compare_receipts(self.keep, self.owner.pk, retired=True)

        self.assertEqual(check_source_state("attached"), "attached")
        self.assertEqual(compare_receipts(self.keep, self.owner.pk, retired=False), attached)

    def test_changed_body_or_mixed_attribution_fails(self):
        receipt = NotificationLog.objects.filter(source_tenant=self.source).order_by("pk").first()
        NotificationLog.objects.filter(pk=receipt.pk).update(message_body="changed")
        with self.assertRaisesRegex(RetentionMismatch, "receipt_content_changed"):
            compare_receipts(self.keep, self.owner.pk, retired=False)
        NotificationLog.objects.filter(pk=receipt.pk).update(source_tenant=None, retired_source_tenant_id=PRIMARY)
        with self.assertRaisesRegex(RetentionMismatch, "receipt_attribution_or_status_changed"):
            compare_receipts(self.keep, self.owner.pk, retired=False)

    def test_unrelated_shared_history_is_excluded_but_extra_source_receipt_fails(self):
        NotificationLog.objects.create(tenant=self.owner, message_body="another business tenant's direct log")
        self.assertEqual(compare_receipts(self.keep, self.owner.pk, retired=False)["receipts"], 58)
        NotificationLog.objects.create(tenant=self.owner, source_tenant=self.source)
        with self.assertRaisesRegex(RetentionMismatch, "receipt_identity_changed"):
            compare_receipts(self.keep, self.owner.pk, retired=False)

    def test_unexpected_receiver_access_fails(self):
        with patch("apps.domains.messaging.views.log_views._alimtalk_logs_for_business_tenant",
                   return_value=NotificationLog.objects.all()):
            with self.assertRaisesRegex(RetentionMismatch, "receipt_became_visible_to_common_staff"):
                compare_receipts(self.keep, self.owner.pk, retired=False)

    def test_non_development_runtime_stops_before_db_queries(self):
        with patch("infra.operations.development_1662.retention.load_plan", return_value={"keep": self.keep}), \
                patch.dict(os.environ, {"ACADEMY_RUNTIME_ENV": "production"}), self.assertNumQueries(0):
            with self.assertRaisesRegex(RetentionMismatch, "original_development_runtime_required"):
                observe(b"fixture", "attached")

    def test_observer_refuses_an_unexpected_phase(self):
        self.assertEqual(check_source_state("attached"), "attached")
        with self.assertRaisesRegex(RetentionMismatch, "unexpected_source_state"):
            check_source_state("retired")

    def test_cross_tenant_with_either_original_id_or_code_invalidates_the_observation(self):
        for pk, code in ((CROSS, "fixture-replacement"), (CROSS + 1, CROSS_CODE), (CROSS + 2, CROSS_CODE.upper())):
            with self.subTest(pk=pk):
                entry = Tenant.objects.create(pk=pk, code=code, name="Fixture cross")
                with self.assertRaisesRegex(RetentionMismatch, "source_or_cross_identity_changed"):
                    check_source_state("attached")
                entry.delete()
