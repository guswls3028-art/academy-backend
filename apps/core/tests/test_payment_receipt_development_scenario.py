"""Drive the synthetic payment probe through the API, queue DTO and worker ACK boundary."""

import os
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from uuid import uuid4

import requests
from django.core.cache import cache
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.core.management.commands.verify_development_wrong_notes import setup
from apps.core.models import OpsAuditLog, Tenant
from apps.core.services import payment_receipt_development_scenario as qa
from apps.domains.messaging.jsw_receipt import assert_current_receipt
from apps.domains.messaging.models import NotificationLog, ScheduledNotification
from apps.domains.messaging.solapi_mock import MockSolapiMessageService
from apps.support.messaging.student_dependencies import assert_current_delivery_contact
from apps.worker.messaging_worker import qa_ack


@override_settings(
    ALLOWED_HOSTS=["127.0.0.1", "testserver"], TENANT_HEADER_CODE_ALLOWED_HOSTS=("127.0.0.1",),
    SOLAPI_KAKAO_PF_ID="development-mock-pfid", MESSAGING_TENANT_BINDING_KEY="isolated-payment-test",
    MESSAGING_SQS_QUEUE_NAME=qa.QUEUE,
)
class PaymentDevelopmentTests(TestCase):
    capability = "a" * 64
    password = "synthetic-qa-password"

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.enterContext(patch.dict(os.environ, SOLAPI_MOCK="true", ACADEMY_RUNTIME_ENV="development",
                                     ACADEMY_DEVELOPMENT_RELEASE_ID="fixture"))
        owner = Tenant.objects.create(code="academy-development-owner", name="Academy Development Owner")
        self.cfg = SimpleNamespace(OWNER_TENANT_ID=owner.pk, MESSAGING_SQS_QUEUE_NAME=qa.QUEUE)
        self.enterContext(override_settings(OWNER_TENANT_ID=owner.pk))
        with patch("apps.core.management.commands.setup_ymath_realuse_scenario._is_persistent_development_runtime",
                   return_value=True):
            self.tenant = setup("qa-ymath-realuse-wn-12-1-abc012345678", self.capability, self.password)
        self.redis = Mock()
        self.redis.exists.return_value = 0
        self.queue = Mock()
        self.queue.delete_message.return_value = True
        self.queue.change_message_visibility.return_value = True
        self.enterContext(patch.object(qa, "cache_state", return_value=(self.redis, ["lock"], ["progress"])))
        self.enterContext(patch("apps.core.management.commands.verify_development_wrong_notes.check_boundary"))
        self.enterContext(patch.object(qa, "check_mock"))
        self.enterContext(patch("apps.worker.messaging_worker.payment_qa_ack._development_release", return_value="fixture"))
        self.enterContext(patch("apps.domains.messaging.sqs_queue.get_queue_client", return_value=self.queue))
        self.enterContext(patch("apps.domains.messaging.sqs_queue.MessagingSQSQueue._wake_messaging_workers_after_enqueue"))

    def consume(self, data):
        owner = self.cfg.OWNER_TENANT_ID
        raw = {"MessageId": str(uuid4()), "Attributes": {"ApproximateReceiveCount": "1"}}
        scope = qa_ack.development_ack_scope(self.cfg, raw, data, owner, self.tenant.pk)
        key = data["business_idempotency_key"]
        box = ScheduledNotification.objects.get(tenant=self.tenant, business_idempotency_key=key, status="sent")
        log = NotificationLog.objects.create(
            tenant_id=owner, source_tenant=self.tenant, notification_type=qa.TRIGGER, message_mode="alimtalk",
            target_id=data["target_id"], target_type=data["target_type"], sqs_message_id=raw["MessageId"],
            origin_id=data["origin_id"], origin_type=qa.ORIGIN, recipient_fingerprint=box.recipient_fingerprint,
            business_idempotency_key=key, status="sending",
        )
        assert_current_receipt(data, self.tenant.pk, key, channel_source="common_owner",
                               pf_id="development-mock-pfid", template_id=data["template_id"])
        assert_current_delivery_contact(data, business_tenant_id=self.tenant.pk)
        response = scope.observe_mock(MockSolapiMessageService(), log.pk).send(data)
        log.status, log.success = "sent", True
        log.provider_reference_kind, log.provider_message_id = "group", response.group_info.group_id
        log.save()
        outcome = qa_ack.acknowledge_sent(self.queue, qa.QUEUE, "first", scope, log_id=log.pk, deduplicated=False)
        if data["target_type"] == "student":
            self.assertEqual(outcome, (False, True))
            raw["Attributes"]["ApproximateReceiveCount"] = "2"
            repeat = qa_ack.development_ack_scope(self.cfg, raw, data, owner, self.tenant.pk)
            outcome = qa_ack.acknowledge_sent(self.queue, qa.QUEUE, "repeat", repeat, log_id=None, deduplicated=True)
        self.assertEqual(outcome, (True, False))

    def exercise(self):
        client = APIClient(HTTP_HOST="127.0.0.1", HTTP_X_TENANT_CODE=self.tenant.code)

        def local(session, method, url, **kwargs):
            self.assertFalse(session.trust_env)
            self.assertEqual(session.headers["X-Tenant-Code"], self.tenant.code)
            before = self.queue.send_message.call_count
            with self.captureOnCommitCallbacks(execute=True):
                response = client.generic(
                    method, urlsplit(url).path, data=client.renderer_classes["json"]().render(kwargs.get("json", {})),
                    content_type="application/json", HTTP_AUTHORIZATION=session.headers.get("Authorization", ""),
                )
            for sent in self.queue.send_message.call_args_list[before:]:
                self.assertEqual(sent.kwargs["queue_name"], qa.QUEUE)
                self.consume(sent.kwargs["message"])
            return response

        def immediate(read, complete, *args):
            self.assertTrue(complete(read()))

        with patch.object(requests.Session, "request", local), patch.object(qa, "poll", immediate):
            return qa.run(self.tenant, self.password, self.capability, release="fixture", production_database="prod")

    def test_committed_payments_ack_redelivery_and_exact_cleanup(self):
        result = self.exercise()
        self.assertEqual(self.queue.send_message.call_count, 2)
        self.assertEqual(self.queue.delete_message.call_count, 2)
        self.queue.change_message_visibility.assert_called_once()
        unrelated = NotificationLog.objects.create(tenant_id=self.cfg.OWNER_TENANT_ID, notification_type=qa.TRIGGER)
        owned = qa.prune(self.tenant, self.capability)
        self.assertCountEqual(owned["logs"], result["log_ids"])
        self.assertEqual(len(owned["payments"]), 3)
        self.redis.delete.assert_called_once_with("progress")
        with self.assertRaises(CommandError):
            qa.verify_deleted(owned)
        self.tenant.delete()
        qa.verify_deleted(owned)
        self.assertTrue(NotificationLog.objects.filter(pk=unrelated.pk).exists())

    def test_missing_primary_domain_has_no_payment_plan(self):
        self.tenant.domains.update(is_active=False)
        with self.assertRaisesRegex(CommandError, "primary domain"):
            self.exercise()
        self.assertFalse(OpsAuditLog.objects.filter(target_tenant=self.tenant, action=qa.PREFIX + "plan").exists())
        self.queue.send_message.assert_not_called()

    def test_unsafe_or_unacknowledged_deliveries_keep_the_fixture(self):
        self.exercise()
        with self.assertRaises(PermissionError):
            qa.prune(self.tenant, "b" * 64)
        log = NotificationLog.objects.get(source_tenant=self.tenant, target_type="student")
        for change in ({"status": "ambiguous"}, {"provider_message_id": "real"}, {"target_type": "parent"},
                       {"origin_id": "foreign"}, {"recipient_fingerprint": "a" * 64}):
            NotificationLog.objects.filter(pk=log.pk).update(**change)
            with self.assertRaises(CommandError):
                qa.prune(self.tenant, self.capability)
            log.save()
        self.redis.exists.return_value = 1
        with self.assertRaises(CommandError):
            qa.prune(self.tenant, self.capability)
        self.redis.exists.return_value = 0
        OpsAuditLog.objects.filter(action=qa.PREFIX + "ack", target_tenant=self.tenant).delete()
        with self.assertRaises(CommandError):
            qa.prune(self.tenant, self.capability)
        self.assertEqual(NotificationLog.objects.filter(source_tenant=self.tenant).count(), 2)
        self.redis.delete.assert_not_called()
