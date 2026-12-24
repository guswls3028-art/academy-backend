from __future__ import annotations

from unittest.mock import patch

from django.contrib.auth.hashers import check_password, identify_hasher, make_password
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantDomain, TenantMembership
from apps.core.services.account_credentials import protect_password
from apps.core.services.password import pending_password_reset_matches
from apps.domains.students.models import Student, StudentRegistrationRequest
from apps.domains.students.serializers import RegistrationRequestListSerializer, StudentCreateSerializer
from apps.domains.students.services.account_notice import _decrypt
from apps.domains.students.views.registration_views import (
    RegistrationRequestViewSet,
    _approve_registration_request,
)
from apps.domains.students.views import StudentViewSet
from apps.support.students.lifecycle_dependencies import ensure_parent_account_for_student

User = get_user_model()


class RegistrationPasswordSafetyTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = APIRequestFactory()
        self.tenant = Tenant.objects.create(account_password_policy={"parent_mode": "phone_last4"}, name="가입보안학원", code="regsafe", is_active=True)
        self.admin = User.objects.create_user(
            username="regsafe-admin",
            password="test1234",
            tenant=self.tenant,
            is_staff=True,
            name="가입 관리자",
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=self.admin, role="owner")

    def _assert_notice_loginable(self, student, role):
        password = _decrypt(getattr(student, f"pending_account_notice_{role}_password_ciphertext"))
        user = student.user if role == "student" else student.parent.user
        self.assertTrue(user.check_password(password) or pending_password_reset_matches(user, password))
        self.assertNotIn(password, ("변경되지 않음", "가입 신청 시 입력한 비밀번호"))

    def _registration_payload(self) -> dict:
        return {
            "name": "가입학생",
            "username": "REGSAFE01",
            "initial_password": "rawpw1234",
            "password_confirmation": "rawpw1234",
            "parent_phone": "01055556666",
            "phone": "01077778888",
            "school_type": "HIGH",
            "high_school": "테스트고",
            "origin_middle_school": "테스트중",
            "grade": 1,
            "gender": "M",
            "address": "서울",
        }

    def test_student_create_serializer_hides_pending_notice_secrets(self):
        fields = StudentCreateSerializer().fields

        self.assertNotIn(
            "pending_account_notice_student_password_ciphertext",
            fields,
        )
        self.assertNotIn(
            "pending_account_notice_parent_password_ciphertext",
            fields,
        )
        self.assertNotIn("pending_account_notice_since", fields)

    def _public_submit(self, tenant=None, **changes):
        request = self.factory.post(
            "/api/v1/students/registration_requests/",
            {**self._registration_payload(), **changes},
            format="json",
        )
        request.tenant = tenant or self.tenant
        return RegistrationRequestViewSet.as_view({"post": "create"})(request)

    def test_pending_retry_keeps_first_choice_and_is_not_an_approval(self):
        first = self._public_submit(username="010-7676-7575")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.data["status"], "pending")
        reg = StudentRegistrationRequest.objects.get(pk=first.data["id"])
        original = reg.initial_password_ciphertext
        with patch("django.contrib.auth.hashers.make_password") as hasher:
            for change in (
                {"username": "changed-id", "phone": "01077778880"},
                {"name": "다른신청", "username": "other-id", "parent_phone": "01077778881"},
                {"name": "다른신청", "username": "01076767575", "phone": "01077778882"},
            ):
                response = self._public_submit(
                    **change, initial_password="new-value", password_confirmation="new-value",
                )
                self.assertEqual(response.status_code, 409)
                self.assertEqual(set(response.data), {"code", "detail"})
                self.assertEqual(response.data["code"], "registration_pending")
            hasher.assert_not_called()
        reg.refresh_from_db()
        self.assertEqual(reg.initial_password_ciphertext, original)
        self.assertEqual(StudentRegistrationRequest.objects.count(), 1)
        self.assertFalse(Student.objects.exists())

    def test_submissions_scope_to_tenant_allow_siblings_and_retry_after_rejection(self):
        first = self._public_submit()
        self.assertEqual(first.status_code, 201)
        other = Tenant.objects.create(name="다른학원", code="signup-other", is_active=True)
        self.assertEqual(self._public_submit(tenant=other).status_code, 201)
        sibling = self._public_submit(name="다른자녀", phone="01077778899", username="other-child")
        self.assertEqual(sibling.status_code, 201)
        reg = StudentRegistrationRequest.objects.get(pk=first.data["id"])
        self.assertEqual(self._parent_choice_action(reg, "reject").status_code, 200)
        self.assertEqual(self._public_submit().status_code, 201)

    @patch("apps.domains.messaging.policy.send_alimtalk_via_owner")
    def test_auto_approval_retries_never_return_existing_student_or_dispatch(self, send):
        self.tenant.student_registration_auto_approve = True
        self.assertEqual(self._public_submit().status_code, 200)
        for change in (
            {},
            {"name": "다른신청", "parent_phone": "01077778881", "phone": "01077778882"},
            {"name": "다른신청", "username": "another", "parent_phone": "01077778881"},
            {"username": "another", "phone": "01077778882"},
        ):
            duplicate = self._public_submit(**change)
            self.assertEqual(duplicate.status_code, 409)
            self.assertEqual(duplicate.data, {"code": "already_registered", "detail": "이미 등록된 정보가 있습니다."})
        self.assertEqual(StudentRegistrationRequest.objects.count(), 1)
        self.assertEqual(Student.objects.count(), 1)
        send.assert_not_called()

    def test_transient_auto_approval_failure_can_be_retried(self):
        self.tenant.student_registration_auto_approve = True
        with patch("apps.domains.students.views.registration_views.approve_registration_request",
                   side_effect=RuntimeError("transient")):
            self.assertEqual(self._public_submit().status_code, 500)
        self.assertFalse(StudentRegistrationRequest.objects.exists())
        self.assertEqual(self._public_submit().status_code, 200)
        self.assertEqual(StudentRegistrationRequest.objects.count(), 1)

    def test_phone_as_default_login_collision_does_not_block_corrected_signup(self):
        self.tenant.student_registration_auto_approve = True
        old_number = self._registration_payload()["phone"]
        self.assertEqual(self._public_submit(
            name="다른학생", username=old_number, phone="01077778880", parent_phone="01055556665",
        ).status_code, 200)
        conflict = self._public_submit(username="")
        self.assertEqual(conflict.status_code, 400)
        self.assertEqual(set(conflict.data), {"username"})
        self.assertFalse(StudentRegistrationRequest.objects.filter(status="pending").exists())
        self.assertEqual(self._public_submit(username="corrected-id").status_code, 200)

    def test_siblings_share_guardian_but_cannot_claim_another_guardians_phone(self):
        guardian = self._registration_payload()["parent_phone"]
        first = self._public_submit(phone=guardian)
        self.assertEqual(first.status_code, 201)
        for active in (False, True):
            if active:
                reg = StudentRegistrationRequest.objects.get(pk=first.data["id"])
                self.assertEqual(self._parent_choice_action(reg, "approve").status_code, 200)
                self.tenant.student_registration_auto_approve = True
            other = self._public_submit(
                name="다른가족", username="another-family", phone=guardian, parent_phone="01055556660",
            )
            self.assertEqual(other.status_code, 409)
            self.assertEqual(other.data["code"], "already_registered" if active else "registration_pending")
            sibling = self._public_submit(
                name=f"다른자녀{int(active)}", phone=guardian, username=f"sibling-{int(active)}",
            )
            self.assertEqual(sibling.status_code, 200 if active else 201)
        self.assertEqual(Student.objects.filter(parent_phone=guardian, phone__isnull=True).count(), 2)
        self.assertEqual(Student.objects.values("parent_id").distinct().count(), 1)

    def test_public_auto_approval_validation_error_rolls_back_and_redacts(self):
        self.tenant.student_registration_auto_approve = True
        with patch("apps.domains.students.views.registration_views.approve_registration_request",
                   side_effect=ValueError("internal-account-reference")):
            error = self._public_submit()
        self.assertEqual(error.status_code, 400)
        self.assertNotIn("internal-account-reference", str(error.data))
        self.assertFalse(StudentRegistrationRequest.objects.exists())
        self.assertEqual(self._public_submit(username="corrected-id").status_code, 200)

    def test_registration_create_does_not_persist_plain_password(self):
        request = self.factory.post(
            "/api/v1/students/registration-requests/",
            self._registration_payload(),
            format="json",
        )
        request.tenant = self.tenant

        response = RegistrationRequestViewSet.as_view({"post": "create"})(request)

        self.assertEqual(response.status_code, 201)
        reg = StudentRegistrationRequest.objects.get()
        self.assertEqual(reg.initial_password_plain, "")
        self.assertNotEqual(reg.initial_password, "rawpw1234")
        identify_hasher(reg.initial_password)
        self.assertTrue(check_password("rawpw1234", reg.initial_password))
        self.assertNotIn("password_confirmation", {field.name for field in reg._meta.fields})

    def test_registration_password_confirmation_mismatch_creates_no_request(self):
        original_user_count = User.objects.filter(tenant=self.tenant).count()
        original_student_count = Student.objects.filter(tenant=self.tenant).count()
        request = self.factory.post(
            "/api/v1/students/registration-requests/",
            {
                **self._registration_payload(),
                "password_confirmation": "typo-password",
            },
            format="json",
        )
        request.tenant = self.tenant

        response = RegistrationRequestViewSet.as_view({"post": "create"})(request)

        self.assertEqual(response.status_code, 400)
        self.assertIn("password_confirmation", response.data)
        self.assertFalse(StudentRegistrationRequest.objects.filter(tenant=self.tenant).exists())
        self.assertEqual(User.objects.filter(tenant=self.tenant).count(), original_user_count)
        self.assertEqual(
            Student.objects.filter(tenant=self.tenant).count(),
            original_student_count,
        )

    def _create_parent_choice_request(self, mode, password="", suffix="01"):
        request = self.factory.post("/api/v1/students/registration-requests/", {
            **self._registration_payload(), "username": f"parent-choice-{suffix}",
            "phone": f"010777788{suffix}", "parent_phone": f"010555566{suffix}",
            "parent_initial_password_mode": mode, "parent_initial_password": password,
        }, format="json")
        request.tenant = self.tenant
        response = RegistrationRequestViewSet.as_view({"post": "create"})(request)
        self.assertEqual(response.status_code, 201, response.data)
        return StudentRegistrationRequest.objects.get(username=f"parent-choice-{suffix}")

    def _parent_choice_action(self, reg, action, data=None):
        request = self.factory.post(f"/api/v1/students/registration-requests/{reg.pk}/{action}/", data or {}, format="json")
        request.tenant = self.tenant
        force_authenticate(request, user=self.admin)
        return RegistrationRequestViewSet.as_view({"post": action})(request, pk=reg.pk)

    def test_pending_parent_choices_survive_policy_and_staff_changes_and_login(self):
        TenantDomain.objects.filter(tenant=self.tenant, is_primary=True).update(is_primary=False)
        TenantDomain.objects.create(tenant=self.tenant, host="regsafe.test", is_primary=True)
        client = APIClient(HTTP_HOST="regsafe.test")
        for suffix, mode, raw in (("01", "fixed", " parent choice "), ("02", "phone_last4", ""), ("03", "random", "")):
            with self.subTest(mode=mode):
                reg = self._create_parent_choice_request(mode, raw, suffix)
                self.assertEqual(reg.parent_initial_password_mode, mode)
                if raw:
                    self.assertNotEqual(reg.parent_initial_password_ciphertext, raw)
                serialized = RegistrationRequestListSerializer(reg).data
                self.assertTrue(serialized["parent_password_selected"])
                self.assertNotIn("parent_initial_password_ciphertext", serialized)
                self.assertNotIn("parent_initial_password", serialized)
                self.tenant.account_password_policy = {}
                self.tenant.save(update_fields=["account_password_policy"])
                response = self._parent_choice_action(reg, "approve", {
                    "parent_initial_password_mode": "fixed", "parent_initial_password": "staff-override",
                })
                self.assertEqual(response.status_code, 200, response.data)
                reg.refresh_from_db()
                self.assertEqual(reg.status, StudentRegistrationRequest.APPROVED)
                self.assertEqual((reg.initial_password_ciphertext, reg.parent_initial_password_ciphertext, reg.parent_initial_password_mode), ("", "", ""))
                parent_password = _decrypt(reg.student.pending_account_notice_parent_password_ciphertext)
                if mode == "random":
                    self.assertRegex(parent_password, r"^\d{6}$")
                else:
                    self.assertEqual(parent_password, raw if mode == "fixed" else f"66{suffix}")
                for login_id, password in ((reg.student.ps_number, "rawpw1234"), (reg.parent_phone, parent_password)):
                    client.credentials()
                    login = client.post("/api/v1/token/", {"username": login_id, "password": password}, format="json")
                    self.assertEqual(login.status_code, 200, login.data)
                    client.credentials(HTTP_AUTHORIZATION="Bearer " + login.data["access"])
                    self.assertEqual(client.get("/api/v1/core/me/").status_code, 200)

    def test_pending_parent_choice_preserves_existing_parent_hash(self):
        parent = ensure_parent_account_for_student(tenant=self.tenant, parent_phone="01055556601", student_name="기존학생", initial_password="existing-parent").parent
        original_hash = parent.user.password
        reg = self._create_parent_choice_request("fixed", "new-parent-choice")
        response = self._parent_choice_action(reg, "approve")
        self.assertEqual(response.status_code, 200, response.data)
        reg.refresh_from_db()
        parent.user.refresh_from_db()
        self.assertEqual(parent.user.password, original_hash)
        self.assertEqual(reg.student.parent_id, parent.pk)
        self._assert_notice_loginable(reg.student, "parent")

    def test_parent_signup_choice_rejects_incomplete_or_conflicting_values(self):
        for mode, raw in (("fixed", ""), ("phone_last4", "unexpected"), ("random", "unexpected")):
            request = self.factory.post("/api/v1/students/registration-requests/", {
                **self._registration_payload(), "parent_initial_password_mode": mode, "parent_initial_password": raw,
            }, format="json")
            request.tenant = self.tenant
            response = RegistrationRequestViewSet.as_view({"post": "create"})(request)
            self.assertEqual(response.status_code, 400, response.data)
            self.assertFalse(StudentRegistrationRequest.objects.exists())

    def test_parent_choice_ciphertext_cannot_replay_from_another_tenant(self):
        reg = self._create_parent_choice_request("fixed", "chosen-parent")
        reg.parent_initial_password_ciphertext = protect_password("other-parent", context=f"signup-parent:{self.tenant.pk + 1}")
        reg.save(update_fields=["parent_initial_password_ciphertext"])
        before = User.objects.count()
        response = self._parent_choice_action(reg, "approve")
        self.assertEqual(response.status_code, 400, response.data)
        reg.refresh_from_db()
        self.assertEqual(reg.status, StudentRegistrationRequest.PENDING)
        self.assertEqual(User.objects.count(), before)
        self.assertFalse(Student.objects.exists())

    def test_rejection_clears_both_pending_password_secrets(self):
        reg = self._create_parent_choice_request("fixed", "chosen-parent")
        response = self._parent_choice_action(reg, "reject")
        self.assertEqual(response.status_code, 200, response.data)
        reg.refresh_from_db()
        self.assertEqual(reg.status, StudentRegistrationRequest.REJECTED)
        self.assertEqual((reg.initial_password_ciphertext, reg.parent_initial_password_ciphertext, reg.parent_initial_password_mode), ("", "", ""))

    def test_approval_stages_loginable_credentials_without_plaintext_until_enrollment(self):
        reg = StudentRegistrationRequest.objects.create(
            tenant=self.tenant,
            status=StudentRegistrationRequest.PENDING,
            initial_password=make_password("rawpw1234"),
            initial_password_plain="legacy-rawpw",
            name="가입학생",
            username="REGSAFE02",
            parent_phone="01055556666",
            phone="01077778888",
            school_type="HIGH",
            high_school="테스트고",
            origin_middle_school="테스트중",
            grade=1,
            gender="M",
            address="서울",
        )
        request = self.factory.post("/api/v1/students/registration-requests/approve/")
        request.tenant = self.tenant

        error = _approve_registration_request(request, reg)

        self.assertIsNone(error)
        self._assert_notice_loginable(reg.student, "student")
        self._assert_notice_loginable(reg.student, "parent")
        reg.refresh_from_db()
        self.assertEqual(reg.initial_password_plain, "")

    def test_approval_stages_parent_password_unchanged_for_existing_parent(self):
        ensure_parent_account_for_student(
            tenant=self.tenant,
            parent_phone="01055556666",
            student_name="기존학생",
            initial_password="existing-parent-password",
        )
        reg = StudentRegistrationRequest.objects.create(
            tenant=self.tenant,
            status=StudentRegistrationRequest.PENDING,
            initial_password=make_password("rawpw1234"),
            initial_password_plain="",
            name="가입학생",
            username="REGSAFE03",
            parent_phone="01055556666",
            phone="01077778889",
            school_type="HIGH",
            high_school="테스트고",
            origin_middle_school="테스트중",
            grade=1,
            gender="M",
            address="서울",
        )
        request = self.factory.post("/api/v1/students/registration-requests/approve/")
        request.tenant = self.tenant

        error = _approve_registration_request(request, reg)

        self.assertIsNone(error)
        self._assert_notice_loginable(reg.student, "parent")

    def test_approve_action_returns_created_student_without_refreshing_input_instance(self):
        reg = StudentRegistrationRequest.objects.create(
            tenant=self.tenant,
            status=StudentRegistrationRequest.PENDING,
            initial_password=make_password("rawpw1234"),
            initial_password_plain="legacy-rawpw",
            name="액션승인학생",
            username="REGSAFE04",
            parent_phone="01055556666",
            phone="01077778890",
            school_type="HIGH",
            high_school="테스트고",
            origin_middle_school="테스트중",
            grade=1,
            gender="M",
            address="서울",
        )
        request = self.factory.post(f"/api/v1/students/registration-requests/{reg.id}/approve/")
        force_authenticate(request, user=self.admin)
        request.tenant = self.tenant

        response = RegistrationRequestViewSet.as_view({"post": "approve"})(request, pk=reg.id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["name"], "액션승인학생")
        reg.refresh_from_db()
        self.assertEqual(reg.status, StudentRegistrationRequest.APPROVED)
        self.assertIsNotNone(reg.student_id)
        self.assertIsNotNone(reg.student.pending_account_notice_since)

    def test_auto_approve_create_returns_student_and_approves_request(self):
        self.tenant.student_registration_auto_approve = True
        self.tenant.save(update_fields=["student_registration_auto_approve"])
        request = self.factory.post(
            "/api/v1/students/registration-requests/",
            {
                **self._registration_payload(),
                "username": "REGSAFE05",
                "phone": "01077778895",
            },
            format="json",
        )
        request.tenant = self.tenant

        response = RegistrationRequestViewSet.as_view({"post": "create"})(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["name"], "가입학생")
        reg = StudentRegistrationRequest.objects.get(username="REGSAFE05")
        self.assertEqual(reg.status, StudentRegistrationRequest.APPROVED)
        self.assertIsNotNone(reg.student_id)
        self.assertIsNotNone(reg.student.pending_account_notice_since)

    def test_auto_approval_preserves_explicit_parent_password_with_random_default(self):
        self.tenant.student_registration_auto_approve = True
        self.tenant.account_password_policy = {"parent_mode": "random"}
        self.tenant.save(update_fields=["student_registration_auto_approve", "account_password_policy"])
        TenantDomain.objects.filter(tenant=self.tenant, is_primary=True).update(is_primary=False)
        TenantDomain.objects.create(tenant=self.tenant, host="regsafe.test", is_primary=True)
        client = APIClient(HTTP_HOST="regsafe.test")
        password = " synthetic initial 42 "
        payload = {
            **self._registration_payload(),
            "username": "qa-account-auto-approval",
            "initial_password": password,
            "password_confirmation": password,
            "parent_initial_password_mode": "fixed",
            "parent_initial_password": password,
        }
        response = client.post("/api/v1/students/registration_requests/", payload, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["ps_number"], payload["username"])
        student = Student.objects.get(pk=response.data["id"], tenant=self.tenant)
        self.assertTrue(student.user.check_password(password), "student credential preserved")
        self.assertTrue(student.parent.user.check_password(password), "parent credential preserved")
        for role, username in (("student", student.ps_number), ("parent", student.parent_phone)):
            with self.subTest(role=role):
                client.credentials()
                login = client.post("/api/v1/token/", {"username": username, "password": password}, format="json")
                self.assertEqual(login.status_code, 200, login.data)
                client.credentials(HTTP_AUTHORIZATION="Bearer " + login.data["access"])
                self.assertEqual(client.get("/api/v1/core/me/").data["tenantRole"], role)

    @patch(
        "apps.domains.messaging.services.send_registration_approved_messages",
    )
    def test_approval_does_not_dispatch_before_enrollment(self, send_mock):
        reg = StudentRegistrationRequest.objects.create(
            tenant=self.tenant,
            status=StudentRegistrationRequest.PENDING,
            initial_password=make_password("rawpw1234"),
            initial_password_plain="legacy-rawpw",
            name="알림실패승인학생",
            username="REGSAFE06",
            parent_phone="01055556666",
            phone="01077778896",
            school_type="HIGH",
            high_school="테스트고",
            origin_middle_school="테스트중",
            grade=1,
            gender="M",
            address="서울",
        )
        request = self.factory.post(f"/api/v1/students/registration-requests/{reg.id}/approve/")
        force_authenticate(request, user=self.admin)
        request.tenant = self.tenant

        response = RegistrationRequestViewSet.as_view({"post": "approve"})(request, pk=reg.id)

        self.assertEqual(response.status_code, 200)
        reg.refresh_from_db()
        self.assertEqual(reg.status, StudentRegistrationRequest.APPROVED)
        self.assertIsNotNone(reg.student_id)
        send_mock.assert_not_called()

    @patch("apps.domains.messaging.services.send_welcome_messages")
    def test_student_create_stages_parent_initial_password_until_enrollment(self, send_mock):
        request = self.factory.post(
            "/api/v1/students/",
            {
                "name": "직접등록학생",
                "ps_number": "REGSAFE-CREATE-1",
                "initial_password": "stud1234",
                "parent_phone": "01055556666",
                "phone": "01077778891",
                "school_type": "HIGH",
                "grade": 1,
            },
            format="json",
        )
        force_authenticate(request, user=self.admin)
        request.tenant = self.tenant

        response = StudentViewSet.as_view({"post": "create"})(request)

        self.assertEqual(response.status_code, 201)
        send_mock.assert_not_called()
        student = Student.objects.get(pk=response.data["id"])
        self._assert_notice_loginable(student, "parent")
        self.assertTrue(student.user.must_change_password)
        self.assertTrue(student.parent.user.check_password("6666"))
        self.assertTrue(student.parent.user.must_change_password)

    @patch("apps.domains.messaging.services.send_welcome_messages")
    def test_student_create_without_student_phone_creates_separate_student_and_parent_accounts(self, send_mock):
        request = self.factory.post(
            "/api/v1/students/",
            {
                "name": "번호없는학생",
                "initial_password": "stud1234",
                "parent_phone": "01055556669",
                "phone": "",
                "school_type": "HIGH",
                "grade": 1,
            },
            format="json",
        )
        force_authenticate(request, user=self.admin)
        request.tenant = self.tenant

        response = StudentViewSet.as_view({"post": "create"})(request)

        self.assertEqual(response.status_code, 201)
        student = Student.objects.get(tenant=self.tenant, name="번호없는학생")
        self.assertIsNotNone(student.user_id)
        self.assertEqual(student.user.phone, "")
        self.assertTrue(student.uses_identifier)
        self.assertIsNotNone(student.parent_id)
        self.assertIsNotNone(student.parent.user_id)
        send_mock.assert_not_called()
        self.assertEqual(
            _decrypt(student.pending_account_notice_student_password_ciphertext),
            "stud1234",
        )
        self._assert_notice_loginable(student, "parent")

    @patch("apps.domains.messaging.services.send_welcome_messages")
    def test_student_create_stages_parent_password_unchanged_when_account_exists(self, send_mock):
        ensure_parent_account_for_student(
            tenant=self.tenant,
            parent_phone="01055556666",
            student_name="기존학생",
            initial_password="existing-parent-password",
        )
        request = self.factory.post(
            "/api/v1/students/",
            {
                "name": "추가자녀",
                "ps_number": "REGSAFE-CREATE-2",
                "initial_password": "stud1234",
                "parent_phone": "01055556666",
                "phone": "01077778892",
                "school_type": "HIGH",
                "grade": 1,
            },
            format="json",
        )
        force_authenticate(request, user=self.admin)
        request.tenant = self.tenant

        response = StudentViewSet.as_view({"post": "create"})(request)

        self.assertEqual(response.status_code, 201)
        send_mock.assert_not_called()
        student = Student.objects.get(pk=response.data["id"])
        self._assert_notice_loginable(student, "parent")

    @patch("apps.domains.messaging.services.send_welcome_messages")
    def test_student_excel_stages_parent_initial_password_until_enrollment(self, send_mock):
        from apps.domains.students.services.bulk_from_excel import (
            bulk_create_students_from_excel_rows,
        )

        result = bulk_create_students_from_excel_rows(
            tenant_id=self.tenant.id,
            students_data=[
                {
                    "name": "엑셀등록학생",
                    "parent_phone": "01055556666",
                    "phone": "01077778893",
                    "school_type": "HIGH",
                    "grade": 1,
                }
            ],
            initial_password="stud1234",
        )

        self.assertEqual(result["created"], 1)
        send_mock.assert_not_called()
        student = Student.objects.get(tenant=self.tenant, name="엑셀등록학생")
        self._assert_notice_loginable(student, "parent")

    @patch("apps.domains.messaging.services.send_welcome_messages")
    def test_student_excel_stages_notice_until_enrollment(self, send_mock):
        from apps.domains.students.services.bulk_from_excel import (
            bulk_create_students_from_excel_rows,
        )

        result = bulk_create_students_from_excel_rows(
            tenant_id=self.tenant.id,
            students_data=[
                {
                    "name": "엑셀무알림학생",
                    "parent_phone": "01055556666",
                    "phone": "01077778894",
                    "school_type": "HIGH",
                    "grade": 1,
                }
            ],
            initial_password="stud1234",
        )

        self.assertEqual(result["created"], 1)
        send_mock.assert_not_called()
        student = Student.objects.get(tenant=self.tenant, name="엑셀무알림학생")
        self.assertIsNotNone(student.pending_account_notice_since)

    @patch("apps.domains.messaging.services.send_welcome_messages")
    def test_student_import_reports_active_duplicate_without_new_account(self, send_mock):
        from apps.domains.students.models import Student
        from apps.domains.students.services import create_student_account, import_students_from_rows

        existing = create_student_account(
            tenant=self.tenant,
            password="stud1234",
            student_data={
                "name": "엑셀중복학생",
                "ps_number": "REGSAFE-IMP-1",
                "phone": "01077778897",
                "parent_phone": "01055556667",
                "omr_code": "77778897",
                "uses_identifier": False,
                "school_type": "HIGH",
                "grade": 1,
            },
        ).student

        result = import_students_from_rows(
            tenant_id=self.tenant.id,
            students_data=[
                {
                    "name": "엑셀중복학생",
                    "parent_phone": "01055556667",
                    "phone": "01077778898",
                    "school_type": "HIGH",
                    "grade": 1,
                }
            ],
            initial_password="stud1234",
        )

        self.assertEqual(result["created"], 0)
        self.assertEqual(result["duplicates"][0]["student_id"], existing.id)
        self.assertEqual(
            Student.objects.filter(
                tenant=self.tenant,
                name="엑셀중복학생",
                parent_phone="01055556667",
                deleted_at__isnull=True,
            ).count(),
            1,
        )
        send_mock.assert_not_called()

    @patch("apps.domains.messaging.services.send_welcome_messages")
    def test_student_import_restores_deleted_student_without_welcome(self, send_mock):
        from apps.domains.students.services import (
            create_student_account,
            import_students_from_rows,
            soft_delete_student,
        )

        student = create_student_account(
            tenant=self.tenant,
            password="stud1234",
            student_data={
                "name": "엑셀복원학생",
                "ps_number": "REGSAFE-IMP-2",
                "phone": "01077778899",
                "parent_phone": "01055556668",
                "omr_code": "77778899",
                "uses_identifier": False,
                "school_type": "HIGH",
                "grade": 1,
            },
        ).student
        soft_delete_student(student, tenant=self.tenant)

        result = import_students_from_rows(
            tenant_id=self.tenant.id,
            students_data=[
                {
                    "name": "엑셀복원학생",
                    "parent_phone": "01055556668",
                    "phone": "01077778899",
                    "school_type": "HIGH",
                    "grade": 2,
                    "memo": "복원 메모",
                }
            ],
            initial_password="stud1234",
        )

        self.assertEqual(result["created"], 0)
        self.assertEqual(result["restored"][0]["student_id"], student.id)
        student.refresh_from_db()
        self.assertIsNone(student.deleted_at)
        self.assertEqual(student.grade, 2)
        self.assertEqual(student.memo, "복원 메모")
        send_mock.assert_not_called()

    @patch("apps.domains.messaging.services.send_welcome_messages")
    def test_json_bulk_create_reports_active_duplicate_without_new_account(self, send_mock):
        from apps.domains.students.models import Student
        from apps.domains.students.services import create_student_account

        existing = create_student_account(
            tenant=self.tenant,
            password="stud1234",
            student_data={
                "name": "JSON중복학생",
                "ps_number": "REGSAFE-BULK-1",
                "phone": "01077778900",
                "parent_phone": "01055556670",
                "omr_code": "77778900",
                "uses_identifier": False,
                "school_type": "HIGH",
                "grade": 1,
            },
        ).student
        request = self.factory.post(
            "/api/v1/students/bulk_create/",
            {
                "initial_password": "stud1234",
                "students": [
                    {
                        "name": "JSON중복학생",
                        "parent_phone": "01055556670",
                        "phone": "01077778901",
                        "school_type": "HIGH",
                        "grade": 1,
                    }
                ],
            },
            format="json",
        )
        force_authenticate(request, user=self.admin)
        request.tenant = self.tenant

        response = StudentViewSet.as_view({"post": "bulk_create"})(request)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["created"], 0)
        self.assertEqual(response.data["duplicates"][0]["student_id"], existing.id)
        self.assertEqual(
            Student.objects.filter(
                tenant=self.tenant,
                name="JSON중복학생",
                parent_phone="01055556670",
                deleted_at__isnull=True,
            ).count(),
            1,
        )
        send_mock.assert_not_called()

    @patch("apps.domains.messaging.services.send_welcome_messages")
    def test_bulk_resolve_delete_recreate_stages_parent_notice(self, send_mock):
        from apps.domains.students.models import Student
        from apps.domains.students.services import create_student_account, soft_delete_student

        old_student = create_student_account(
            tenant=self.tenant,
            password="oldpass123",
            student_data={
                "name": "삭제재생성대상",
                "ps_number": "REGSAFE-DEL-1",
                "phone": "01077778902",
                "parent_phone": "01055556671",
                "omr_code": "77778902",
                "uses_identifier": False,
                "school_type": "HIGH",
                "grade": 1,
            },
        ).student
        soft_delete_student(old_student, tenant=self.tenant)
        request = self.factory.post(
            "/api/v1/students/bulk_resolve_conflicts/",
            {
                "initial_password": "newpass123",
                "resolutions": [
                    {
                        "row": 1,
                        "student_id": old_student.id,
                        "action": "delete",
                        "student_data": {
                            "name": "삭제재생성대상",
                            "parent_phone": "01055556671",
                            "phone": "01077778903",
                            "school_type": "HIGH",
                            "grade": 1,
                        },
                    }
                ],
            },
            format="json",
        )
        force_authenticate(request, user=self.admin)
        request.tenant = self.tenant

        response = StudentViewSet.as_view({"post": "bulk_resolve_conflicts"})(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["created"], 1)
        self.assertEqual(response.data["failed"], [])
        self.assertFalse(Student.objects.filter(id=old_student.id).exists())
        self.assertTrue(
            Student.objects.filter(
                tenant=self.tenant,
                name="삭제재생성대상",
                phone="01077778903",
                deleted_at__isnull=True,
            ).exists()
        )
        send_mock.assert_not_called()
        replacement = Student.objects.get(
            tenant=self.tenant,
            name="삭제재생성대상",
            phone="01077778903",
        )
        self._assert_notice_loginable(replacement, "parent")

    def test_bulk_resolve_delete_recreate_failure_keeps_deleted_student(self):
        from apps.domains.students.models import Student
        from apps.domains.students.services import create_student_account, soft_delete_student

        old_student = create_student_account(
            tenant=self.tenant,
            password="oldpass123",
            student_data={
                "name": "롤백대상",
                "ps_number": "REGSAFE-ROLL-1",
                "phone": "01077778904",
                "parent_phone": "01055556672",
                "omr_code": "77778904",
                "uses_identifier": False,
                "school_type": "HIGH",
                "grade": 1,
            },
        ).student
        soft_delete_student(old_student, tenant=self.tenant)
        request = self.factory.post(
            "/api/v1/students/bulk_resolve_conflicts/",
            {
                "initial_password": "newpass123",
                "resolutions": [
                    {
                        "row": 1,
                        "student_id": old_student.id,
                        "action": "delete",
                        "student_data": {
                            "name": "롤백대상",
                            "parent_phone": "not-a-phone",
                            "phone": "01077778905",
                            "school_type": "HIGH",
                            "grade": 1,
                        },
                    }
                ],
            },
            format="json",
        )
        force_authenticate(request, user=self.admin)
        request.tenant = self.tenant

        response = StudentViewSet.as_view({"post": "bulk_resolve_conflicts"})(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["created"], 0)
        self.assertEqual(len(response.data["failed"]), 1)
        old_student.refresh_from_db()
        self.assertIsNotNone(old_student.deleted_at)
        self.assertTrue(Student.objects.filter(id=old_student.id).exists())
