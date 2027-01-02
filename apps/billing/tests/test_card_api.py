"""
카드 등록 API 통합 테스트.

엔드포인트:
- POST /api/v1/billing/card/register/prepare/
- POST /api/v1/billing/card/register/callback/
- DELETE /api/v1/billing/cards/{pk}/
- GET /api/v1/billing/cards/

권한: TenantResolvedAndOwner
"""

from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.billing.models import BillingKey, BillingProfile
from apps.core.models import OpsAuditLog, Tenant, TenantDomain, TenantMembership
from apps.core.models.program import Program

User = get_user_model()
TEST_BILLING_KEK = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="

MOCK_ISSUE_RESPONSE = {
    "success": True,
    "billingKey": "bk_test_1234567890",
    "customerKey": "cus_test_abc",
    "card": {
        "company": "삼성",
        "number": "**** **** **** 1234",
    },
}

MOCK_DELETE_RESPONSE = {"success": True}
MOCK_DELETE_FAIL = {"success": False, "error_code": "NOT_FOUND", "error_message": "Billing key not found"}


@override_settings(
    TOSS_AUTO_BILLING_ENABLED=True, BILLING_EXEMPT_TENANT_IDS=set(),
    TOSS_PAYMENTS_CLIENT_KEY="test_ck_billing_client",
    TOSS_PAYMENTS_SECRET_KEY="test_sk_billing_secret",
    BILLING_KEY_ENCRYPTION_WRITE_ENABLED=True,
    BILLING_KEY_ENCRYPTION_PRIMARY_KEY=TEST_BILLING_KEK,
    BILLING_KEY_ENCRYPTION_FALLBACK_KEYS=(),
)
class CardApiTestBase(APITestCase):
    def prepare(self, **extra):
        payload = {
            "consent": True,
            "next_period_start": str(self.program.subscription_expires_at + timedelta(days=1)),
            "monthly_total_amount": self.program.monthly_amounts["total_amount"],
        }
        return self.client.post("/api/v1/billing/card/register/prepare/",
                                {**payload, **extra}, format="json", **self.headers)

    def callback_data(self, auth_key="test_auth_key_123"):
        resp = self.prepare()
        self.assertEqual(resp.status_code, 200, resp.data)
        url = urlsplit(resp.data["successUrl"])
        self.assertEqual(url.path, "/workspace/billing/card/callback")
        state = parse_qs(url.query)["state"][0]
        return {"authKey": auth_key, "customerKey": resp.data["customerKey"], "state": state}

    def callback(self, payload):
        return self.client.post("/api/v1/billing/card/register/callback/",
                                payload, format="json", **self.headers)

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Test Academy", code="card_test", is_active=True)
        TenantDomain.objects.update_or_create(tenant=self.tenant, is_primary=True, defaults={"host": "card-test.example.com"})
        self.program = Program.objects.get(tenant=self.tenant)
        self.program.subscription_status = "active"
        self.program.subscription_expires_at = date.today() + timedelta(days=30)
        self.program.save()

        self.owner = User.objects.create(
            username=f"t{self.tenant.id}_owner", tenant=self.tenant,
            is_active=True, is_staff=True, name="Owner",
        )
        self.owner.set_password("test1234!")
        self.owner.save(update_fields=["password"])
        TenantMembership.objects.create(
            user=self.owner, tenant=self.tenant, role="owner", is_active=True,
        )

        self.staff = User.objects.create(
            username=f"t{self.tenant.id}_staff", tenant=self.tenant,
            is_active=True, is_staff=True, name="Staff",
        )
        self.staff.set_password("test1234!")
        self.staff.save(update_fields=["password"])
        TenantMembership.objects.create(
            user=self.staff, tenant=self.tenant, role="staff", is_active=True,
        )

        self.headers = {"HTTP_HOST": "localhost", "HTTP_X_TENANT_CODE": self.tenant.code}


