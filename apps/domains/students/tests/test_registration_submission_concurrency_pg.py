from __future__ import annotations

import secrets
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test import Client, TransactionTestCase, override_settings
from rest_framework_simplejwt.tokens import AccessToken

from apps.core.models import Tenant, TenantMembership
from apps.domains.students.models import Student, StudentRegistrationRequest


pytestmark = pytest.mark.django_db(transaction=True)


@override_settings(
    ALLOWED_HOSTS=["api.hakwonplus.com", "testserver"],
    TENANT_HEADER_CODE_ALLOWED_HOSTS=("api.hakwonplus.com",),
    MIDDLEWARE=[
        "apps.core.middleware.safe_method_write.SafeMethodDatabaseWriteMiddleware",
        "apps.core.middleware.tenant.TenantMiddleware",
    ],
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
)
class RegistrationSubmissionConcurrencyPostgresTests(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        if connection.vendor != "postgresql":
            raise unittest.SkipTest("Registration submission locks require PostgreSQL.")
        super().setUpClass()

    def setUp(self):
        self.tenant = Tenant.objects.create(
            name="동시 등록 검증 학원",
            code="qa-registration-submission",
            account_password_policy={"parent_mode": "phone_last4"},
            student_registration_auto_approve=False,
            is_active=True,
        )
        self.headers = {
            "HTTP_HOST": "api.hakwonplus.com",
            "HTTP_X_TENANT_CODE": self.tenant.code,
        }

    def _assert_serialized_posts(self, path, payload, *, model, conflict):
        # Pause before the first INSERT, while the duplicate check is complete
        # but no competing request can see the new row. Observe the real blocker.
        insert = f"INSERT INTO {connection.ops.quote_name(model._meta.db_table)} "
        before_insert = threading.Event()
        release = threading.Event()
        pids = {}

        def post(label):
            def observe(execute, sql, params, many, context):
                pids[label] = context["connection"].connection.info.backend_pid
                if label == "first" and sql.startswith(insert):
                    before_insert.set()
                    if not release.wait(20):
                        raise TimeoutError("First registration was not released.")
                return execute(sql, params, many, context)

            close_old_connections()
            try:
                with connection.execute_wrapper(observe):
                    response = Client(raise_request_exception=False).post(
                        path, data=payload, content_type="application/json", **self.headers,
                    )
                code = response.json().get("code") if response.status_code == 409 else None
                return response.status_code, code
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(post, "first")
            try:
                self.assertTrue(before_insert.wait(10), "First POST never reached the insert.")
                second = pool.submit(post, "second")
                deadline = time.monotonic() + 10
                blocked = False
                with connection.cursor() as cursor:
                    while not second.done() and time.monotonic() < deadline:
                        if "second" in pids:
                            cursor.execute(
                                "SELECT %s = ANY(pg_blocking_pids(%s))",
                                [pids["first"], pids["second"]],
                            )
                            if cursor.fetchone()[0]:
                                blocked = True
                                break
                        time.sleep(0.02)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=15), (201, None))
            self.assertEqual(second.result(timeout=15), (409, conflict))
            self.assertTrue(blocked, "The two POSTs did not contend for the same identity.")

    def test_public_signup_keeps_one_pending_request(self):
        password = secrets.token_urlsafe(24)
        self._assert_serialized_posts(
            "/api/v1/students/registration_requests/",
            {
                "name": "동시가입학생", "username": "qa-submission-student",
                "initial_password": password, "password_confirmation": password,
                "parent_phone": "01075552222", "phone": "01075551111",
                "school_type": "HIGH", "high_school": "검증고",
                "origin_middle_school": "검증중", "grade": 1,
                "gender": "M", "address": "서울",
            },
            model=StudentRegistrationRequest,
            conflict="registration_pending",
        )
        requests = StudentRegistrationRequest.objects.filter(tenant=self.tenant)
        self.assertEqual(requests.count(), 1)
        self.assertTrue(requests.filter(
            status=StudentRegistrationRequest.PENDING, student__isnull=True,
        ).exists())
        self.assertFalse(Student.objects.filter(tenant=self.tenant).exists())

    def test_admin_auto_id_keeps_one_student_and_membership(self):
        actor = get_user_model().objects.create_user(
            username="qa-submission-admin", tenant=self.tenant,
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=actor, role="admin")
        token = AccessToken.for_user(actor)
        token["tenant_id"] = self.tenant.pk
        token["token_version"] = actor.token_version
        self.headers["HTTP_AUTHORIZATION"] = "Bearer " + str(token)
        self._assert_serialized_posts(
            "/api/v1/students/",
            {
                "name": "자동부여학생", "parent_phone": "01075553333", "no_phone": True,
                "initial_password_mode": "fixed", "initial_password": secrets.token_urlsafe(24),
                "parent_initial_password_mode": "phone_last4",
            },
            model=Student,
            conflict="duplicate_student",
        )
        students = Student.objects.filter(tenant=self.tenant)
        self.assertEqual(students.count(), 1)
        student = students.get()
        self.assertTrue(student.ps_number)
        self.assertTrue(student.uses_identifier)
        memberships = TenantMembership.objects.filter(tenant=self.tenant, role="student")
        self.assertEqual(memberships.count(), 1)
        self.assertTrue(memberships.filter(user=student.user, is_active=True).exists())
