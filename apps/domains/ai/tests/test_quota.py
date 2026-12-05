"""AI 호출 quota tracking/enforcement 단위테스트.

검증:
- tracking ON (default) + enforcement OFF: 카운트는 증가, 한도 초과해도 raise 안 함
- tracking OFF: 카운트 0 유지
- enforcement ON + 정상 사용: 카운트 증가
- enforcement ON + daily 한도 초과: AIQuotaExceeded
- enforcement ON + monthly 한도 초과: AIQuotaExceeded
- tenant 컨텍스트 없음: skip (카운트 0 유지)
- 알 수 없는 kind: skip
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.core.models import Tenant
from apps.core.tenant.context import (
    clear_current_tenant,
    set_current_tenant,
)
from apps.domains.ai.models import AIUsageModel
from apps.domains.ai.services.quota import (
    DEFAULT_LIMITS,
    AIQuotaExceeded,
    consume_ai_quota,
    get_current_usage,
)

User = get_user_model()


class QuotaTrackingOnlyTest(TestCase):
    """기본 동작: tracking ON, enforcement OFF — 카운트만 누적, raise 없음."""

    def setUp(self):
        self.tenant = Tenant.objects.create(code="t_qd", name="QuotaOff")
        set_current_tenant(self.tenant)

    def tearDown(self):
        clear_current_tenant()

    @override_settings(AI_USAGE_TRACKING_ENABLED=True, AI_QUOTA_ENFORCEMENT_ENABLED=False)
    def test_count_increments_with_tracking_only(self):
        # enforcement off여도 ai_usage 카운트는 누적되어야 함 (실측 데이터 수집).
        for _ in range(3):
            consume_ai_quota(kind="problem_generation")
        # daily(2 row) + monthly(1 row) = 2 rows for same kind
        rows = AIUsageModel.objects.filter(tenant=self.tenant, kind="problem_generation")
        self.assertEqual(rows.count(), 2)
        self.assertEqual(sum(r.count for r in rows), 6)  # 3 daily + 3 monthly

    @override_settings(AI_USAGE_TRACKING_ENABLED=True, AI_QUOTA_ENFORCEMENT_ENABLED=False)
    def test_no_raise_when_enforcement_off_even_at_limit(self):
        # 한도를 넘겨도 enforcement off면 raise 없음 — brake 비활성 상태.
        limit = DEFAULT_LIMITS["schema_infer"]["daily"]
        for _ in range(limit + 5):
            consume_ai_quota(kind="schema_infer")  # raise 없어야 함

    @override_settings(AI_USAGE_TRACKING_ENABLED=False)
    def test_no_count_when_tracking_disabled(self):
        # 명시적으로 tracking 끄면 카운트 0.
        for _ in range(10):
            consume_ai_quota(kind="problem_generation")
        self.assertEqual(
            AIUsageModel.objects.filter(tenant=self.tenant).count(), 0
        )


class QuotaEnabledTest(TestCase):
    """AI_QUOTA_ENFORCEMENT_ENABLED=True 정상 동작."""

    def setUp(self):
        self.tenant = Tenant.objects.create(code="t_qe", name="QuotaOn")
        set_current_tenant(self.tenant)

    def tearDown(self):
        clear_current_tenant()

    @override_settings(AI_QUOTA_ENFORCEMENT_ENABLED=True, AI_USAGE_TRACKING_ENABLED=True)
    def test_dedicated_budget_and_failed_reservations(self):
        kind = "problem_studio_transcription"
        with self.settings(AI_QUOTA_REQUIRED_TENANT_ID=self.tenant.pk, AI_QUOTA_LIMITS={kind: {"daily": 1, "monthly": 2}}):
            consume_ai_quota(kind)
            with self.assertRaises(AIQuotaExceeded):
                consume_ai_quota(kind)
            self.assertEqual(get_current_usage(kind), {
                "daily_used": 1, "monthly_used": 1, "daily_limit": 1, "monthly_limit": 2,
            })
            with patch.object(AIUsageModel.objects, "select_for_update", side_effect=RuntimeError("unavailable")):
                with self.assertRaisesMessage(RuntimeError, "unavailable"):
                    consume_ai_quota(kind)
            clear_current_tenant()
            with self.assertRaisesMessage(RuntimeError, "tenant context"):
                consume_ai_quota(kind)
            set_current_tenant(self.tenant)
            with self.settings(AI_QUOTA_REQUIRED_TENANT_ID=self.tenant.pk + 1):
                with self.assertRaisesMessage(RuntimeError, "tenant context"):
                    consume_ai_quota(kind)

    @override_settings(AI_QUOTA_ENFORCEMENT_ENABLED=True)
    def test_count_increments_on_success(self):
        consume_ai_quota(kind="problem_generation")
        consume_ai_quota(kind="problem_generation")

        today = timezone.localdate()
        daily = AIUsageModel.objects.get(
            tenant=self.tenant, kind="problem_generation",
            year=today.year, month=today.month, day=today.day,
        )
        monthly = AIUsageModel.objects.get(
            tenant=self.tenant, kind="problem_generation",
            year=today.year, month=today.month, day=0,
        )
        self.assertEqual(daily.count, 2)
        self.assertEqual(monthly.count, 2)

    @override_settings(AI_QUOTA_ENFORCEMENT_ENABLED=True)
    def test_daily_limit_raises(self):
        limit = DEFAULT_LIMITS["schema_infer"]["daily"]
        for _ in range(limit):
            consume_ai_quota(kind="schema_infer")
        with self.assertRaises(AIQuotaExceeded) as ctx:
            consume_ai_quota(kind="schema_infer")
        self.assertEqual(ctx.exception.kind, "schema_infer")
        self.assertIn("daily", ctx.exception.period)

    @override_settings(AI_QUOTA_ENFORCEMENT_ENABLED=True)
    def test_get_current_usage_reports_correct_numbers(self):
        consume_ai_quota(kind="embedding_openai", cost=3)
        usage = get_current_usage(kind="embedding_openai")
        self.assertEqual(usage["daily_used"], 3)
        self.assertEqual(usage["monthly_used"], 3)
        self.assertEqual(
            usage["daily_limit"],
            DEFAULT_LIMITS["embedding_openai"]["daily"],
        )

    @override_settings(AI_QUOTA_ENFORCEMENT_ENABLED=True)
    def test_unknown_kind_is_skipped(self):
        # 잘못된 kind는 enforcement skip — silent log warning. 카운트도 안 증가.
        consume_ai_quota(kind="unknown_kind")  # type: ignore[arg-type]
        self.assertEqual(
            AIUsageModel.objects.filter(tenant=self.tenant).count(), 0
        )


class QuotaTenantContextTest(TestCase):
    """tenant 컨텍스트 없이 호출되면 skip (admin 작업, 테스트 등)."""

    @override_settings(AI_QUOTA_ENFORCEMENT_ENABLED=True)
    def test_no_tenant_skips_enforcement(self):
        clear_current_tenant()
        # 어떤 한도여도 raise 안 됨
        for _ in range(5):
            consume_ai_quota(kind="matchup")
        self.assertEqual(AIUsageModel.objects.count(), 0)