@override_settings(
    TOSS_PAYMENTS_CLIENT_KEY="test_ck_billing_client",
    TOSS_PAYMENTS_SECRET_KEY="test_sk_billing_secret",
)
class TestCardRegisterPrepare(CardApiTestBase):
    def test_owner_gets_prepare_data(self):
        self.client.force_authenticate(user=self.owner)
        resp = self.prepare()
        self.assertEqual(resp.status_code, 200)
        self.assertIn("clientKey", resp.data)
        self.assertIn("customerKey", resp.data)
        self.assertIn("successUrl", resp.data)
        self.assertIn("failUrl", resp.data)
        # customerKey는 UUID 형식
        self.assertTrue(resp.data["customerKey"].startswith("cus_"))

    def test_staff_cannot_prepare(self):
        self.client.force_authenticate(user=self.staff)
        resp = self.client.post("/api/v1/billing/card/register/prepare/", **self.headers)
        self.assertEqual(resp.status_code, 403)

    def test_anonymous_rejected(self):
        resp = self.client.post("/api/v1/billing/card/register/prepare/", **self.headers)
        self.assertIn(resp.status_code, [401, 403])

    @override_settings(TOSS_PAYMENTS_CLIENT_KEY="")
    def test_missing_client_key_fails_before_profile_creation(self):
        self.client.force_authenticate(user=self.owner)

        resp = self.client.post(
            "/api/v1/billing/card/register/prepare/",
            **self.headers,
        )

        self.assertEqual(resp.status_code, 503)
        self.assertFalse(BillingProfile.objects.filter(tenant=self.tenant).exists())

    @override_settings(TOSS_PAYMENTS_SECRET_KEY="")
    def test_missing_secret_key_fails_before_profile_creation(self):
        self.client.force_authenticate(user=self.owner)

        resp = self.client.post(
            "/api/v1/billing/card/register/prepare/",
            **self.headers,
        )

        self.assertEqual(resp.status_code, 503)
        self.assertFalse(BillingProfile.objects.filter(tenant=self.tenant).exists())

    @override_settings(TOSS_PAYMENTS_SECRET_KEY="live_sk_billing_secret")
    def test_mixed_test_and_live_keys_are_rejected(self):
        self.client.force_authenticate(user=self.owner)

        resp = self.client.post(
            "/api/v1/billing/card/register/prepare/",
            **self.headers,
        )

        self.assertEqual(resp.status_code, 503)
        self.assertFalse(BillingProfile.objects.filter(tenant=self.tenant).exists())

    @override_settings(
        TOSS_PAYMENTS_CLIENT_KEY="test_sk_wrong_type",
        TOSS_PAYMENTS_SECRET_KEY="test_ck_wrong_type",
    )
    def test_swapped_client_and_secret_keys_are_rejected(self):
        self.client.force_authenticate(user=self.owner)

        resp = self.client.post(
            "/api/v1/billing/card/register/prepare/",
            **self.headers,
        )

        self.assertEqual(resp.status_code, 503)
        self.assertFalse(BillingProfile.objects.filter(tenant=self.tenant).exists())


