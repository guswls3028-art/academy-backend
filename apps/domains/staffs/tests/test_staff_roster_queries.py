from datetime import date, time

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory

from academy.adapters.db.django.repositories_teachers import teacher_create
from apps.core.models import Tenant, TenantMembership
from apps.domains.staffs.models import Staff, StaffWorkType, WorkRecord, WorkType
from apps.domains.staffs.views import StaffViewSet


class StaffRosterQueriesTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="명부", code="roster")
        self.other = Tenant.objects.create(name="별도", code="roster-other")
        self.owner = self.account("owner", "owner")
        self.work = WorkType.objects.create(
            tenant=self.tenant, name="관리", base_hourly_wage=13000,
        )

    def account(self, name, role, *, active=True):
        user = get_user_model().objects.create_user(username=name)
        TenantMembership.objects.create(
            tenant=self.tenant, user=user, role=role, is_active=active,
        )
        return user

    def roster(self, action="list", **params):
        request = APIRequestFactory().get("/staffs/", params)
        request.tenant = self.tenant
        request.user = self.owner
        with CaptureQueriesContext(connection) as queries:
            response = StaffViewSet.as_view({"get": action})(request)
            self.assertEqual(response.status_code, 200, response.data)
        return response.data, len(queries)

    def start(self, staff, work_type=None):
        return WorkRecord.objects.create(
            tenant=self.tenant, staff=staff, work_type=work_type or self.work,
            date=date(2026, 12, 1), start_time=time(9, 5, 1),
            resolved_hourly_wage=13000, break_total_seconds=125,
        )

    def test_missing_active_memberships_cost_no_per_staff_queries(self):
        for i in range(25):
            user = self.account(f"former-{i}", "teacher", active=False)
            TenantMembership.objects.create(tenant=self.other, user=user, role="admin")
            employee = Staff.objects.create(
                tenant=self.tenant, name=f"직원{i:02}", user=user, is_manager=True,
            )
            StaffWorkType.objects.create(tenant=self.tenant, staff=employee, work_type=self.work)

        first, one = self.roster(page_size=1)
        all_rows, many = self.roster(page_size=25)
        self.assertEqual(first["count"], 25)
        self.assertEqual(first["results"], all_rows["results"][:1])
        self.assertEqual(len(all_rows["results"]), 25)
        for row in all_rows["results"]:
            self.assertEqual(row["account_role"], "NONE")
            self.assertFalse(row["can_manage_staff"])
            self.assertEqual(row["staff_work_types"][0]["effective_hourly_wage"], 13000)
        self.assertEqual(many, one)

    def test_legacy_role_ambiguity_is_checked_across_pages_within_one_tenant(self):
        teacher_create(tenant=self.tenant, name="이름", phone="")
        original = Staff.objects.create(tenant=self.tenant, name="이름")
        Staff.objects.create(tenant=self.other, name="이름")
        before, _ = self.roster(page_size=1)
        self.assertEqual(before["results"][0]["role"], "TEACHER")
        Staff.objects.create(tenant=self.tenant, name="이름")
        self.start(original)
        after, _ = self.roster(page_size=1)
        self.assertEqual(after["results"][0]["role"], "ASSISTANT")
        header, _ = self.roster("currently_working")
        self.assertEqual(header[0]["role"], "ASSISTANT")

    def test_header_reads_active_roles_and_open_shifts_without_extra_lookups(self):
        empty, idle = self.roster("currently_working")
        self.assertEqual(empty, [])
        for user in (self.owner, self.account("teacher", "teacher"), self.account("aide", "staff")):
            self.start(Staff.objects.create(tenant=self.tenant, name=user.username, user=user))
        header, active = self.roster("currently_working")
        self.assertEqual({row["staff_name"]: row["role"] for row in header}, {
            "teacher": "TEACHER", "aide": "ASSISTANT", "owner": "owner",
        })
        for row in header:
            self.assertEqual(row["work_type_name"], "관리")
            self.assertEqual(row["started_at"], "09:05:01")
            self.assertEqual(row["break_total_seconds"], 125)
        page, _ = self.roster()
        self.assertEqual(page["owner"]["role"], "OWNER")
        self.assertEqual({row["account_role"] for row in page["results"]}, {"TEACHER", "STAFF"})
        self.assertEqual(active, idle + 1)

        # The clock header is not paginated, even beyond the directory's default page size.
        users = get_user_model().objects.bulk_create([
            get_user_model()(username=f"clock-{i}") for i in range(100)
        ])
        TenantMembership.objects.bulk_create([
            TenantMembership(tenant=self.tenant, user=user, role="teacher") for user in users
        ])
        staff = Staff.objects.bulk_create([
            Staff(tenant=self.tenant, user=user, name=user.username) for user in users
        ])
        WorkRecord.objects.bulk_create([
            WorkRecord(
                tenant=self.tenant, staff=person, work_type=self.work,
                date=date(2026, 12, 1), start_time=time(9), resolved_hourly_wage=13000,
            )
            for person in staff
        ])
        larger, queries = self.roster("currently_working")
        self.assertEqual(queries, active)
        self.assertEqual(len(larger), 103)
        self.assertEqual(sum(row["role"] == "TEACHER" for row in larger), 101)

    def test_invalid_foreign_staff_or_work_type_is_excluded_from_rosters(self):
        foreign = WorkType.objects.create(tenant=self.other, name="별도", base_hourly_wage=20000)
        local_staff = Staff.objects.create(tenant=self.tenant, name="직원")
        other_staff = Staff.objects.create(tenant=self.other, name="다른 직원")
        valid = Staff.objects.create(tenant=self.tenant, name="정상 배정")
        StaffWorkType.objects.create(tenant=self.tenant, staff=valid, work_type=self.work)
        StaffWorkType.objects.create(tenant=self.tenant, staff=local_staff, work_type=foreign)
        StaffWorkType.objects.create(tenant=self.other, staff=local_staff, work_type=self.work)
        self.start(other_staff)
        self.start(local_staff, foreign)
        self.start(valid)
        page, _ = self.roster()
        header, _ = self.roster("currently_working")
        types = {row["id"]: row["staff_work_types"] for row in page["results"]}
        self.assertEqual(set(types), {local_staff.pk, valid.pk})
        self.assertEqual(types[local_staff.pk], [])
        self.assertEqual(types[valid.pk][0]["work_type"]["id"], self.work.pk)
        self.assertEqual([row["staff_id"] for row in header], [valid.pk])
        request = APIRequestFactory().get(f"/staffs/{local_staff.pk}/")
        request.tenant = self.tenant
        request.user = self.owner
        detail = StaffViewSet.as_view({"get": "retrieve"})(request, pk=local_staff.pk)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["staff_work_types"], [])
