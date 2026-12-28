from __future__ import annotations

from datetime import datetime, timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.billing.views import AdminDashboardView
from apps.core.models import Program, Tenant


@override_settings(BILLING_EXEMPT_TENANT_IDS=set())
class AdminDashboardMetricTests(TestCase):
    def test_metrics_exclude_inactive_tenant_and_program(self):
        active = Tenant.objects.create(code="billing-mrr-active", name="Active", is_active=True)
        closed = Tenant.objects.create(code="billing-mrr-closed", name="Closed", is_active=False)
        program_off = Tenant.objects.create(code="billing-mrr-off", name="Off", is_active=True)
        for tenant in (active, closed, program_off):
            tenant.program.subscription_status = "active"
            tenant.program.save(update_fields=["subscription_status"])
        program_off.program.is_active = False
        program_off.program.save(update_fields=["is_active"])
        user = get_user_model().objects.create_superuser(
            username="billing-dashboard-admin",
            password="test1234",
            tenant=active,
        )
        request = APIRequestFactory().get("/api/v1/billing/admin/dashboard/")
        force_authenticate(request, user=user)

        response = AdminDashboardView.as_view()(request)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["mrr"], active.program.billing_monthly_price)
        self.assertEqual(response.data["total_tenants"], 1)
        self.assertEqual(response.data["status_counts"], {"active": 1})

    def test_mrr_counts_approved_legacy_price_and_excludes_standard_price_mismatch(self):
        approved = Tenant.objects.create(code="billing-approved", name="Approved", is_active=True)
        mismatch = Tenant.objects.create(code="billing-mismatch", name="Mismatch", is_active=True)
        for tenant, price in ((approved, 145_000), (mismatch, 180_000)):
            Program.objects.filter(tenant=tenant).update(
                created_at=datetime(2026, 9, 1, tzinfo=dt_timezone.utc),
                uses_legacy_contract_price=True,
                monthly_price=price,
                subscription_status="active",
            )
        user = get_user_model().objects.create_superuser(
            username="billing-contract-admin", tenant=approved,
        )
        request = APIRequestFactory().get("/api/v1/billing/admin/dashboard/")
        force_authenticate(request, user=user)

        response = AdminDashboardView.as_view()(request)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status_counts"], {"active": 2})
        self.assertEqual(response.data["mrr"], 145_000)
        self.assertEqual(response.data["mrr_supply_amount"], 145_000)
        self.assertEqual(response.data["mrr_tax_amount"], 14_000)
        self.assertEqual(response.data["mrr_total_amount"], 159_000)