class TestCardRegisterCallback(CardApiTestBase):
    @patch("apps.billing.services.billing_key_service._get_client")
    def test_callback_issues_billing_key(self, mock_client_fn):
        mock_client = mock_client_fn.return_value
        mock_client.issue_billing_key.side_effect = lambda *, auth_key, customer_key: {
            **MOCK_ISSUE_RESPONSE,
            "customerKey": customer_key,
        }

        self.client.force_authenticate(user=self.owner)
        resp = self.client.post(
            "/api/v1/billing/card/register/callback/",
            self.callback_data("test_auth_key_123"),
            format="json", **self.headers,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["card_company"], "삼성")
        self.assertIn("1234", resp.data["card_number_masked"])
        self.assertTrue(resp.data["is_active"])

        # DB 확인
        bk = BillingKey.objects.get(tenant=self.tenant, is_active=True)
        from apps.billing.services.billing_key_crypto import decrypt_billing_key

        self.assertNotIn("bk_test_1234567890", bk.billing_key)
        self.assertEqual(decrypt_billing_key(bk.billing_key), "bk_test_1234567890")

    def test_callback_without_authkey_400(self):
        self.client.force_authenticate(user=self.owner)
        resp = self.client.post(
            "/api/v1/billing/card/register/callback/",
            {}, format="json", **self.headers,
        )
        self.assertEqual(resp.status_code, 400)

    @patch("apps.billing.services.billing_key_service._get_client")
    def test_callback_toss_failure_400(self, mock_client_fn):
        mock_client = mock_client_fn.return_value
        mock_client.issue_billing_key.return_value = {
            "success": False, "error_code": "INVALID_AUTH_KEY", "error_message": "Invalid auth key",
        }

        self.client.force_authenticate(user=self.owner)
        resp = self.client.post(
            "/api/v1/billing/card/register/callback/",
            self.callback_data("bad_key"),
            format="json", **self.headers,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("INVALID_AUTH_KEY", resp.data["detail"])

    @patch(
        "apps.billing.services.billing_key_service._get_client",
        side_effect=RuntimeError("local client configuration unavailable"),
    )
    def test_callback_local_configuration_failure_is_503(self, _mock_client_fn):
        self.client.force_authenticate(user=self.owner)

        resp = self.client.post(
            "/api/v1/billing/card/register/callback/",
            self.callback_data("validly-shaped-auth-key"),
            format="json",
            **self.headers,
        )

        self.assertEqual(resp.status_code, 503, resp.data)
        self.assertNotIn("reconciliation_required", resp.data)
        audit = OpsAuditLog.objects.get(
            action="billing.card_configuration_failed",
            target_tenant=self.tenant,
        )
        self.assertEqual(audit.payload["operation"], "issue")
        self.assertEqual(audit.payload["stage"], "client_init")


class TestCardDelete(CardApiTestBase):
    def _create_billing_key(self):
        profile, _ = BillingProfile.objects.get_or_create(tenant=self.tenant)
        return BillingKey.objects.create(
            tenant=self.tenant, billing_profile=profile,
            provider="tosspayments", billing_key="bk_del_test",
            card_company="현대", card_number_masked="**** 5678",
            is_active=True,
        )

    @patch("apps.billing.services.billing_key_service._get_client")
    def test_owner_can_delete_card(self, mock_client_fn):
        mock_client = mock_client_fn.return_value
        mock_client.delete_billing_key.return_value = MOCK_DELETE_RESPONSE

        bk = self._create_billing_key()
        self.client.force_authenticate(user=self.owner)
        resp = self.client.delete(f"/api/v1/billing/cards/{bk.pk}/", **self.headers)
        self.assertEqual(resp.status_code, 200)

        bk.refresh_from_db()
        self.assertFalse(bk.is_active)

    @patch("apps.billing.services.billing_key_service._get_client")
    def test_toss_delete_failure_keeps_card_active(self, mock_client_fn):
        mock_client = mock_client_fn.return_value
        mock_client.delete_billing_key.return_value = MOCK_DELETE_FAIL

        bk = self._create_billing_key()
        self.client.force_authenticate(user=self.owner)
        resp = self.client.delete(f"/api/v1/billing/cards/{bk.pk}/", **self.headers)
        self.assertEqual(resp.status_code, 502)

        bk.refresh_from_db()
        self.assertTrue(bk.is_active)  # 로컬 보호!

    @patch(
        "apps.billing.services.billing_key_service._get_client",
        side_effect=RuntimeError("local client configuration unavailable"),
    )
    def test_delete_local_configuration_failure_is_503(self, _mock_client_fn):
        bk = self._create_billing_key()
        self.client.force_authenticate(user=self.owner)

        resp = self.client.delete(f"/api/v1/billing/cards/{bk.pk}/", **self.headers)

        self.assertEqual(resp.status_code, 503, resp.data)
        self.assertNotIn("reconciliation_required", resp.data)
        bk.refresh_from_db()
        self.assertTrue(bk.is_active)
        audit = OpsAuditLog.objects.get(
            action="billing.card_configuration_failed",
            target_tenant=self.tenant,
        )
        self.assertEqual(audit.payload["stage"], "client_init")

    @override_settings(
        BILLING_KEY_ENCRYPTION_PRIMARY_KEY=TEST_BILLING_KEK,
        BILLING_KEY_ENCRYPTION_FALLBACK_KEYS=(),
        BILLING_KEY_ENCRYPTION_WRITE_ENABLED=True,
    )
    @patch("apps.billing.services.billing_key_service._get_client")
    def test_delete_undecryptable_credential_is_503(self, mock_client_fn):
        bk = self._create_billing_key()
        BillingKey.objects.filter(pk=bk.pk).update(
            billing_key="enc:v1:corrupt-ciphertext"
        )
        self.client.force_authenticate(user=self.owner)

        resp = self.client.delete(f"/api/v1/billing/cards/{bk.pk}/", **self.headers)

        self.assertEqual(resp.status_code, 503, resp.data)
        self.assertNotIn("reconciliation_required", resp.data)
        mock_client_fn.return_value.delete_billing_key.assert_not_called()
        audit = OpsAuditLog.objects.get(
            action="billing.card_configuration_failed",
            target_tenant=self.tenant,
        )
        self.assertEqual(audit.payload["stage"], "decrypt")

    def test_staff_cannot_delete(self):
        bk = self._create_billing_key()
        self.client.force_authenticate(user=self.staff)
        resp = self.client.delete(f"/api/v1/billing/cards/{bk.pk}/", **self.headers)
        self.assertEqual(resp.status_code, 403)

    def test_nonexistent_card_404(self):
        self.client.force_authenticate(user=self.owner)
        resp = self.client.delete("/api/v1/billing/cards/99999/", **self.headers)
        self.assertEqual(resp.status_code, 404)


class TestCardList(CardApiTestBase):
    def test_owner_lists_active_cards(self):
        profile, _ = BillingProfile.objects.get_or_create(tenant=self.tenant)
        BillingKey.objects.create(
            tenant=self.tenant, billing_profile=profile,
            provider="tosspayments", billing_key="bk_list_1",
            card_company="삼성", card_number_masked="**** 1111",
            is_active=True,
        )
        BillingKey.objects.create(
            tenant=self.tenant, billing_profile=profile,
            provider="tosspayments", billing_key="bk_list_2",
            card_company="현대", card_number_masked="**** 2222",
            is_active=False,  # 비활성 — 안 보여야 함
        )

        self.client.force_authenticate(user=self.owner)
        resp = self.client.get("/api/v1/billing/cards/", **self.headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(resp.data[0]["card_number_masked"], "**** 1111")
