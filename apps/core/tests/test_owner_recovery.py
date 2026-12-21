from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.models import OpsAuditLog, OwnerRecovery, Tenant, TenantMembership
from apps.core.models.user import user_internal_username
from apps.core.services import owner_recovery as recovery

URL = "/api/v1/auth/owner-recovery/"
POLICY = "apps.domains.messaging.policy."
OLD = "old-qa-value"
NEW = "new-qa-value"


@override_settings(
    OWNER_TENANT_ID=999,
    ALLOWED_HOSTS=["api.hakwonplus.com", "testserver"],
    TENANT_HEADER_CODE_ALLOWED_HOSTS=("api.hakwonplus.com",),
)
class OwnerRecoveryTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.school = Tenant.objects.create(name="QA", code="qa-recover")
        self.other = Tenant.objects.create(name="QA2", code="qa-other")
        self.user = get_user_model().objects.create_user(
            username=user_internal_username(self.school, "principal"),
            tenant=self.school, password=OLD, name="홍테스트", phone="01000000002",
            must_change_password=True, token_version=1,
        )
        self.member = TenantMembership.objects.create(tenant=self.school, user=self.user, role="owner")
        self.assertTrue(recovery.enroll_owner_contact(self.school, self.user))
        self.data = {"name": self.user.name, "phone": self.user.phone, "mode": "password"}
        self.client = APIClient(HTTP_HOST="api.hakwonplus.com", HTTP_X_TENANT_CODE=self.school.code)
        self.ready = self.enterContext(patch.object(recovery, "channel_ready", return_value=True))
        self.sender = self.enterContext(patch(POLICY + "send_alimtalk_via_owner", return_value=True))

    def begin(self, **kwargs):
        response = self.client.post(URL, {**self.data, **kwargs}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json()), {"challenge"})
        return response.json()["challenge"]

    def proof(self, mode="password"):
        challenge = self.begin(mode=mode)
        sent = self.sender.call_args.kwargs
        self.assertEqual(sent["source_tenant_id"], self.school.pk)
        self.assertEqual(sent["to"], self.user.phone)
        self.assertEqual(sent["trigger"], "password_find_otp")
        code = sent["replacements"]["인증번호"]
        self.assertRegex(code, r"^[0-9]{8}$")
        self.assertNotEqual(OwnerRecovery.objects.get().proof, code)
        data = {"challenge": challenge, "code": code, "mode": mode}
        if mode == "password":
            data["password"] = NEW
        return data

    def confirm(self, data, status=400, **headers):
        response = self.client.post(URL + "confirm/", data, format="json", **headers)
        self.assertEqual(response.status_code, status)
        if status == 200:
            self.assertEqual(response.json(), {"username": "principal"})
            self.assertEqual(response["Cache-Control"], "no-store")
        else:
            self.assertNotIn("principal", response.content.decode())

    def unchanged(self):
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(OLD))
        self.assertEqual(self.user.token_version, 1)

    def test_one_time_password_proof_and_login(self):
        self.assertTrue(self.client.get(URL).json()["available"])
        data = self.proof()
        self.unchanged()
        self.confirm({**data, "password": "short"})
        self.confirm(data, HTTP_X_TENANT_CODE=self.other.code)
        self.confirm({**data, "mode": "username", "password": ""})
        self.unchanged()
        self.confirm(data, 200)
        self.confirm(data)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(NEW))
        self.assertEqual(self.user.token_version, 2)
        self.assertFalse(self.user.must_change_password)
        self.assertEqual(OpsAuditLog.objects.get(target_user=self.user).action, "owner.recover_password")
        self.assertEqual(OwnerRecovery.objects.get().proof, "")
        response = self.client.post("/api/v1/token/", {
            "username": "principal", "password": NEW, "tenant_code": self.school.code,
        }, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertIn("access", response.json())

    def test_id_challenge_cannot_change_password(self):
        data = self.proof("username")
        self.confirm({**data, "mode": "password", "password": NEW})
        self.confirm(data, 200)
        self.confirm(data)
        self.unchanged()

    def test_unverified_or_ambiguous_owners_cannot_send(self):
        self.begin(name="다른이름")
        self.begin(phone="01000000003")
        self.user.phone = "01000000004"
        self.user.save(update_fields=["phone"])
        self.begin(phone=self.user.phone)
        self.assertFalse(self.client.get(URL).json()["available"])
        recovery.enroll_owner_contact(self.school, self.user)
        other = get_user_model().objects.create_user(
            username=user_internal_username(self.school, "qa2"),
            tenant=self.school, password=OLD, phone=self.user.phone,
        )
        TenantMembership.objects.create(tenant=self.school, user=other, role="owner")
        self.begin(phone=self.user.phone)
        self.assertFalse(self.client.get(URL).json()["available"])
        self.sender.assert_not_called()

    def test_cooldown_rollback_and_retry(self):
        data = self.proof()
        self.begin()
        self.sender.assert_called_once()
        OwnerRecovery.objects.update(sent_at=timezone.now() - timedelta(minutes=2))
        self.sender.return_value = False
        self.begin()
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual(OwnerRecovery.objects.get().window_count, 1)
        self.confirm(data, 200)

    def test_expiry_and_attempt_budget(self):
        data = self.proof()
        OwnerRecovery.objects.update(expires_at=timezone.now(), sent_at=None)
        self.confirm(data)
        fresh = self.proof()
        for _ in range(5):
            self.confirm({**fresh, "code": "00000001" if fresh["code"] == "00000000" else "00000000"})
        self.confirm(fresh)
        self.assertIsNone(OwnerRecovery.objects.get().challenge)
        self.unchanged()

    def test_phone_role_and_password_changes_revoke_proof(self):
        data = self.proof()
        self.member.role = "admin"
        self.member.save(update_fields=["role"])
        self.confirm(data)
        self.member.role = "owner"
        self.member.save(update_fields=["role"])
        self.user.phone = "01000000007"
        self.user.save(update_fields=["phone"])
        self.confirm(data)
        recovery.enroll_owner_contact(self.school, self.user)
        self.assertIsNone(OwnerRecovery.objects.get().challenge)
        self.data["phone"] = self.user.phone
        OwnerRecovery.objects.update(sent_at=None)
        data = self.proof()
        recovery.change_password(self.user, "other-qa-value")
        self.confirm(data)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("other-qa-value"))

    def test_unavailable_channel_and_invalid_input(self):
        self.ready.return_value = False
        self.assertFalse(self.client.get(URL).json()["available"])
        self.begin()
        for extra in ({"phone": 1}, {"mode": "unknown"}, {"tenant": "other"}, {"phone": "010-"}):
            self.assertEqual(self.client.post(URL, {**self.data, **extra}, format="json").status_code, 400)
        self.sender.assert_not_called()

    def test_platform_owner_and_superuser_are_excluded(self):
        with override_settings(OWNER_TENANT_ID=self.school.pk):
            self.assertFalse(self.client.get(URL).json()["available"])
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.assertFalse(recovery.enroll_owner_contact(self.school, self.user))
        self.assertFalse(OwnerRecovery.objects.exists())

    @patch(POLICY + "is_messaging_runtime_held", return_value=False)
    @patch(POLICY + "is_messaging_disabled", return_value=False)
    @patch("apps.domains.messaging.selectors.get_auto_send_config")
    def test_exact_template_only(self, config, disabled, held):
        template = SimpleNamespace(tenant_id=999, solapi_status="APPROVED", solapi_template_id="qa",
                                   body="인증번호 #{인증번호}")
        config.return_value = SimpleNamespace(template=template, enabled=True, message_mode="alimtalk")
        self.ready.side_effect = self._actual_ready
        self.assertTrue(self.client.get(URL).json()["available"])
        config.assert_called_with(999, "password_find_otp")
        for key, value in (("body", "#{다른변수}"), ("tenant_id", 1), ("solapi_status", "REJECTED"),
                           ("solapi_template_id", "")):
            with patch.object(template, key, value):
                self.assertFalse(self.client.get(URL).json()["available"])
        for key, value in (("enabled", False), ("message_mode", "sms")):
            with patch.object(config.return_value, key, value):
                self.assertFalse(self.client.get(URL).json()["available"])
        held.return_value = True
        self.assertFalse(self.client.get(URL).json()["available"])

    _actual_ready = staticmethod(recovery.channel_ready)
