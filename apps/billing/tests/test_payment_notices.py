from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.billing.models import BankTransferNotice, Invoice, PaymentTransaction
from apps.billing.services import bank_transfer_service
from apps.core.models import Tenant, TenantMembership


class BillingReadTestCase(APITestCase):
    tenant_url = "/api/v1/billing/payment-notices/"
    admin_url = "/api/v1/billing/admin/payment-notices/"

    def setUp(self):
        self.today = timezone.localdate()
        self.platform = Tenant.objects.create(code="notice-platform", name="Platform")
        self.school = Tenant.objects.create(code="notice-school", name="School")
        self.other = Tenant.objects.create(code="notice-other", name="Other")
        self.exempt = Tenant.objects.create(code="notice-exempt", name="Exempt")
        self.enterContext(self.settings(
            OWNER_TENANT_ID=self.platform.pk,
            BILLING_EXEMPT_TENANT_IDS={self.exempt.pk},
        ))
        self.operator = self.member(self.platform, "owner", is_superuser=True)
        self.staff = self.member(self.school, "staff")

    def member(self, tenant, role, **kwargs):
        user = get_user_model().objects.create(
            username=f"{tenant.code}-{role}-{int(bool(kwargs.get('is_superuser')))}",
            tenant=tenant, is_staff=True, **kwargs,
        )
        TenantMembership.objects.create(tenant=tenant, user=user, role=role)
        return user

    def invoice(self, tenant, offset=0, **kwargs):
        start = self.today + timedelta(days=offset * 30 - 15)
        fields = dict(
            tenant=tenant, invoice_number=f"INV-{tenant.pk}-{offset}", plan="all",
            billing_mode="INVOICE_REQUEST", status="PENDING", supply_amount=180000,
            tax_amount=18000, total_amount=198000, period_start=start,
            period_end=start + timedelta(days=29), due_date=start + timedelta(days=15),
        )
        return Invoice.objects.create(**(fields | kwargs))

    def get(self, url, user, request_tenant, **params):
        self.client.force_authenticate(user=user)
        return self.client.get(url, params, HTTP_HOST="localhost", HTTP_X_TENANT_CODE=request_tenant.code)


class PaymentNoticeTests(BillingReadTestCase):
    def test_roles_scope_and_minimal_fields(self):
        bill = self.invoice(self.school)
        self.invoice(self.other)
        for role in ("owner", "admin", "staff", "teacher"):
            with self.subTest(role=role):
                user = self.staff if role == "staff" else self.member(self.school, role)
                response = self.get(self.tenant_url, user, self.school, tenant=self.other.code)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data["results"], [{
                    "tenant_name": self.school.name, "total_amount": bill.total_amount,
                    "period_start": str(bill.period_start), "period_end": str(bill.period_end),
                    "due_date": str(self.today), "state": "UNPAID",
                }])
                self.assertEqual(self.get(self.admin_url, user, self.school).status_code, 403)
        for role in ("student", "parent"):
            user = self.member(self.school, role)
            self.assertEqual(self.get(self.tenant_url, user, self.school).status_code, 403)
        self.assertIn(self.get(self.tenant_url, None, self.school).status_code, (401, 403))
        self.assertEqual(self.get(self.tenant_url, self.staff, self.other).status_code, 403)
        response = self.client.post(
            self.tenant_url, {}, HTTP_HOST="localhost", HTTP_X_TENANT_CODE=self.school.code,
        )
        self.assertEqual(response.status_code, 405)
        TenantMembership.objects.filter(user=self.staff).update(is_active=False)
        self.assertEqual(self.get(self.tenant_url, self.staff, self.school).status_code, 403)

    def test_platform_gate_exclusions_and_pagination(self):
        self.invoice(self.school, -1)
        self.invoice(self.other)
        self.invoice(self.platform)
        self.invoice(self.exempt)
        Tenant.objects.filter(pk=self.other.pk).update(is_active=False)
        owner = self.member(self.platform, "owner")
        self.assertEqual(self.get(self.admin_url, owner, self.platform).status_code, 403)
        TenantMembership.objects.create(user=self.operator, tenant=self.school, role="owner")
        self.assertEqual(self.get(self.admin_url, self.operator, self.school).status_code, 403)
        first = self.get(self.admin_url, self.operator, self.platform, page=1, page_size=1)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data["count"], 2)
        self.assertIsNotNone(first.data["next"])
        self.assertEqual(first.data["results"][0]["tenant_name"], self.other.name)
        second = self.get(self.admin_url, self.operator, self.platform, page=2, page_size=1)
        self.assertIsNone(second.data["next"])
        self.assertEqual(second.data["results"][0]["tenant_name"], self.school.name)

    def test_unsettled_prior_period_survives_newer_payment_and_extension(self):
        older = self.invoice(self.school, -2)
        # A mismatched legacy transaction cannot affect another tenant's notice.
        PaymentTransaction.objects.create(
            tenant=self.other, invoice=older, amount=older.total_amount, status="SUCCESS",
        )
        self.invoice(self.school, -1, status="PAID")
        self.invoice(self.school, 1)
        self.invoice(self.school, 2, status="OVERDUE")
        self.invoice(self.school, -3, billing_mode="AUTO_CARD")
        self.invoice(self.school, -4, total_amount=0)
        self.invoice(self.school, -12, paid_at=timezone.now())
        for index, status in enumerate(("SCHEDULED", "FAILED", "VOID"), 5):
            self.invoice(self.school, -index, status=status)
        for index, status in enumerate(("SUCCESS", "REFUNDED", "PARTIALLY_REFUNDED", "PROCESSING", "PENDING"), 13):
            bill = self.invoice(self.school, -index)
            PaymentTransaction.objects.create(
                tenant=self.school, invoice=bill, amount=bill.total_amount, status=status,
            )
        PaymentTransaction.objects.create(
            tenant=self.school, invoice=self.invoice(self.school, -18), amount=198000,
            status="FAILED", refunded_amount=15000,
        )
        program = self.school.program
        program.subscription_expires_at = self.today + timedelta(days=60)
        program.save(update_fields=["subscription_expires_at"])
        data = self.get(self.tenant_url, self.staff, self.school).data
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["results"][1]["period_start"], str(older.period_start))
        program.refresh_from_db()
        self.assertEqual(program.subscription_expires_at, self.today + timedelta(days=60))
        older.refresh_from_db()
        self.assertEqual(older.status, "PENDING")

    def test_transfer_review_is_separate_from_unpaid_and_disappears_on_confirmation(self):
        for index in (1, 2):
            bill = self.invoice(self.school, index)
            notice = BankTransferNotice.objects.create(
                invoice=bill, amount=bill.total_amount, depositor_name="Private",
                deposited_at=timezone.now(), submitted_at=timezone.now(),
            )
            if index == 1:
                bank_transfer_service.reject_notice(notice.pk, reviewer=self.operator, reason="Private")
        for url, user, tenant in (
            (self.tenant_url, self.staff, self.school),
            (self.admin_url, self.operator, self.platform),
        ):
            data = self.get(url, user, tenant).data
            self.assertEqual([row["state"] for row in data["results"]], ["SUBMITTED", "REJECTED"])
            self.assertNotIn("Private", str(data))
        bank_transfer_service.confirm_notice(notice.pk, reviewer=self.operator)
        data = self.get(self.tenant_url, self.staff, self.school).data
        self.assertEqual([row["state"] for row in data["results"]], ["REJECTED"])
