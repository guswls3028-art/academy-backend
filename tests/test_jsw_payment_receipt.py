import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.core.models import Program, TenantDomain
from apps.core.serializers import ProgramUpdateSerializer
from apps.domains.fees.services import cancel_payment, record_payment
from apps.domains.fees.tests.test_payment_lifecycle import FeesTestMixin
from apps.domains.messaging.alimtalk_content_builders import get_solapi_template_id
from apps.domains.messaging.effective_templates import resolve_effective_template_status
from apps.domains.messaging.jsw_receipt import RECEIPT_TEMPLATE_ID, TRIGGER, assert_current_receipt
from apps.domains.messaging.models import AutoSendConfig, MessageTemplate, ScheduledNotification
from apps.domains.messaging.observers import MessagingObserverRecipient
from apps.domains.messaging.sqs_queue import MessagingSQSQueue
from apps.worker.messaging_worker.sqs_main import (
    _allowed_common_template_ids, _send_failure_disposition, _worker_tenant_binding_error,
)

PF = "development-mock-pfid"


@override_settings(OWNER_TENANT_ID=501, SOLAPI_KAKAO_PF_ID=PF,
                   MESSAGING_SQS_QUEUE_NAME="academy-v1-development-messaging-queue")
class PaymentReceiptTests(FeesTestMixin, TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ACADEMY_RUNTIME_ENV="development", SOLAPI_MOCK="true"))
        self.tenant = self.make_tenant("qa-jsw-receipts")
        self.since = timezone.now() - timedelta(minutes=1)
        self.flags = {"jsw_academy": True, "jsw_receipt_enabled_since": self.since.isoformat()}
        self.program, _ = Program.objects.update_or_create(
            tenant=self.tenant, defaults={"feature_flags": self.flags, "is_active": True},
        )
        self.site, _ = TenantDomain.objects.update_or_create(
            tenant=self.tenant, is_primary=True, defaults={"host": "qa-receipt.example.invalid"},
        )
        self.student = self.make_student(self.tenant)
        self.student.phone = "010-9800-0001"
        self.student.name = "검증학생"
        self.student.save()
        self.invoice = self.make_invoice(self.tenant, self.student)
        template = MessageTemplate.objects.create(tenant=self.tenant, name="결제", category="payment", body="무시")
        self.config, _ = AutoSendConfig.objects.update_or_create(
            tenant=self.tenant, trigger=TRIGGER, defaults={"template": template, "enabled": True, "message_mode": "alimtalk"},
        )
        self.rows = ScheduledNotification.objects.filter(tenant=self.tenant)
        self.enqueue = self.enterContext(patch.object(MessagingSQSQueue, "enqueue", return_value=True))
        self.enterContext(patch("apps.domains.messaging.policy.check_recipient_allowed", return_value=True))

    def pay(self, amount=100000, key="last", **kwargs):
        return record_payment(self.tenant, self.invoice.pk, amount, "CASH", idempotency_key=key, **kwargs)

    def delivery(self):
        with self.captureOnCommitCallbacks(execute=True):
            payment = self.pay()
            self.enqueue.assert_not_called()
            row = self.rows.get()
            self.assertEqual(row.status, row.Status.PENDING)
        row.refresh_from_db()
        self.assertEqual(row.status, row.Status.SENT, row.error_message)
        self.assertEqual(self.enqueue.call_count, 1)
        data = self.enqueue.call_args.kwargs
        self.assertEqual(data["origin_id"], f"payment:{self.invoice.pk}:{payment.pk}")
        self.verify(row, data)
        return payment, row, data

    def verify(self, row, data, **kwargs):
        route = dict(channel_source="common_owner", pf_id=PF, template_id=RECEIPT_TEMPLATE_ID)
        assert_current_receipt(data, self.tenant.pk, row.business_idempotency_key, **(route | kwargs))

    def test_partial_then_full_one_outbox_no_observer_or_manual_send(self):
        self.pay(20000, "partial")
        self.assertFalse(self.rows.exists())
        with patch("apps.domains.messaging.observers.get_messaging_observer_recipients",
                   return_value=[MessagingObserverRecipient(91, "참관", "01098000003")]):
            with self.captureOnCommitCallbacks(execute=True):
                payment = self.pay(80000)
                self.assertEqual(self.pay(80000).pk, payment.pk)
        row = self.rows.get()
        self.enqueue.assert_called_once()
        data = self.enqueue.call_args.kwargs
        self.verify(row, data)
        self.assertEqual((data["target_type"], data["to"]), ("student", "01098000001"))
        self.assertEqual([v["value"] for v in data["alimtalk_replacements"]],
                         [self.tenant.name, "학생", "https://" + self.site.host])
        self.assertNotIn("무시", data["text"])
        self.assertTrue(resolve_effective_template_status(self.config).is_approved)
        self.assertFalse(get_solapi_template_id(TRIGGER))
        self.assertEqual(_allowed_common_template_ids(TRIGGER), {RECEIPT_TEMPLATE_ID})
        for event in ("payment_due_days_before", "manual_send", "manual_payment"):
            self.assertNotIn(RECEIPT_TEMPLATE_ID, _allowed_common_template_ids(event))

    def test_rollback_cannot_enqueue_and_no_retrospective_or_future_payments(self):
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                self.pay()
                self.assertTrue(self.rows.exists())
                transaction.set_rollback(True)
            for date in (self.since - timedelta(seconds=1), timezone.now() + timedelta(days=1)):
                with transaction.atomic():
                    self.pay(paid_at=date)
                    self.assertFalse(self.rows.exists())
                    transaction.set_rollback(True)
        self.enqueue.assert_not_called()

    def test_guardian_only_without_mobile_and_no_retargeting(self):
        from apps.domains.parents.services import ensure_parent_account_for_student

        self.student.phone = None
        self.student.uses_identifier = True
        self.student.parent_phone = "01099000002"
        self.student.save()
        with transaction.atomic():
            self.pay()
            self.assertFalse(self.rows.exists())
            transaction.set_rollback(True)
        parent = ensure_parent_account_for_student(
            tenant=self.tenant, parent_phone=self.student.parent_phone, student_name=self.student.name,
            initial_password="local-qa-password",
        ).parent
        self.student.parent = parent
        self.student.save()
        _, row, data = self.delivery()
        self.assertEqual((data["target_type"], data["to"]), ("parent", "01099000002"))
        with transaction.atomic():
            type(parent).objects.filter(pk=parent.pk).update(phone="01099000003")
            with self.assertRaisesRegex(ValueError, "payment_receipt_changed"):
                self.verify(row, data)
            transaction.set_rollback(True)
        self.student.phone = "01098000002"
        self.student.uses_identifier = False
        self.student.save()
        with self.assertRaisesRegex(ValueError, "payment_receipt_changed"):
            self.verify(row, data)

    def test_malformed_number_does_not_use_parent(self):
        self.student.phone = "010bad"
        self.student.save()
        self.pay()
        self.assertFalse(self.rows.exists())

    def test_invalid_destination_payment_or_channel_never_crosses_provider_boundary(self):
        payment, row, data = self.delivery()
        for change in (
            {"source_tenant_id": 45}, {"source_use_case": "manual_send"}, {"target_type": "parent"},
            {"target_id": "999"}, {"domain_object_id": "payment:1:invalid"}, {"text": "다른 내용"},
            {"template_id": "different"}, {"alimtalk_replacements": []}, {"event_type": "payment_due_days_before"},
        ):
            with self.assertRaisesRegex(ValueError, "payment_receipt_changed"):
                self.verify(row, data | change)
        for route in ({"pf_id": "different"}, {"channel_source": "tenant_verified"}, {"template_id": "different"}):
            with self.assertRaisesRegex(ValueError, "payment_receipt_changed"):
                self.verify(row, data, **route)
        with self.assertRaisesRegex(ValueError, "payment_receipt_changed"):
            self.verify(SimpleNamespace(business_idempotency_key="wrong"), data)
        cancel_payment(self.tenant, payment.pk)
        with self.assertRaisesRegex(ValueError, "payment_receipt_changed"):
            self.verify(row, data)
        self.assertEqual(_send_failure_disposition("payment_receipt_changed", provider_send_started=False), "terminal")

    def test_contact_deletion_disable_and_refund_after_queue(self):
        payment, row, data = self.delivery()
        for model, changes in (
            (self.student, {"deleted_at": timezone.now()}), (self.student, {"phone": "01098760000"}),
            (self.site, {"is_active": False}), (self.program, {"feature_flags": {}}),
            (self.config, {"enabled": False}), (payment, {"status": "REFUNDED"}),
            (self.tenant, {"code": "other-academy"}), (row, {"status": "cancelled"}),
        ):
            with transaction.atomic():
                type(model).objects.filter(pk=model.pk).update(**changes)
                with self.assertRaisesRegex(ValueError, "payment_receipt_changed"):
                    self.verify(row, data)
                transaction.set_rollback(True)

    def test_no_activation_no_other_tenant_no_invalid_clock(self):
        for flags in ({}, {"jsw_academy": True}, self.flags | {"jsw_receipt_enabled_since": "bad"},
                      {"jsw_receipt_enabled_since": self.since.isoformat()}):
            with transaction.atomic():
                Program.objects.filter(pk=self.program.pk).update(feature_flags=flags)
                self.pay()
                self.assertFalse(self.rows.exists())
                self.assertFalse(resolve_effective_template_status(self.config).is_approved)
                transaction.set_rollback(True)
        with patch.dict(os.environ, SOLAPI_MOCK="false"):
            self.pay()
            self.assertFalse(self.rows.exists())

    @override_settings(MESSAGING_TENANT_BINDING_ENFORCED=False)
    def test_owner_emergency_hold_and_unverified_queue_are_closed(self):
        with patch.dict(os.environ, MESSAGING_DISABLED_TENANT_IDS="501"):
            with transaction.atomic():
                self.pay()
                self.assertFalse(self.rows.exists())
                self.assertFalse(resolve_effective_template_status(self.config).is_approved)
                transaction.set_rollback(True)
        _, row, data = self.delivery()
        self.assertEqual(_worker_tenant_binding_error(data), "missing_tenant_binding_signature")
        with patch.dict(os.environ, MESSAGING_DISABLED_TENANT_IDS="501"):
            with self.assertRaisesRegex(ValueError, "payment_receipt_changed"):
                self.verify(row, data)
        with override_settings(MESSAGING_SQS_QUEUE_NAME="academy-v1-messaging-queue"):
            with self.assertRaisesRegex(ValueError, "payment_receipt_changed"):
                self.verify(row, data)

    def test_branding_cannot_erase_or_backdate_cutover(self):
        serializer = ProgramUpdateSerializer()
        with self.assertRaises(ValidationError):
            serializer.update(self.program, {"feature_flags": {"jsw_receipt_enabled_since": "2000-01-01"}})
        serializer.update(self.program, {"feature_flags": {"jsw_academy": True}})
        self.program.refresh_from_db()
        self.assertEqual(self.program.feature_flags, self.flags)
