from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.core.models import OpsAuditLog, Tenant, TenantDomain, TenantMembership
from apps.core.services.account_credentials import account_notice_password
from apps.core.services.password import change_password, create_pending_password_reset
from apps.domains.students.models import Student, StudentRegistrationRequest
from apps.domains.students.services.account_notice import PENDING_NOTICE_CLEARED, _decrypt
from apps.domains.students.services.creation import create_student_account


class InitialRepairTests(TestCase):
    path = "/api/v1/students/repair_initial_passwords/"

    def setUp(self):
        cache.clear()
        self.tenant = Tenant.objects.create(code="repairqa", name="정정 검증")
        TenantDomain.objects.filter(tenant=self.tenant).update(is_primary=False)
        TenantDomain.objects.create(tenant=self.tenant, host="repairqa.test", is_primary=True)
        self.client = APIClient(HTTP_HOST="repairqa.test")
        self.staff = self.employee("staff")
        self.client.force_authenticate(self.staff)
        self.reg = self.register(1)
        self.s = self.reg.student
        self.p = self.reg.parent.user
        self.body = dict(student_ids=[self.s.pk], student_password="0123", parent_password=" 0423 ")
        self.send = self.enterContext(patch("apps.domains.messaging.policy.send_alimtalk_via_owner", return_value=True))
        self.enterContext(patch("apps.domains.messaging.policy.is_messaging_disabled", return_value=False))

    def employee(self, role):
        user = get_user_model().objects.create_user(username=role, tenant=self.tenant, password="qa-password")
        TenantMembership.ensure_active(user=user, tenant=self.tenant, role=role)
        return user

    def register(self, i, parent=None):
        return create_student_account(
            tenant=self.tenant, password="student-old", parent_password="parent-old",
            student_data=dict(ps_number=f"class{i}", name=f"학생{i}", phone=f"0103456000{i}",
                              parent_phone=parent or f"0102090000{i}"),
            must_change_password=True,
        )

    def post(self, status=200, **extra):
        response = self.client.post(self.path, {**self.body, **extra}, format="json")
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def test_preview_commit_and_real_login_both_roles_before_enrollment(self):
        preview = self.post()
        self.assertEqual((preview["applied"], preview["eligible"], preview["notices"]), (False, 2, 0))
        self.assertNotIn("0423", str(preview))
        self.s.user.refresh_from_db()
        self.assertTrue(self.s.user.check_password("student-old"))
        result = self.post(preview_token=preview["preview_token"])
        self.assertTrue(result["applied"])
        self.assertEqual(result["preview_token"], "")
        self.post(409, preview_token=preview["preview_token"])
        self.send.assert_not_called()
        self.s.refresh_from_db()
        self.assertEqual(_decrypt(self.s.pending_account_notice_student_password_ciphertext), "0123")
        self.assertEqual(_decrypt(self.s.pending_account_notice_parent_password_ciphertext), " 0423 ")
        self.assertEqual(self.s.pending_account_notice_since, self.reg.student.pending_account_notice_since)
        audit = OpsAuditLog.objects.get(action="student.initial_password_repair")
        self.assertEqual(audit.actor_user, self.staff)
        self.assertNotIn("0423", str(audit.payload))
        self.client.force_authenticate(None)
        for user, username, password, old in (
            (self.s.user, self.s.ps_number, "0123", "student-old"),
            (self.p, self.s.parent_phone, " 0423 ", "parent-old"),
        ):
            user.refresh_from_db()
            self.assertEqual(user.token_version, 1)
            self.assertTrue(user.must_change_password)
            self.assertEqual(account_notice_password(user), password)
            self.assertFalse(user.check_password(old))
            response = self.client.post("/api/v1/token/", dict(username=username, password=password), format="json")
            self.assertEqual(response.status_code, 200)
            self.assertIn("access", response.data)

    def test_only_exact_staff_created_accounts_not_shared_or_reused(self):
        other = self.register(2, parent=self.s.parent_phone)
        Student.objects.filter(pk=other.student.pk).update(deleted_at=timezone.now())
        self.assertEqual(self.post()["eligible"], 1)
        Student.objects.filter(pk=other.student.pk).update(deleted_at=None)
        Student.objects.filter(pk=self.s.pk).update(parent=None)
        self.assertEqual(self.post(student_ids=[other.student.pk])["eligible"], 1)
        StudentRegistrationRequest.objects.create(tenant=self.tenant, student=self.s, name="가입", status="approved")
        self.assertEqual(self.post()["eligible"], 0)
        OpsAuditLog.objects.filter(action="student.initial_accounts").delete()
        self.assertEqual(self.post(student_ids=[other.student.pk])["eligible"], 0)

    def test_changed_student_logged_in_parent_and_unchanged_value_protected(self):
        self.assertEqual(self.post(student_password="student-old")["eligible"], 1)
        change_password(self.s.user, "chosen")
        RefreshToken.for_user(self.p)
        response = self.post()
        self.assertEqual((response["eligible"], response["skipped"], response["preview_token"]), (0, 2, ""))
        self.send.assert_not_called()

    def test_out_of_window_recovery_memberships_and_queued_notice(self):
        with patch("apps.domains.students.services.initial_password_repair.correction_notice_state",
                   return_value=({self.s.pk}, set(), set())):
            self.assertEqual(self.post()["eligible"], 0)
        create_pending_password_reset(self.p, "pending")
        self.assertEqual(self.post()["eligible"], 1)
        other = Tenant.objects.create(code="otherqa", name="다른 학원")
        TenantMembership.objects.create(tenant=other, user=self.s.user, role="student", is_active=True)
        self.assertEqual(self.post()["eligible"], 0)
        Student.objects.filter(pk=self.s.pk).update(created_at=timezone.now() - timedelta(hours=25))
        self.assertIn("24", self.post()["rows"][0]["reason"])

    def test_binding_scope_changes_and_expiry(self):
        also = self.register(2)
        token = self.post()["preview_token"]
        self.post(409, preview_token=token, student_password="newer")
        self.post(409, preview_token=token, student_ids=[also.student.pk])
        self.client.force_authenticate(self.employee("owner"))
        self.post(409, preview_token=token)
        self.client.force_authenticate(self.staff)
        with patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 301):
            self.post(409, preview_token=token)
        change_password(self.p, "my-pass")
        self.post(409, preview_token=token)
        self.s.user.refresh_from_db()
        self.assertTrue(self.s.user.check_password("student-old"))
        self.assertTrue(self.p.check_password("my-pass"))
        self.send.assert_not_called()

    def test_multiple_students_only_one_role_and_mixed_outcomes(self):
        also = self.register(2)
        del self.body["parent_password"]
        self.body["student_ids"].append(also.student.pk)
        before = self.s.pending_account_notice_parent_password_ciphertext
        change_password(also.user, "chosen")
        data = self.post()
        self.assertEqual((data["eligible"], data["skipped"]), (1, 1))
        self.post(preview_token=data["preview_token"])
        self.s.refresh_from_db()
        self.assertEqual(before, self.s.pending_account_notice_parent_password_ciphertext)
        self.assertTrue(self.s.user.check_password("0123"))
        also.user.refresh_from_db()
        self.assertTrue(also.user.check_password("chosen"))

    def test_notified_registration_requires_delivery_and_rolls_back_the_whole_pair(self):
        Student.objects.filter(pk=self.s.pk).update(**PENDING_NOTICE_CLEARED)
        preview = self.post()
        self.assertEqual(preview["notices"], 2)
        self.send.side_effect = [True, False]
        self.post(503, preview_token=preview["preview_token"])
        for user, previous in [(self.s.user, "student-old"), (self.p, "parent-old")]:
            user.refresh_from_db()
            self.assertTrue(user.check_password(previous))
            self.assertEqual(user.token_version, 0)
        self.assertFalse(OpsAuditLog.objects.filter(action="student.initial_password_repair").exists())
        self.send.side_effect = None
        self.post(preview_token=preview["preview_token"])
        self.assertEqual(self.send.call_args.kwargs["trigger"], "password_reset_parent")
        self.assertEqual(self.send.call_args.kwargs["replacements"]["학부모비밀번호"], " 0423 ")
        self.p.refresh_from_db()
        self.assertTrue(self.p.check_password(" 0423 "))

    def test_invalid_scope_permission_and_shape(self):
        for values in (dict(tenant_id=1), dict(student_password=1234), dict(parent_password=None),
                       dict(student_ids=[True]), dict(student_ids=[1, 1]), dict(student_ids=list(range(1, 22))),
                       dict(student_password="abc"), dict(student_password="    "), dict(preview_token="")):
            self.post(400, **values)
        other = Tenant.objects.create(code="otherqa", name="다른 학원")
        Student.objects.filter(pk=self.s.pk).update(tenant=other)
        self.post(409)
        self.client.force_authenticate(self.p)
        self.post(403)
        self.send.assert_not_called()

    def test_preserves_skipped_role_after_first_registration(self):
        Student.objects.filter(pk=self.s.pk).update(**PENDING_NOTICE_CLEARED)
        state = (set(), {(self.s.pk, "parent")}, {(self.s.pk, "student")})
        with patch("apps.domains.students.services.initial_password_repair.correction_notice_state", return_value=state):
            preview = self.post()
            self.assertEqual((preview["notices"], preview["eligible"]), (1, 2))
            self.post(preview_token=preview["preview_token"])
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.kwargs["trigger"], "password_reset_student")
        self.s.refresh_from_db()
        self.assertIsNone(self.s.pending_account_notice_since)
        self.assertFalse(self.s.pending_account_notice_parent_password_ciphertext)
        self.assertTrue(self.s.parent.user.check_password(" 0423 "))
