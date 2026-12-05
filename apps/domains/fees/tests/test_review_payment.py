from uuid import uuid4

from django.test import TestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.api.config.settings import jeongseongwon_review_env as review
from apps.core.models import Tenant, TenantMembership
from apps.domains.fees.models import FeePayment
from apps.domains.fees.review_payment import ReviewFeePaymentView
from apps.domains.fees.tests.test_payment_lifecycle import FeesTestMixin


@override_settings(JSW_REVIEW_FEE_PAYMENTS=True, ALLOWED_HOSTS=[review.HOST])
class ReviewPaymentTests(FeesTestMixin, TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(pk=review.TENANT_ID, code=review.TENANT_CODE, name="QA")
        self.student = self.make_student(self.tenant)
        self.student.user.tenant = self.tenant
        self.student.user.save(update_fields=["tenant"])
        TenantMembership.ensure_active(tenant=self.tenant, user=self.student.user, role="student")
        self.invoice = self.make_invoice(self.tenant, self.student)
        self.data = {"amount": self.invoice.total_amount, "expected_paid_amount": 0, "attempt": str(uuid4())}

    def pay(self, invoice):
        request = APIRequestFactory().post("/", self.data, format="json", HTTP_HOST=review.HOST)
        request.tenant = self.tenant
        force_authenticate(request, user=self.student.user)
        return ReviewFeePaymentView.as_view()(request, pk=invoice.pk)

    def test_replay_full_settlement_and_reject_a_second_charge(self):
        first = self.pay(self.invoice)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(self.pay(self.invoice).data["id"], first.data["id"])
        self.invoice.refresh_from_db()
        self.assertEqual((self.invoice.status, self.invoice.outstanding_amount), ("PAID", 0))
        self.data["attempt"] = str(uuid4())
        self.assertEqual(self.pay(self.invoice).status_code, 409)
        self.assertEqual(FeePayment.objects.count(), 1)

    def test_other_student_invoice_is_inaccessible(self):
        other = self.make_invoice(self.tenant, self.make_student(self.tenant, suffix=2))
        self.assertEqual(self.pay(other).status_code, 404)
        with override_settings(JSW_REVIEW_FEE_PAYMENTS=False):
            self.assertEqual(self.pay(self.invoice).status_code, 404)
        self.assertFalse(FeePayment.objects.exists())
