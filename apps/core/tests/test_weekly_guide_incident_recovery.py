from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.core.management.commands import verify_development_wrong_notes as standard
from apps.core.models import OpsAuditLog, Tenant
from apps.domains.messaging.models import NotificationLog, ScheduledNotification
from scripts.v1 import recover_weekly_guide_failure as recovery


class WeeklyGuideIncidentRecoveryTests(TestCase):
    def setUp(self):
        self.source = Tenant.objects.create(code=recovery.CODE, name="QA")
        self.owner = Tenant.objects.create(code="recovery-mock-owner", name="Mock owner")
        self.box = ScheduledNotification.objects.create(
            tenant=self.source, trigger=recovery.TRIGGER, payload={}, send_at=timezone.now()
        )
        self.log = NotificationLog.objects.create(
            tenant=self.owner, source_tenant=self.source, status="failed", notification_type=recovery.TRIGGER
        )
        self.ids = self.box.pk, self.log.pk
        inventory = {"tenant_id": self.source.pk, "release": recovery.RELEASE,
                     "original_delivered": 2, "original_rejected": 1, "failure_reason": recovery.REASON}
        self.enterContext(patch.object(recovery, "TENANT", self.source.pk))
        self.scope = self.enterContext(patch.object(recovery, "load_scope", return_value="b" * 64))
        self.enterContext(patch("apps.core.services.development_qa_ai_cleanup.OwnedQaAI"))
        self.evidence = self.enterContext(patch.object(recovery, "inspect_fixture", return_value=(self.log, self.box, inventory)))
        self.enterContext(patch.object(standard.Scenario, "_non_database_residue", return_value={"r2_objects": 0}))
        self.cleanup = self.enterContext(patch.object(standard, "cleanup"))
        self.zero = self.enterContext(patch.object(recovery, "independent_zero", return_value={"users": 0}))
        self.unlink = self.enterContext(patch.object(recovery.os, "unlink"))
        self.enterContext(patch.object(recovery.os, "fsync"))

    def test_standard_cleanup_failure_rolls_back_both_legacy_records_and_keeps_capability(self):
        self.cleanup.side_effect = RuntimeError("standard cleanup blocked")
        with self.assertRaisesRegex(RuntimeError, "standard cleanup blocked"):
            recovery.recover("Apply", 123)
        self.assertTrue(ScheduledNotification.objects.filter(pk=self.ids[0]).exists())
        self.assertTrue(NotificationLog.objects.filter(pk=self.ids[1]).exists())
        self.assertFalse(OpsAuditLog.objects.filter(action=recovery.ACTION).exists())
        self.unlink.assert_not_called()
        self.zero.assert_not_called()

    def test_postcommit_retry_only_finishes_residue_check_and_removes_capability(self):
        def validated_cleanup(code, capability, *, deleted_counts):
            deleted_counts["weekly_mock_receipts"] = 2
        self.cleanup.side_effect = validated_cleanup
        self.zero.side_effect = [RuntimeError("cache unavailable"), {"users": 0}]
        with self.assertRaisesRegex(RuntimeError, "cache unavailable"):
            recovery.recover("Apply", 123)
        audit = OpsAuditLog.objects.get(action=recovery.ACTION)
        self.assertEqual(audit.result, "failed")
        self.assertFalse(ScheduledNotification.objects.filter(pk=self.ids[0]).exists())
        self.assertFalse(NotificationLog.objects.filter(pk=self.ids[1]).exists())
        self.unlink.assert_not_called()
        result = recovery.recover("Apply", 123)
        self.evidence.assert_called_once()
        self.cleanup.assert_called_once()
        self.unlink.assert_called_once_with(recovery.STATE, dir_fd=123)
        self.assertEqual(result, {"original_delivered": 2, "original_rejected": 1, "remaining": {"users": 0}})
