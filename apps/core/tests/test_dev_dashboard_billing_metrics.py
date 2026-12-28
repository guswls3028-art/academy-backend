from __future__ import annotations

from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import OpsAuditLog, Program, Tenant, TenantMembership
from apps.core.views.dev_dashboard import DevDashboardSummaryView


@override_settings(BILLING_EXEMPT_TENANT_IDS=set(), OWNER_TENANT_ID=None)
class DevDashboardBillingMetricTests(TestCase):
    def test_latest_full_check_excludes_probes_partial_runs_and_error_details(self):
        platform = Tenant.objects.create(code="qa-check-owner", name="QA")
        owner = get_user_model().objects.create_user(username="qa-check-owner", tenant=platform)
        TenantMembership.ensure_active(tenant=platform, user=owner, role="owner")

        def dashboard():
            request = APIRequestFactory().get("/api/v1/core/dev/dashboard/")
            request.tenant = platform
            force_authenticate(request, user=owner)
            with override_settings(OWNER_TENANT_ID=platform.pk):
                response = DevDashboardSummaryView.as_view()(request)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("private-value", str(response.data))
            return response.data["latest_check"]

        def audit(result="success", action="cron.check_dev_alerts", **payload):
            return OpsAuditLog.objects.create(
                action=action, result=result, summary="운영 점검", error="private-value",
                payload={"rules": ["all"], "dry_run": False, "private": "private-value", **payload},
            )

        self.assertIsNone(dashboard())
        normal = audit(triggered_rule_count=0)
        audit(dry_run=True)
        audit(rules=["user_incidents"])
        audit(action="other")
        self.assertEqual(dashboard(), {
            "created_at": normal.created_at.isoformat(), "result": "success", "summary": "운영 점검",
            "triggered_rule_count": 0,
        })
        failure = audit("failed", triggered_rule_count=2)
        self.assertEqual(dashboard(), {
            "created_at": failure.created_at.isoformat(), "result": "failed", "summary": "운영 점검",
            "triggered_rule_count": 2,
        })
        audit("failed")
        self.assertIsNone(dashboard()["triggered_rule_count"])
        audit("failed", triggered_rule_count=True)
        self.assertIsNone(dashboard()["triggered_rule_count"])

    def test_mrr_uses_mixed_contract_prices_and_excludes_inactive_rows(self):
        platform = Tenant.objects.create(
            code="mrr-platform",
            name="MRR Platform",
            is_active=True,
        )
        standard = Tenant.objects.create(
            code="mrr-standard",
            name="MRR Standard",
            is_active=True,
        )
        august = Tenant.objects.create(
            code="mrr-august",
            name="MRR August",
            is_active=True,
        )
        closed = Tenant.objects.create(code="mrr-closed", name="MRR Closed", is_active=False)
        inactive_program = Tenant.objects.create(
            code="mrr-program-off",
            name="MRR Program Off",
            is_active=True,
        )
        Program.objects.filter(pk=standard.program.pk).update(
            created_at=datetime(2026, 9, 1, tzinfo=dt_timezone.utc),
            monthly_price=180_000,
            subscription_status="active",
        )
        Program.objects.filter(pk=august.program.pk).update(
            created_at=datetime(2026, 8, 15, tzinfo=dt_timezone.utc),
            monthly_price=145_000,
            subscription_status="active",
        )
        for code, price in (("mrr-approved", 145_000), ("mrr-mismatch", 180_000)):
            tenant = Tenant.objects.create(code=code, name=code, is_active=True)
            Program.objects.filter(tenant=tenant).update(
                created_at=datetime(2026, 9, 1, tzinfo=dt_timezone.utc),
                uses_legacy_contract_price=True,
                monthly_price=price,
                subscription_status="active",
            )
        Program.objects.filter(pk=closed.program.pk).update(
            created_at=datetime(2026, 9, 1, tzinfo=dt_timezone.utc),
            monthly_price=180_000,
            subscription_status="active",
        )
        Program.objects.filter(pk=inactive_program.program.pk).update(
            created_at=datetime(2026, 9, 1, tzinfo=dt_timezone.utc),
            monthly_price=180_000,
            subscription_status="active",
            is_active=False,
        )

        user = get_user_model().objects.create_superuser(
            username="dashboard-platform-admin",
            password="test1234",
            tenant=platform,
        )
        TenantMembership.ensure_active(tenant=platform, user=user, role="owner")
        request = APIRequestFactory().get("/api/v1/core/dev/dashboard/")
        request.tenant = platform
        force_authenticate(request, user=user)

        with (
            override_settings(OWNER_TENANT_ID=platform.id),
            patch.dict(
                Program.PLAN_PRICES,
                {Program.Plan.ALL: 180_000},
                clear=True,
            ),
        ):
            response = DevDashboardSummaryView.as_view()(request)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["billing"]["mrr"], 470_000)
        self.assertEqual(response.data["billing"]["mrr_supply_amount"], 470_000)
        self.assertEqual(response.data["billing"]["mrr_tax_amount"], 46_000)
        self.assertEqual(response.data["billing"]["mrr_total_amount"], 516_000)
        self.assertIsNone(response.data["billing"]["vat_rate_percent"])
