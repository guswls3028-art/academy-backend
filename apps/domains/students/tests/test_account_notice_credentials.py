from threading import Event, Thread
from unittest import skipUnless
from django.db import connection, connections, transaction
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantDomain, TenantMembership, PendingPasswordReset
from apps.core.services.account_credentials import account_notice_password
from apps.core.services.initial_password_policy import initial_password, password_settings, save_password_settings
from apps.core.services.password import change_password, consume_pending_password_reset, create_pending_password_reset, pending_password_reset_matches
from apps.domains.students.services.creation import create_student_account
from apps.domains.students.services.account_notice import _decrypt, dispatch_pending_account_notice
from apps.domains.students.services.account_notifications import send_parent_account_credentials_notice
from apps.domains.students.views.student_views import StudentViewSet
from apps.domains.students.views.initial_password_settings import InitialPasswordSettingsView


class AccountNoticeCredentialTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="초기 비밀번호 QA", code="passwordqa")
        TenantDomain.objects.filter(tenant=self.tenant, is_primary=True).update(is_primary=False)
        TenantDomain.objects.create(tenant=self.tenant, host="passwordqa.test", is_primary=True)
        self.client = APIClient(HTTP_HOST="passwordqa.test")
        self.factory = APIRequestFactory()
        self.admin = get_user_model().objects.create_user(username="passwordqa-admin", password="admin1234", tenant=self.tenant, is_staff=True)
        TenantMembership.ensure_active(tenant=self.tenant, user=self.admin, role="owner")

    def create(self, suffix="01", **kwargs):
        if not any(key in kwargs for key in ("password", "password_mode", "password_hash")) and password_settings(self.tenant)["student_mode"] is None:
            kwargs["password_mode"] = "random"
        if not any(key in kwargs for key in ("parent_password", "parent_password_mode")):
            kwargs["parent_password_mode"] = "random"
        return create_student_account(tenant=self.tenant, student_data={"name": f"학생{suffix}", "ps_number": f"student{suffix}", "phone": f"010778899{suffix}", "parent_phone": "01033445566"}, **kwargs)

    def usable(self, user, password):
        self.assertTrue(user.check_password(password) or pending_password_reset_matches(user, password))
        self.assertGreaterEqual(len(password), 4)
        self.assertNotIn(password, ("변경되지 않음", "가입 신청 시 입력한 비밀번호"))

    def test_new_student_and_parent_use_their_own_phone_suffix(self):
        result = self.create(password_mode="phone_last4", parent_password_mode="phone_last4")
        self.assertTrue(result.user.check_password("9901"))
        self.assertTrue(result.parent.user.check_password("5566"))
        self.assertEqual(_decrypt(result.student.pending_account_notice_student_password_ciphertext), "9901")
        self.assertEqual(_decrypt(result.student.pending_account_notice_parent_password_ciphertext), "5566")

    def test_direct_creation_verifies_both_notices_at_storage_and_locked_staging_only(self):
        with (
            patch("apps.core.services.account_credentials.check_password",
                  wraps=check_password) as verify,
            patch("apps.domains.students.services.creation.account_notice_password",
                  wraps=account_notice_password) as prior,
            patch("apps.domains.students.services.account_notice.account_notice_password",
                  wraps=account_notice_password) as staging,
        ):
            result = self.create(password_mode="random")
        self.assertEqual(prior.call_count, 0)
        self.assertCountEqual(
            [c.args[0].pk for c in staging.call_args_list],
            [result.user.pk, result.parent.user_id],
        )
        for user in (result.user, result.parent.user):
            self.assertEqual(sum(c.args[1] == user.password for c in verify.call_args_list), 2)
        result.student.refresh_from_db()
        parent_notice = _decrypt(result.student.pending_account_notice_parent_password_ciphertext)
        self.assertEqual(result.parent_password_for_notice, parent_notice)
        self.assertTrue(result.parent.user.check_password(parent_notice))
        self.assertTrue(result.user.check_password(
            _decrypt(result.student.pending_account_notice_student_password_ciphertext),
        ))

    def test_excel_pair_checks_overlap_on_locked_values_and_retain_both_storage_checks(self):
        from threading import Barrier, get_ident
        from apps.domains.students.services.account_notice import stage_pending_account_notice

        origin = {"account_notice_origin_type": "excel_import", "account_notice_origin_id": "synthetic"}
        with patch("apps.core.services.account_credentials.check_password", wraps=check_password) as verify:
            result = self.create(password="student-one", parent_password="family-one", **origin)
        for user in (result.user, result.parent.user):
            self.assertEqual(sum(c.args[1] == user.password for c in verify.call_args_list), 2)
        barrier = Barrier(2, timeout=10)
        threads = set()

        def simultaneous(raw, encoded):
            threads.add(get_ident())
            barrier.wait()
            return check_password(raw, encoded)

        with patch("apps.core.services.account_credentials.check_password", side_effect=simultaneous):
            stage_pending_account_notice(
                student=result.student, student_password="student-one", parent_password="family-one",
                origin_type="excel_import", origin_id="synthetic",
            )
        self.assertEqual(len(threads), 2)
        self.assertIn(get_ident(), threads)
        result.student.refresh_from_db()
        self.usable(result.user, _decrypt(result.student.pending_account_notice_student_password_ciphertext))
        self.usable(result.parent.user, _decrypt(result.student.pending_account_notice_parent_password_ciphertext))

    def test_excel_pair_recovers_stale_input_missing_notice_and_unavailable_thread(self):
        from apps.domains.students.services.account_notice import stage_pending_account_notice

        result = self.create(password="student-one", parent_password="family-one")
        args = dict(student=result.student, student_password="student-one", parent_password="family-one",
                    origin_type="excel_import", origin_id="synthetic")
        with patch("concurrent.futures.ThreadPoolExecutor.submit", side_effect=RuntimeError("unavailable")):
            stage_pending_account_notice(**args)
        stage_pending_account_notice(**{**args, "parent_password": "stale"})
        result.student.refresh_from_db()
        self.assertEqual(_decrypt(result.student.pending_account_notice_parent_password_ciphertext), "family-one")
        get_user_model().objects.filter(pk=result.user.pk).update(account_notice_password_ciphertext="")
        stage_pending_account_notice(**args)
        result.user.refresh_from_db()
        self.assertTrue(result.user.account_notice_password_ciphertext)
        self.assertFalse(PendingPasswordReset.objects.filter(tenant=self.tenant).exists())

    def test_excel_pair_preserves_pending_notice_and_falls_back_after_expiry(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.domains.students.services.account_notice import stage_pending_account_notice

        result = self.create(password="student-one", parent_password="family-one")
        create_pending_password_reset(result.user, "temporary-student")
        args = dict(student=result.student, student_password="temporary-student", parent_password="family-one",
                    origin_type="excel_import", origin_id="synthetic")
        stage_pending_account_notice(**args)
        self.assertEqual(_decrypt(result.student.pending_account_notice_student_password_ciphertext), "temporary-student")
        PendingPasswordReset.objects.filter(user=result.user).update(expires_at=timezone.now() - timedelta(minutes=1))
        stage_pending_account_notice(**args)
        self.assertEqual(_decrypt(result.student.pending_account_notice_student_password_ciphertext), "student-one")
        result.user.refresh_from_db()
        self.assertTrue(result.user.check_password("student-one"))

    def test_excel_pair_refuses_inactive_locked_user_and_foreign_tenant(self):
        from apps.core.services.account_credentials import current_notice_pair_matches
        from apps.domains.students.services.account_notice import stage_pending_account_notice

        result = self.create(password="student-one", parent_password="family-one")
        self.assertFalse(current_notice_pair_matches(
            tenant_id=self.tenant.pk + 1, student=result.user, student_password="student-one",
            parent=result.parent.user, parent_password="family-one",
        ))
        get_user_model().objects.filter(pk=result.user.pk).update(is_active=False)
        with self.assertRaises(ValueError):
            stage_pending_account_notice(student=result.student, student_password="student-one",
                                         parent_password="family-one", origin_type="excel_import", origin_id="refused")
        result.student.refresh_from_db()
        self.assertNotEqual(result.student.pending_account_notice_origin_id, "refused")

    def test_excel_pair_error_aborts_the_new_accounts(self):
        from threading import get_ident

        caller = get_ident()

        def verify(raw, encoded):
            if get_ident() != caller:
                raise RuntimeError("verification failed")
            return check_password(raw, encoded)

        accounts = get_user_model().objects.filter(tenant=self.tenant)
        before = set(accounts.values_list("pk", flat=True))
        with patch("apps.core.services.account_credentials.check_password", side_effect=verify):
            with self.assertRaisesRegex(RuntimeError, "verification failed"):
                self.create(password="student-one", parent_password="family-one",
                            account_notice_origin_type="excel_import", account_notice_origin_id="synthetic")
        self.assertEqual(set(accounts.values_list("pk", flat=True)), before)

    def test_single_registration_accepts_independent_explicit_passwords_without_trimming(self):
        request = self.factory.post("/api/v1/students/", {"name": "단건학생", "phone": "01077889901", "parent_phone": "01033445566", "initial_password": " student1234 ", "parent_initial_password": " parent5678 ", "school_type": "HIGH", "grade": 1}, format="json")
        request.tenant = self.tenant
        force_authenticate(request, user=self.admin)
        response = StudentViewSet.as_view({"post": "create"})(request)
        self.assertEqual(response.status_code, 201, response.data)
        from apps.domains.students.models import Student
        student = Student.objects.get(pk=response.data["id"])
        self.assertTrue(student.user.check_password(" student1234 "))
        self.assertTrue(student.parent.user.check_password(" parent5678 "))
        self.assertNotIn("account_notice_password_ciphertext", str(response.data))

    def test_missing_choices_fail_without_graph_then_explicit_random_recovers_and_logs_in(self):
        from apps.domains.students.models import Student
        from apps.support.students.lifecycle_dependencies import find_parent_account
        before = (get_user_model().objects.count(), Student.objects.count(), TenantMembership.objects.count())
        payload = {"name": "선택복구학생", "parent_phone": "01033445566", "school_type": "HIGH", "grade": 1}
        for choices in ({}, {"initial_password_mode": "phone_last4", "parent_initial_password_mode": "phone_last4"}, {"initial_password_mode": "random"}):
            request = self.factory.post("/api/v1/students/", {**payload, **choices}, format="json")
            request.tenant = self.tenant
            force_authenticate(request, user=self.admin)
            response = StudentViewSet.as_view({"post": "create"})(request)
            self.assertEqual(response.status_code, 400, response.data)
            self.assertEqual((get_user_model().objects.count(), Student.objects.count(), TenantMembership.objects.count()), before)
            self.assertIsNone(find_parent_account(tenant=self.tenant, parent_phone=payload["parent_phone"]))
        request = self.factory.post("/api/v1/students/", {**payload, "initial_password_mode": "random", "parent_initial_password_mode": "random"}, format="json")
        request.tenant = self.tenant
        force_authenticate(request, user=self.admin)
        response = StudentViewSet.as_view({"post": "create"})(request)
        self.assertEqual(response.status_code, 201, response.data)
        student = Student.objects.get(pk=response.data["id"])
        for user in (student.user, student.parent.user):
            password = account_notice_password(user)
            self.assertRegex(password, r"^\d{6}$")
            self.assertTrue(user.check_password(password))
            self.client.credentials()
            login = self.client.post("/api/v1/token/", {"username": user.phone or student.ps_number, "password": password}, format="json")
            self.assertEqual(login.status_code, 200, login.data)
            self.client.credentials(HTTP_AUTHORIZATION="Bearer " + login.data["access"])
            self.assertEqual(self.client.get("/api/v1/core/me/").status_code, 200)
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.account_password_policy, {})

    def test_existing_parent_is_reused_without_resolving_unset_parent_policy(self):
        first = self.create(password="first-student", parent_password=" keep parent ")
        original_hash = first.parent.user.password
        second = create_student_account(tenant=self.tenant, password="second-student", student_data={"name": "둘째학생", "ps_number": "sibling-no-default", "parent_phone": "01033445566"})
        self.assertEqual(second.parent.pk, first.parent.pk)
        first.parent.user.refresh_from_db()
        self.assertEqual(first.parent.user.password, original_hash)
        self.assertTrue(first.parent.user.check_password(" keep parent "))

    def test_no_student_phone_generates_a_usable_numeric_password(self):
        result = create_student_account(tenant=self.tenant, password_mode="random", parent_password_mode="random", student_data={"name": "번호없는학생", "ps_number": "no-phone", "parent_phone": "01033445566"})
        password = _decrypt(result.student.pending_account_notice_student_password_ciphertext)
        self.assertEqual(len(password), 6)
        self.assertTrue(password.isdigit())
        self.usable(result.user, password)

    def test_existing_shared_parent_password_and_both_student_notices_remain_usable(self):
        first = self.create(password="first1234", parent_password="family5678")
        second = self.create("02", password="second1234", parent_password="must-not-replace")
        self.assertEqual(first.parent.pk, second.parent.pk)
        second.parent.user.refresh_from_db()
        self.assertTrue(second.parent.user.check_password("family5678"))
        self.assertEqual(second.parent_password_for_notice, "family5678")
        with patch("apps.domains.students.services.account_notifications._send_owner_account_notice", return_value=True) as send:
            self.assertTrue(send_parent_account_credentials_notice(student=second.student))
        values = send.call_args.kwargs["replacements"]
        self.usable(second.student.user, values["학생비밀번호"])
        self.usable(second.parent.user, values["학부모비밀번호"])

    def test_sibling_creation_recovers_a_legacy_parent_notice_without_replacing_the_login(self):
        first = self.create(parent_password="original-parent")
        parent_user = first.parent.user
        original_hash = parent_user.password
        parent_user.account_notice_password_ciphertext = ""
        parent_user.save(update_fields=["account_notice_password_ciphertext"])

        second = self.create("02", parent_password="must-not-replace")
        self.assertFalse(second.parent_credentials_initialized)
        self.assertEqual(second.parent.user_id, parent_user.pk)
        parent_user.refresh_from_db()
        self.assertEqual(parent_user.password, original_hash)
        second.student.refresh_from_db()
        staged = _decrypt(second.student.pending_account_notice_parent_password_ciphertext)
        self.assertEqual(second.parent_password_for_notice, staged)
        self.assertTrue(pending_password_reset_matches(parent_user, staged))

    def test_legacy_unknown_password_notice_preserves_old_login_and_reuses_pending_credential(self):
        result = self.create(password="old1234")
        result.user.account_notice_password_ciphertext = ""
        result.user.save(update_fields=["account_notice_password_ciphertext"])
        password = account_notice_password(result.user)
        result.user.refresh_from_db()
        self.assertTrue(result.user.check_password("old1234"))
        self.assertTrue(pending_password_reset_matches(result.user, password))
        self.assertEqual(account_notice_password(result.user), password)
        from datetime import timedelta
        from django.utils import timezone
        self.assertGreater(PendingPasswordReset.objects.get(user=result.user).expires_at, timezone.now() + timedelta(days=29))
        self.assertTrue(consume_pending_password_reset(result.user, password))
        self.assertTrue(result.user.check_password(password))

    def test_changed_password_replaces_stale_first_enrollment_values(self):
        result = self.create(password="before1234")
        change_password(result.user, "after5678")
        from apps.domains.enrollment.test_support import create_enrollment_fixture
        from apps.domains.lectures.test_support import create_lecture_fixture
        lecture = create_lecture_fixture(tenant=self.tenant, title="첫 수강", name="첫 수강", subject="MATH")
        create_enrollment_fixture(tenant=self.tenant, student=result.student, lecture=lecture, status="ACTIVE")
        with patch("apps.support.students.account_notice_dependencies.send_welcome_messages", return_value={"status": "enqueued", "enqueued": 2}) as send:
            response = dispatch_pending_account_notice(student_id=result.student.pk)
        self.assertEqual(response["status"], "enqueued")
        self.assertEqual(send.call_args.kwargs["student_password"], "after5678")
        result.student.refresh_from_db()
        self.assertEqual(result.student.pending_account_notice_student_password_ciphertext, "")
        self.assertEqual(account_notice_password(result.user), "after5678")

    def test_policy_saved_values_are_encrypted_and_only_affect_future_accounts(self):
        first = self.create(password="existing1234")
        save_password_settings(self.tenant, {"student_mode": "fixed", "student_fixed_password": "new5678", "parent_mode": "random"})
        self.assertNotIn("new5678", str(self.tenant.account_password_policy))
        second = self.create("02")
        self.assertTrue(second.user.check_password("new5678"))
        first.user.refresh_from_db()
        self.assertTrue(first.user.check_password("existing1234"))

    def test_ciphertext_cannot_be_replayed_for_another_tenant_or_user(self):
        first = self.create(password="private1234")
        other = Tenant.objects.create(name="다른학원", code="other-passwordqa")
        user = get_user_model().objects.create_user(username="other-user", tenant=other, password="other5678")
        first.user.refresh_from_db()
        user.account_notice_password_ciphertext = first.user.account_notice_password_ciphertext
        user.save(update_fields=["account_notice_password_ciphertext"])
        password = account_notice_password(user)
        self.assertNotEqual(password, "private1234")
        self.usable(user, password)

    def test_policy_endpoint_rejects_students_and_anonymous_users(self):
        for user in (None, self.create().user):
            request = self.factory.get("/api/v1/students/account-password-settings/")
            request.tenant = self.tenant
            if user:
                force_authenticate(request, user=user)
            response = InitialPasswordSettingsView.as_view()(request)
            self.assertIn(response.status_code, (401, 403))

    def test_public_recovery_then_account_notice_reuses_the_delivered_pending_password(self):
        result = self.create(password="original-password")
        result.user.account_notice_password_ciphertext = ""
        result.user.save(update_fields=["account_notice_password_ciphertext"])
        pending = create_pending_password_reset(result.user, "public-recovery-password")
        expires_at = pending.expires_at
        self.assertEqual(account_notice_password(result.user), "public-recovery-password")
        pending.refresh_from_db()
        self.assertEqual(pending.expires_at, expires_at)
        result.user.refresh_from_db()
        self.assertTrue(result.user.check_password("original-password"))
        self.assertTrue(pending_password_reset_matches(result.user, "public-recovery-password"))

    def test_staff_settings_api_persists_roles_and_rejects_invalid_or_foreign_updates(self):
        view = InitialPasswordSettingsView.as_view()
        data = {"student_mode": "fixed", "student_fixed_password": " student policy ", "parent_mode": "phone_last4"}
        request = self.factory.patch("/", data, format="json")
        request.tenant = self.tenant
        force_authenticate(request, user=self.admin)
        response = view(request)
        self.assertEqual(response.status_code, 200, response.data)
        self.tenant.refresh_from_db()
        saved = dict(self.tenant.account_password_policy)
        self.assertNotIn(" student policy ", str(saved))
        request = self.factory.get("/")
        request.tenant = self.tenant
        force_authenticate(request, user=self.admin)
        self.assertEqual(view(request).data["student_fixed_password"], " student policy ")
        for data in ({"student_fixed_password": "abc"}, {"tenant_id": 999}):
            request = self.factory.patch("/", data, format="json")
            request.tenant = self.tenant
            force_authenticate(request, user=self.admin)
            self.assertEqual(view(request).status_code, 400)
            self.tenant.refresh_from_db()
            self.assertEqual(self.tenant.account_password_policy, saved)
        other = Tenant.objects.create(name="다른 학원", code="password-policy-other")
        request = self.factory.patch("/", {"student_mode": "random"}, format="json")
        request.tenant = other
        force_authenticate(request, user=self.admin)
        self.assertEqual(view(request).status_code, 403)

    def test_delivered_legacy_student_and_parent_credentials_complete_real_jwt_login(self):
        result = self.create(password="old1234", parent_password="parent5678")
        result.user.account_notice_password_ciphertext = ""
        result.user.save(update_fields=["account_notice_password_ciphertext"])
        with patch("apps.domains.students.services.account_notifications._send_owner_account_notice", return_value=True) as send:
            send_parent_account_credentials_notice(student=result.student)
        values = send.call_args.kwargs["replacements"]
        self.assertEqual(values["사이트링크"], "https://passwordqa.test")
        for username_key, password_key in (("학생아이디", "학생비밀번호"), ("학부모아이디", "학부모비밀번호")):
            self.client.credentials()
            response = self.client.post("/api/v1/token/", {"username": values[username_key], "password": values[password_key]}, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            self.client.credentials(HTTP_AUTHORIZATION="Bearer " + response.data["access"])
            self.assertEqual(self.client.get("/api/v1/core/me/").status_code, 200)



@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL row locks")
class AccountNoticeLockOrderTests(TransactionTestCase):
    def test_excel_pair_holds_both_users_and_student_during_verification(self):
        from django.db import OperationalError
        from apps.domains.students.models import Student
        from apps.domains.students.services.account_notice import stage_pending_account_notice
        from apps.core.services.account_credentials import current_notice_pair_matches

        tenant = Tenant.objects.create(name="동시 등록 QA", code="excel-pair-lock-qa")
        result = create_student_account(tenant=tenant, password="student-one", parent_password="family-one",
                                        student_data={"name": "동시등록", "ps_number": "LOCK-PAIR",
                                                      "phone": "01070001112", "parent_phone": "01080002223"})
        rows = [(get_user_model(), result.user.pk), (get_user_model(), result.parent.user_id),
                (Student, result.student.pk)]
        blocked = []

        def try_other_writer():
            try:
                for model, pk in rows:
                    try:
                        with transaction.atomic():
                            model.objects.select_for_update(nowait=True).get(pk=pk)
                    except OperationalError as exc:
                        cause = exc.__cause__
                        blocked.append(getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None))
            finally:
                connections.close_all()

        def verify(**kwargs):
            writer = Thread(target=try_other_writer)
            writer.start()
            writer.join(timeout=10)
            self.assertFalse(writer.is_alive())
            self.assertEqual(blocked, ["55P03"] * 3)
            return current_notice_pair_matches(**kwargs)

        with patch("apps.domains.students.services.account_notice.current_notice_pair_matches", side_effect=verify):
            stage_pending_account_notice(student=result.student, student_password="student-one",
                                         parent_password="family-one", origin_type="excel_import", origin_id="test")
        self.assertEqual(len(blocked), 3)

    def test_parent_notice_preserves_user_before_student_lock_order(self):
        tenant = Tenant.objects.create(name="계정 잠금 QA", code="password-lock-qa")
        result = create_student_account(tenant=tenant, password_mode="random", parent_password_mode="random", student_data={
            "name": "잠금검증", "ps_number": "LOCK-QA", "phone": "01070001111", "parent_phone": "01080002222",
        })
        student_id, user_id = result.student.pk, result.user.pk
        user_locked, notice_started = Event(), Event()
        failures = []
        delivered = []

        def lifecycle_locks():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout TO 5000")
                with transaction.atomic():
                    get_user_model().objects.select_for_update().get(pk=user_id)
                    user_locked.set()
                    if not notice_started.wait(5):
                        raise RuntimeError("notice did not start")
                    from time import sleep
                    sleep(0.2)
                    from apps.domains.students.models import Student
                    Student.objects.select_for_update().get(pk=student_id)
            except Exception as exc:
                failures.append(exc)
            finally:
                connections.close_all()

        def notice():
            try:
                from apps.domains.students.models import Student
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout TO 5000")
                notice_started.set()
                delivered.append(send_parent_account_credentials_notice(student=Student.objects.get(pk=student_id)))
            except Exception as exc:
                failures.append(exc)
            finally:
                connections.close_all()

        with patch("apps.domains.students.services.account_notifications._send_owner_account_notice", return_value=True):
            first = Thread(target=lifecycle_locks, daemon=True)
            first.start()
            self.assertTrue(user_locked.wait(5))
            second = Thread(target=notice, daemon=True)
            second.start()
            first.join(10)
            second.join(10)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(delivered, [True])


