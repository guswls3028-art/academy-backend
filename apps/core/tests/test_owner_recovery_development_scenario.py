"""Exercise the development verifier through the public view, with no external queue or provider."""

import os
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from uuid import uuid4

import requests
from django.core.cache import cache
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.core.management.commands.verify_development_wrong_notes import setup
from apps.core.models import Tenant
from apps.core.services import owner_recovery_development_scenario as scenario
from apps.domains.messaging.models import NotificationLog, ScheduledNotification
from apps.domains.messaging.security import SENSITIVE_MESSAGE_PLACEHOLDER


@override_settings(
    ALLOWED_HOSTS=["127.0.0.1", "testserver"], TENANT_HEADER_CODE_ALLOWED_HOSTS=("127.0.0.1",),
    SOLAPI_KAKAO_PF_ID="development-mock-pfid",
)
class DevelopmentOwnerRecoveryTests(TestCase):
    capability = "d" * 64

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        sender = Tenant.objects.create(code="academy-development-owner", name="Academy Development Owner")
        self.enterContext(override_settings(OWNER_TENANT_ID=sender.pk))
        with (
            patch("apps.core.management.commands.setup_ymath_realuse_scenario._is_persistent_development_runtime",
                  return_value=True),
            patch.dict(os.environ, SOLAPI_MOCK="true"),
        ):
            self.tenant = setup("qa-ymath-realuse-wn-12-1-abc012345678", self.capability, "synthetic-test-fixture")
        self.redis = Mock()
        self.redis.exists.return_value = 0
        self.enterContext(patch.object(scenario, "cache_state", return_value=(self.redis, ["lock"], ["progress"])))
        self.enterContext(patch("apps.core.management.commands.verify_development_wrong_notes.check_boundary"))

    def exercise(self):
        client = APIClient(HTTP_HOST="127.0.0.1", HTTP_X_TENANT_CODE=self.tenant.code)

        def local(session, method, url, **kwargs):
            self.assertFalse(session.trust_env)
            self.assertEqual(session.headers.get("X-Tenant-Code"), self.tenant.code)
            self.assertNotIn("Authorization", session.headers)
            with self.captureOnCommitCallbacks(execute=True):
                return getattr(client, method.lower())(urlsplit(url).path, kwargs.get("json"), format="json")

        def simulate_consumer(**payload):
            box = ScheduledNotification.objects.get(tenant=self.tenant, trigger=scenario.TRIGGER)
            NotificationLog.objects.create(
                tenant_id=payload["tenant_id"], source_tenant_id=payload["source_tenant_id"],
                notification_type=payload["event_type"], message_mode=payload["message_mode"],
                target_id=payload["target_id"], target_type=payload["target_type"],
                message_body=SENSITIVE_MESSAGE_PLACEHOLDER, sqs_message_id=str(uuid4()),
                origin_id=payload["origin_id"], origin_type=payload["origin_type"],
                recipient_fingerprint=box.recipient_fingerprint, business_idempotency_key=box.business_idempotency_key,
                status="sent", success=True, provider_message_id="mock-a123456789ab",
            )
            return True

        with (
            patch.object(requests.Session, "request", local),
            patch("apps.domains.messaging.services.enqueue_alimtalk", simulate_consumer),
            patch.object(scenario, "check_mock"),
        ):
            return scenario.run(self.tenant, self.capability, release="test", production_database="prod")

    def test_request_invalid_proof_worker_receipt_and_owned_cleanup(self):
        result = self.exercise()
        self.assertEqual(set(result), {"outbox_id", "log_id", "mock_calls", "rejected_proofs"})
        self.assertEqual(result["mock_calls"], 1)
        self.assertEqual(result["rejected_proofs"], 1)
        with patch.object(scenario, "check_mock"):
            ids = scenario.prune(self.tenant, self.capability)
        self.assertEqual(ids, (result["outbox_id"], result["log_id"]))
        self.redis.delete.assert_called_once_with("progress")
        with self.assertRaises(CommandError):
            scenario.verify_deleted(ids)
        self.tenant.delete()
        scenario.verify_deleted(ids)

    def test_cleanup_preserves_unverified_or_unsettled_receipts(self):
        result = self.exercise()
        record = NotificationLog.objects.get(pk=result["log_id"])
        with self.assertRaises(CommandError):
            scenario.prune(self.tenant, self.capability)
        self.enterContext(patch.object(scenario, "check_mock"))
        with self.assertRaises(PermissionError):
            scenario.prune(self.tenant, "a" * 64)
        for unsafe in (
            {"provider_message_id": "external"}, {"status": "pending"}, {"status": "ambiguous"},
            {"target_id": "owner:0"}, {"origin_id": "wrong"}, {"recipient_fingerprint": "c" * 64},
            {"business_idempotency_key": "e" * 64}, {"message_body": "unredacted"},
        ):
            with self.subTest(field=next(iter(unsafe))):
                NotificationLog.objects.filter(pk=record.pk).update(**unsafe)
                with self.assertRaises(CommandError):
                    scenario.prune(self.tenant, self.capability)
                self.assertTrue(NotificationLog.objects.filter(pk=record.pk).exists())
                record.save()
        self.redis.exists.return_value = 1
        with self.assertRaises(CommandError):
            scenario.prune(self.tenant, self.capability)
        self.redis.delete.assert_not_called()
