"""Owner setup, daily renewal and exit with only the Toss network boundary stubbed."""
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from apps.billing.models import (
    BankTransferNotice, BillingKey, BillingProfile, CardEnrollment, PaymentTransaction,
)
from apps.billing.services import bank_transfer_service, invoice_service, payment_service
from apps.billing.tests.test_card_api import CardApiTestBase, MOCK_ISSUE_RESPONSE


@override_settings(
    BILLING_BANK_TRANSFER_ENABLED=True, BILLING_BANK_NAME="QA",
    BILLING_BANK_ACCOUNT_NUMBER="000", BILLING_BANK_ACCOUNT_HOLDER="QA",
)
class EnrollmentJourneyTests(CardApiTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(user=self.owner)
        self.program.billing_mode = "INVOICE_REQUEST"
        self.program.subscription_expires_at = timezone.localdate()
        self.program.next_billing_at = timezone.localdate()
        self.program.save()
        self.bill = invoice_service.create_for_next_period(self.program)
        self.issue = self.enterContext(patch("apps.billing.services.billing_key_service._get_client"))
        self.issue.return_value.issue_billing_key.side_effect = lambda *, auth_key, customer_key: {
            **MOCK_ISSUE_RESPONSE, "customerKey": customer_key,
        }
        self.charge = self.enterContext(patch("apps.billing.services.payment_service._get_client"))

    def subscription(self):
        response = self.client.get("/api/v1/core/subscription/", **self.headers)
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_register_after_invoice_creation_then_charge_once_at_renewal(self):
        self.assertTrue(self.subscription()["card_registration_available"])
        payload = self.callback_data()
        self.assertEqual(self.callback(payload).status_code, 200)
        self.assertEqual(self.callback(payload).status_code, 409)
        self.issue.return_value.issue_billing_key.assert_called_once()
        readback = self.subscription()
        self.assertTrue(readback["auto_billing_enrolled"])
        self.assertTrue(readback["has_saved_card"])
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.billing_mode, "AUTO_CARD")
        self.assertEqual(self.bill.due_date, self.bill.period_start)
        self.assertEqual(self.bill.status, "SCHEDULED")
        self.assertFalse(payment_service.execute_auto_payment(self.bill.pk)["success"])
        self.charge.assert_not_called()
        self.assertFalse(PaymentTransaction.objects.exists())
        self.charge.return_value.charge_with_billing_key.return_value = {
            "success": True, "status": "DONE", "type": "BILLING", "paymentKey": "qa_payment",
            "orderId": self.bill.provider_order_id, "totalAmount": self.bill.total_amount,
        }
        with patch("django.utils.timezone.localdate", return_value=self.bill.period_start):
            for _ in range(2):
                call_command("process_billing", stdout=StringIO())
        self.charge.return_value.charge_with_billing_key.assert_called_once()
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.status, "PAID")
        self.assertEqual(PaymentTransaction.objects.get(invoice=self.bill).status, "SUCCESS")
        self.assertEqual(self.subscription()["subscription_expires_at"], str(self.bill.period_end))

    def test_registration_requires_object_payloads(self):
        for endpoint in ("prepare", "callback"):
            response = self.client.post(
                f"/api/v1/billing/card/register/{endpoint}/", [], format="json", **self.headers,
            )
            self.assertEqual(response.status_code, 400)
        self.assertFalse(BillingProfile.objects.exists())
        self.issue.assert_not_called()

    def test_wrong_state_customer_and_stale_price_fail_before_provider(self):
        self.assertEqual(self.prepare(consent=False).status_code, 400)
        self.assertEqual(self.prepare(monthly_total_amount=1).status_code, 409)
        self.assertEqual(self.prepare(next_period_start="2038-01-01").status_code, 409)
        self.assertFalse(BillingProfile.objects.exists())
        payload = self.callback_data()
        self.assertEqual(self.callback({**payload, "state": "invalid"}).status_code, 409)
        self.assertEqual(self.callback({**payload, "customerKey": "other"}).status_code, 409)
        self.bill.total_amount += 10
        self.bill.save()
        self.assertEqual(self.callback(payload).status_code, 409)
        self.issue.return_value.issue_billing_key.assert_not_called()

    def test_other_owner_expiry_and_return_origin(self):
        self.headers["HTTP_ORIGIN"] = "https://unrelated.example.com"
        self.assertEqual(self.prepare().status_code, 400)
        self.headers["HTTP_ORIGIN"] = "https://card-test.example.com"
        payload = self.callback_data()
        CardEnrollment.objects.update(owner_id=self.staff.pk)
        self.assertEqual(self.callback(payload).status_code, 409)
        CardEnrollment.objects.update(
            owner_id=self.owner.pk, created_at=timezone.now() - timedelta(minutes=16),
        )
        self.assertEqual(self.callback(payload).status_code, 409)
        self.client.force_authenticate(user=self.staff)
        self.assertNotIn("auto_billing_enrolled", self.subscription())
        self.assertEqual(self.callback(payload).status_code, 403)
        self.issue.return_value.issue_billing_key.assert_not_called()

    def test_new_transfer_report_during_auth_cannot_be_replaced(self):
        payload = self.callback_data()
        BankTransferNotice.objects.create(
            invoice=self.bill, amount=self.bill.total_amount, depositor_name="QA",
            deposited_at=timezone.now(), submitted_at=timezone.now(),
        )
        self.assertEqual(self.callback(payload).status_code, 409)
        self.issue.return_value.issue_billing_key.assert_not_called()
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.billing_mode, "INVOICE_REQUEST")

    def test_transfer_selection_invalidates_in_flight_redirect(self):
        payload = self.callback_data()
        bank_transfer_service.activate_for_tenant(self.tenant.pk)
        self.assertEqual(self.callback(payload).status_code, 409)
        self.issue.return_value.issue_billing_key.assert_not_called()

    def test_card_delete_reverts_to_payable_bank_invoice(self):
        result = self.callback(self.callback_data())
        self.assertEqual(result.status_code, 200)
        self.issue.return_value.delete_billing_key.return_value = {"success": True}
        response = self.client.delete(f"/api/v1/billing/cards/{result.data['id']}/", **self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.subscription()["auto_billing_enrolled"])
        self.assertFalse(self.subscription()["has_saved_card"])
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.billing_mode, "INVOICE_REQUEST")
        self.assertEqual(self.bill.status, "PENDING")
        self.assertFalse(payment_service.execute_auto_payment(self.bill.pk)["success"])
        self.charge.assert_not_called()

    @override_settings(TOSS_AUTO_BILLING_ENABLED=False)
    def test_off_is_bank_only_and_no_state_created(self):
        self.assertFalse(self.subscription()["card_registration_available"])
        self.assertEqual(self.prepare().status_code, 503)
        self.assertFalse(CardEnrollment.objects.exists())
        self.assertFalse(BillingKey.objects.exists())
        self.assertEqual(bank_transfer_service.activate_for_tenant(self.tenant.pk).pk, self.bill.pk)
