from unittest.mock import patch

from django.core.management.base import CommandError
from django.test import TestCase

from apps.core.models import DeveloperMailEvent, LandingConsultRequest, OpsAuditLog, PlatformPushOutbox, Tenant, User
from apps.core.services import developer_mail_development_scenario as scenario
from apps.domains.community.models import CommunityNotification, PostEntity, PostReply


class DeveloperMailDevelopmentTests(TestCase):
    options = {"release": "sha-" + "a" * 40 + "-run-1-1", "production_database": "production"}

    def assert_clean(self):
        self.assertFalse(Tenant.objects.filter(code__startswith="qa-mail-").exists())
        self.assertFalse(User.objects.filter(username__startswith="qa-mail-").exists())
        self.assertFalse(PostEntity.objects.exists())
        self.assertFalse(PostReply.objects.exists())
        self.assertFalse(CommunityNotification.objects.exists())
        self.assertFalse(OpsAuditLog.objects.filter(actor_username__startswith="qa-mail-").exists())
        self.assertFalse(LandingConsultRequest.objects.exists())
        self.assertFalse(PlatformPushOutbox.objects.exists())

    def test_non_development_runtime_rejected_before_writes(self):
        with self.assertNumQueries(0), self.assertRaises(CommandError):
            scenario.run(**self.options)

    def test_claim_retry_receipt_and_rollback_preserve_unrelated_due_mail(self):
        prior = DeveloperMailEvent.objects.create(kind="feedback", key="unrelated")
        with patch.object(scenario, "check_boundary") as check:
            scenario.run(**self.options)
        check.assert_called_once_with(self.options["release"], self.options["production_database"])
        self.assert_clean()
        saved = DeveloperMailEvent.objects.get()
        self.assertEqual((saved.pk, saved.attempts, saved.claim_id, saved.sent_at), (prior.pk, 0, None, None))

    def test_failed_receipt_also_rolls_back(self):
        with patch.object(scenario, "check_boundary"), patch.object(scenario, "acknowledge_mail", return_value=0):
            with self.assertRaisesRegex(CommandError, "acknowledgement"):
                scenario.run(**self.options)
        self.assert_clean()
        self.assertFalse(DeveloperMailEvent.objects.exists())

    def test_missing_inbox_audit_aborts_before_mail_and_rolls_back(self):
        with (patch.object(scenario, "check_boundary"),
              patch("apps.domains.community.api.views.platform_inbox_views.record_audit", return_value=None),
              patch.object(scenario, "claim_mail") as reserve):
            with self.assertRaisesRegex(CommandError, "got 503"):
                scenario.run(**self.options)
            reserve.assert_not_called()
        self.assert_clean()
        self.assertFalse(DeveloperMailEvent.objects.exists())
