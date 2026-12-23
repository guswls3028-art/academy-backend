from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Program, Tenant, TenantMembership
from apps.core.services.student_home import HOME_DEFAULTS

HOME = "/api/v1/core/program/student-home/"
PROGRAM = "/api/v1/core/program/"
DESIGN = {"accent": "green", "font_family": "serif", "text_size": "extra_large", "shortcuts": "list"}


class StudentHomeSettingsTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(code="qa-home-1", name="QA")
        self.other = Tenant.objects.create(code="qa-home-2", name="QA2")
        self.program, _ = Program.objects.update_or_create(
            tenant=self.tenant, defaults={"ui_config": {"window_title": "기존 제목"}},
        )
        self.staff = get_user_model().objects.create_user(username="qa-home-staff")
        TenantMembership.ensure_active(tenant=self.tenant, user=self.staff, role="teacher")

    def call(self, *, route=HOME, tenant=None, user=None, method="get", data=None, status=200, anonymous=False):
        request = getattr(APIRequestFactory(), method)(route, data=data, format="json")
        request.tenant = tenant or self.tenant
        if not anonymous:
            force_authenticate(request, user=user or self.staff)
        response = resolve(route).func(request)
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def test_save_bootstrap_partial_program_update_and_reset(self):
        version = self.call()["version"]
        self.assertNotIn("student_home", self.call(route=PROGRAM, anonymous=True)["ui_config"])
        Program.objects.filter(pk=self.program.pk).update(
            ui_config={"window_title": "동시 수정"}, cancel_at_period_end=True,
        )
        saved = self.call(method="put", data={"expected_version": version, "settings": DESIGN})
        self.assertEqual(self.call(), saved)
        self.assertEqual(
            self.call(route=PROGRAM, anonymous=True)["ui_config"], {"window_title": "동시 수정", "student_home": DESIGN},
        )
        self.call(route=PROGRAM, method="patch", data={"ui_config": {"login_title": "새 제목"}})
        self.assertEqual(self.call(), saved)
        conflict = self.call(method="put", data={"expected_version": version, "settings": HOME_DEFAULTS}, status=409)
        self.assertEqual(conflict["code"], "settings_conflict")
        self.assertEqual(self.call(), saved)
        reset = self.call(method="put", data={"expected_version": saved["version"], "settings": HOME_DEFAULTS})
        self.assertEqual(reset["settings"], HOME_DEFAULTS)
        self.program.refresh_from_db()
        self.assertEqual(self.program.ui_config, {"login_title": "새 제목"})
        self.assertTrue(self.program.cancel_at_period_end)

    def test_cross_tenant_version_role_and_missing_program(self):
        other, _ = Program.objects.update_or_create(tenant=self.other, defaults={"ui_config": {}})
        payload = {"expected_version": self.call()["version"], "settings": DESIGN}
        self.call(tenant=self.other, status=403)
        self.call(tenant=self.other, method="put", data=payload, status=403)
        TenantMembership.ensure_active(tenant=self.other, user=self.staff, role="owner")
        self.call(tenant=self.other, method="put", data=payload, status=409)
        self.assertEqual(self.call(tenant=self.other)["settings"], HOME_DEFAULTS)
        other.delete()
        self.call(tenant=self.other, status=404)
        self.assertFalse(Program.objects.filter(tenant=self.other).exists())
        for role in ("student", "parent", "teacher"):
            TenantMembership.objects.filter(tenant=self.tenant, user=self.staff).update(role=role, is_active=role != "teacher")
            self.call(status=403)
            self.call(method="put", data=payload, status=403)

    def test_reject_invalid_nested_and_generic_writes_then_recover(self):
        before = self.call()
        payload = {"expected_version": before["version"], "settings": DESIGN}
        for invalid in (
            {**DESIGN, "accent": "red;display:none"}, {**DESIGN, "shortcuts": ["hide"]},
            {**DESIGN, "text_size": 100}, {**DESIGN, "font_family": "url(webfont)"},
            {**DESIGN, "html": "<iframe>"}, {}, None, [],
        ):
            self.call(method="put", data={**payload, "settings": invalid}, status=400)
        self.call(method="put", data={**payload, "tenant_id": self.other.pk}, status=400)
        self.call(route=PROGRAM, method="patch", data={"ui_config": {"student_home": DESIGN}}, status=400)
        self.assertEqual(self.call(), before)
        self.program.ui_config = {"student_home": {"accent": "<script>"}, "login_title": "QA"}
        self.program.save(update_fields=["ui_config"])
        self.assertEqual(self.call(route=PROGRAM, anonymous=True)["ui_config"], {"login_title": "QA"})
        self.assertEqual(self.call()["settings"], HOME_DEFAULTS)
        self.call(method="put", data={**payload, "expected_version": self.call()["version"]})
        self.assertEqual(self.call()["settings"], DESIGN)