class InitialPasswordPolicyIsolationTests(TestCase):
    def test_unconfigured_tenants_do_not_infer_phone_suffix_or_persist_defaults(self):
        for code in ("movementhui", "unconfigured-password-qa"):
            with self.subTest(code=code):
                tenant = Tenant.objects.create(name=code, code=code)
                self.assertIsNone(password_settings(tenant)["student_mode"])
                self.assertIsNone(password_settings(tenant)["parent_mode"])
                with self.assertRaisesRegex(ValueError, "방식을 선택"):
                    initial_password(tenant, role="student", phone="01077889901")
                with patch("apps.core.services.initial_password_policy.generate_temp_password", side_effect=["123456", "654321"]):
                    self.assertEqual(initial_password(tenant, role="student", phone="01077889901", mode="random"), "123456")
                    self.assertEqual(initial_password(tenant, role="parent", phone="01033445566", mode="random"), "654321")
                tenant.refresh_from_db()
                self.assertEqual(tenant.account_password_policy, {})

    def test_explicit_phone_rule_and_supplied_password_override_only_the_target_role(self):
        tenant = Tenant.objects.create(name="설정 QA", code="explicit-password-qa")
        save_password_settings(tenant, {"student_mode": "fixed", "student_fixed_password": " student policy ", "parent_mode": "phone_last4"})
        saved = dict(tenant.account_password_policy)
        self.assertEqual(initial_password(tenant, role="student", phone="01077889901"), " student policy ")
        self.assertEqual(initial_password(tenant, role="parent", phone="01033445566"), "5566")
        self.assertEqual(initial_password(tenant, role="student", phone="01077889901", supplied=" direct value "), " direct value ")
        tenant.refresh_from_db()
        self.assertEqual(tenant.account_password_policy, saved)

    def test_partial_update_preserves_other_role_ciphertext_and_stale_writer_cannot_erase_it(self):
        tenant = Tenant.objects.create(name="부분 설정 QA", code="partial-password-qa")
        stale = Tenant.objects.get(pk=tenant.pk)
        save_password_settings(tenant, {"parent_mode": "fixed", "parent_fixed_password": " parent policy "})
        parent_ciphertext = tenant.account_password_policy["parent_fixed_password"]
        save_password_settings(stale, {"student_mode": "phone_last4"})
        tenant.refresh_from_db()
        policy = password_settings(tenant)
        self.assertEqual(policy["student_mode"], "phone_last4")
        self.assertEqual(policy["parent_mode"], "fixed")
        self.assertEqual(policy["parent_fixed_password"], " parent policy ")
        self.assertEqual(tenant.account_password_policy["parent_fixed_password"], parent_ciphertext)
        self.assertEqual(initial_password(tenant, role="parent", phone="01033445566"), " parent policy ")

    def test_setting_one_tenant_keeps_other_policies_and_existing_user_hashes_exact(self):
        target = Tenant.objects.create(name="대상 설정 QA", code="target-password-qa")
        other = Tenant.objects.create(name="다른 설정 QA", code="other-policy-qa")
        untouched = Tenant.objects.create(name="미설정 QA", code="untouched-policy-qa")
        save_password_settings(other, {"student_mode": "fixed", "student_fixed_password": "other policy", "parent_mode": "random"})
        other_before = dict(other.account_password_policy)
        user = get_user_model().objects.create_user(username="kept-policy-user", password="existing password", tenant=other)
        hash_before = user.password
        save_password_settings(target, {"student_mode": "phone_last4", "parent_mode": "phone_last4"})
        other.refresh_from_db()
        untouched.refresh_from_db()
        user.refresh_from_db()
        self.assertEqual(other.account_password_policy, other_before)
        self.assertEqual(untouched.account_password_policy, {})
        self.assertEqual(user.password, hash_before)
        self.assertEqual(initial_password(other, role="student", phone="01077889901"), "other policy")
