from __future__ import annotations

import json
import os
from unittest.mock import patch

from requests import Response
from django.test import TestCase, override_settings

from apps.core.management.commands.check_dev_alerts import (
    RULES,
    rule_messaging_delivery_health,
)
from apps.core.models import DeveloperMailEvent, Tenant
from apps.core.services.developer_mail import queue_alerts
from apps.core.services.developer_mail_content import mail_details
from apps.domains.messaging.models import NotificationLog


@override_settings(MESSAGING_PROVIDER_LOW_BALANCE_ALERT_THRESHOLD=10_000,
                   SOLAPI_API_KEY="synthetic", SOLAPI_API_SECRET="test-only")
class MessagingDeliveryAlertTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, SOLAPI_API_KEY="", SOLAPI_API_SECRET="", SOLAPI_MOCK="", DEBUG=""))
        self.get = self.enterContext(patch("requests.get"))
        self.balance(25000)
        self.owner = Tenant.objects.create(
            code="alert-owner",
            name="Alert Owner",
            is_active=True,
        )
        self.customer = Tenant.objects.create(
            code="alert-customer",
            name="Alert Customer",
            is_active=True,
        )

    def balance(self, amount, **options):
        response = Response()
        response.status_code = 200
        response._content = json.dumps({"balance": amount, "accountId": "private-account", **options}).encode()
        self.get.return_value = response

    def test_healthy_balance_and_no_recent_rejection_is_clear(self):
        self.assertIsNone(rule_messaging_delivery_health())
        self.get.assert_called_once()
        self.assertEqual(self.get.call_args.args, ("https://api.solapi.com/cash/v1/balance",))
        self.assertFalse(self.get.call_args.kwargs["allow_redirects"])

    def test_low_provider_balance_alerts_without_sensitive_data(self):
        self.balance("9000.00")

        result = rule_messaging_delivery_health()

        self.assertIsNotNone(result)
        self.assertEqual(result["rows"][0]["provider_balance"], "9000.00")
        self.assertNotIn("phone", str(result["rows"]).lower())
        self.assertNotIn("private-account", str(result))

    def test_active_auto_recharge_only_warns_at_or_below_its_floor(self):
        for amount in (200.01, 2000, 10000):
            self.balance(amount, autoRecharge=1, minimumCash=200, rechargeTo=10000)
            self.assertIsNone(rule_messaging_delivery_health())
        for amount in (200, 199.99, 0, -1):
            self.balance(amount, autoRecharge=2, minimumCash=200, rechargeTo=10000)
            self.assertEqual(rule_messaging_delivery_health()["rows"], [
                {"provider_balance": str(amount), "alert_threshold": "200"},
            ])
        self.balance(10000, autoRecharge=1, minimumCash=12000, rechargeTo=30000)
        self.assertIsNone(rule_messaging_delivery_health())

    def test_off_or_invalid_auto_settings_preserve_existing_warning(self):
        for active, floor, target in ((0, 200, 10000), ("1", 200, 10000), (True, 200, 10000),
                                      (1, None, 10000), (1, 0, 10000), (1, 200, 200), (1, 200, None)):
            with self.subTest(active=active, floor=floor, target=target):
                self.balance(2100, autoRecharge=active, minimumCash=floor, rechargeTo=target)
                self.assertEqual(rule_messaging_delivery_health()["rows"], [
                    {"provider_balance": "2100", "alert_threshold": "10000"},
                ])

    def test_no_remote_call_in_isolation_or_without_credentials(self):
        with patch.dict(os.environ, SOLAPI_MOCK="true"):
            self.assertEqual(rule_messaging_delivery_health()["rows"], [{"provider_balance_check": "client_unavailable"}])
        with self.settings(SOLAPI_API_SECRET=""):
            self.assertEqual(rule_messaging_delivery_health()["rows"], [{"provider_balance_check": "client_unavailable"}])
        self.get.assert_not_called()

    def test_bad_balance_or_http_response_never_silences_alerts(self):
        for amount in (None, "NaN", "Infinity", "invalid"):
            self.balance(amount, autoRecharge=1, minimumCash=200, rechargeTo=10000)
            self.assertEqual(rule_messaging_delivery_health()["rows"], [{"provider_balance_check": "invalid_response"}])
        self.get.return_value.status_code = 403
        self.assertEqual(rule_messaging_delivery_health()["rows"], [{"provider_balance_check": "request_failed"}])

    def test_real_provider_rejection_still_queues_once_after_recharge(self):
        self.balance(2100, autoRecharge=1, minimumCash=200, rechargeTo=10000)
        for reason in ("provider_not_enough_balance", "insufficient_balance"):
            NotificationLog.objects.create(
                tenant=self.owner, source_tenant=self.customer, status="failed", success=False,
                message_mode="alimtalk", failure_reason=reason,
            )
        rule = next(r for r in RULES if r.key == "messaging_delivery_health")
        for _ in range(2):
            queue_alerts([(rule, rule_messaging_delivery_health())])
        event = DeveloperMailEvent.objects.get(kind=rule.key)
        self.assertEqual(event.alert_context, {"state": "failed", "count": 1})
        self.assertIn("접수가 거절", mail_details([event])[0][2])

    def test_recent_balance_rejection_identifies_business_tenant(self):
        NotificationLog.objects.create(
            tenant=self.owner,
            source_tenant=self.customer,
            status="retryable_failed",
            success=False,
            message_mode="alimtalk",
            failure_reason="('NotEnoughBalance', 'rejected')",
        )

        result = rule_messaging_delivery_health()

        self.assertIsNotNone(result)
        self.assertEqual(result["rows"][0]["tenant"], self.customer.code)
        self.assertEqual(result["rows"][0]["state"], "retryable_failed")
        self.assertEqual(result["rows"][0]["count"], 1)

    def test_two_distinct_dependency_failures_alert_without_raw_reasons(self):
        for number in range(2):
            NotificationLog.objects.create(
                tenant=self.owner, source_tenant=self.customer, status="retryable_failed",
                success=False, message_mode="alimtalk", failure_reason="No module named 'private-example'",
                business_idempotency_key=f"synthetic-alert-{number}",
            )
            if number == 0:
                self.assertIsNone(rule_messaging_delivery_health())
        result = rule_messaging_delivery_health()
        self.assertEqual(result["rows"], [{
            "tenant": self.customer.code, "state": "worker_dependency_failure", "count": 2, "window_minutes": 30,
        }])

    def test_observer_alert_counts_distinct_retries_without_expected_cancellations(self):
        for number, status in enumerate(("failed", "retryable_failed", "retryable_failed")):
            NotificationLog.objects.create(
                tenant=self.owner, source_tenant=self.customer, status=status, origin_type="messaging_observer",
                message_mode="alimtalk", failure_reason="private-fixture", business_idempotency_key=f"copy-{number}",
            )
            if number < 2:
                self.assertIsNone(rule_messaging_delivery_health())
        result = rule_messaging_delivery_health()
        self.assertEqual(result["repeated_failures"], {"observer_delivery_retry_failed": 2})
        self.assertEqual(result["rows"], [
            {"state": "observer_delivery_retry_failed", "count": 2, "window_minutes": 30},
        ])

    def test_provider_failure_alert_and_logs_exclude_raw_response(self):
        sentinel = "synthetic-private-provider-response"
        self.get.side_effect = RuntimeError(sentinel)
        with self.assertLogs("apps.core.management.commands.check_dev_alerts", level="WARNING") as logs:
            result = rule_messaging_delivery_health()
        self.assertEqual(result["rows"], [{"provider_balance_check": "request_failed"}])
        self.assertNotIn(sentinel, str(result))
        self.assertNotIn(sentinel, "\n".join(logs.output))
