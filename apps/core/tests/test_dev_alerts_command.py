from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from apps.core.management.commands import check_dev_alerts as alerts
from apps.core.models import OpsAuditLog


class ExcelParsingAlertTests(TestCase):
    def test_only_repeated_technical_failures_reach_the_operator(self):
        from academy.adapters.db.django.uow import DjangoUnitOfWork
        from academy.application.use_cases.ai.pipelines import excel_handler
        from academy.application.use_cases.ai.process_ai_job_from_sqs import fail_ai_job
        from apps.core.models import DeveloperMailEvent
        from apps.domains.ai.models import AIJobModel
        from apps.shared.contracts.ai_job import AIJob

        def fail(key, error, minutes=0):
            stamp = timezone.now() - timedelta(minutes=minutes)
            job = AIJob(id=key, type="excel_parsing", tenant_id="7", claim_locked_at=stamp,
                        payload={"file_key": "private.xlsx"})
            AIJobModel.objects.create(job_id=key, job_type=job.type, tenant_id=job.tenant_id,
                                      status="RUNNING", locked_at=stamp, payload=job.payload)
            with (patch.object(excel_handler, "R2ObjectStorageAdapter"),
                  patch.object(excel_handler, "_record_progress"),
                  patch.object(excel_handler.ExcelParsingService, "run", side_effect=error),
                  patch.object(excel_handler.logger, "exception")):
                result = excel_handler.handle_excel_parsing_job(job)
            self.assertTrue(fail_ai_job(DjangoUnitOfWork(), key, result.error, now=stamp,
                                        expected_locked_at=stamp))

        fail("invalid", excel_handler.ExcelValidationError("잘못된 입력"))
        fail("old", RuntimeError("internal"), minutes=91)
        fail("first", RuntimeError("internal"), minutes=64)
        fail("second", RuntimeError("internal"))
        self.assertIsNone(alerts.rule_excel_parsing_failures())
        fail("third", RuntimeError("internal"))
        report = alerts.rule_excel_parsing_failures()
        self.assertEqual(report["total"], 3)
        self.assertCountEqual(report["rows"], [{"job_id": key, "tenant_id": "7"}
                                               for key in ("first", "second", "third")])
        for _ in range(2):
            call_command("check_dev_alerts", "--rule", "excel_parsing_failures", "--queue-mail",
                         "--silent", stdout=StringIO())
        self.assertEqual(DeveloperMailEvent.objects.filter(kind="excel_parsing_failures").count(), 3)


class DevAlertsCommandTests(TestCase):
    def setUp(self):
        self.output = StringIO()
        self.errors = StringIO()
        self.evaluate = Mock(return_value=None)
        self.rules = [alerts.Rule("test_health", "Test health", self.evaluate)]
        self.rule_patch = patch.object(alerts, "RULES", self.rules)
        self.rule_patch.start()
        self.addCleanup(self.rule_patch.stop)

    def run_command(self, *args):
        call_command(
            "check_dev_alerts", *args, stdout=self.output, stderr=self.errors,
        )

    def assert_audit(self, result):
        audit = OpsAuditLog.objects.get(action="cron.check_dev_alerts")
        self.assertEqual(audit.result, result)
        return audit

    def test_silent_clear_records_zero_without_output(self):
        self.run_command("--silent")
        audit = self.assert_audit("success")
        self.assertEqual(audit.payload["triggered_rule_count"], 0)
        self.assertEqual(audit.payload["rule_counts"], {})
        self.assertEqual(self.output.getvalue(), "")

    @override_settings(DEV_ALERTS_WEBHOOK_URL="https://example.invalid/unused", DEV_ALERTS_WEBHOOK_REQUIRED=True)
    def test_stale_settings_cannot_enable_outbound_delivery(self):
        self.rules[0] = alerts.Rule("user_incidents", "User incidents", self.evaluate)
        self.evaluate.return_value = {"title": "Finding", "rows": [{"count": 3}], "total": 3}
        with patch("urllib.request.urlopen") as request:
            self.run_command("--silent")
        request.assert_not_called()
        audit = self.assert_audit("success")
        self.assertEqual(audit.payload["delivery_status"], "not_attempted")
        self.assertEqual(audit.payload["rule_counts"], {"user_incidents": 3})
        self.assertIn("User incidents 3건", audit.summary)
        self.assertEqual(audit.payload["triggered_rule_count"], 1)

    def test_console_trigger_keeps_only_counts_and_restricts_audit_to_platform(self):
        from rest_framework.test import APIRequestFactory, force_authenticate

        from apps.core.models import Tenant, TenantMembership, User
        from apps.core.views.dev_automation import DevAuditLogListView, DevCronTriggerView

        platform = Tenant.objects.create(code="qa-alert-owner", name="Platform")
        other = Tenant.objects.create(code="qa-alert-other", name="Other")
        user = User.objects.create_user(username="qa-alert-admin", tenant=platform)
        TenantMembership.ensure_active(tenant=platform, user=user, role="owner")
        TenantMembership.ensure_active(tenant=other, user=user, role="owner")
        factory = APIRequestFactory()
        self.evaluate.return_value = {"title": "private-title", "rows": [{"text": "private-body"}]}
        with override_settings(OWNER_TENANT_ID=platform.pk):
            request = factory.post("/api/v1/core/dev/cron/run/", {"command": "check_dev_alerts"}, format="json")
            request.tenant = platform
            force_authenticate(request, user=user)
            with patch("apps.core.views.dev_automation.threading.Thread") as thread:
                response = DevCronTriggerView.as_view()(request)
                self.assertEqual(response.status_code, 200)
                thread.return_value.start.assert_called_once()
                thread.call_args.kwargs["target"]()
            completed = OpsAuditLog.objects.get(payload__phase="completed")
            self.assertEqual(completed.result, "success")
            self.assertEqual(completed.payload["tail"], "[test_health] rows=1")
            for tenant, status in ((platform, 200), (other, 403)):
                request = factory.get("/api/v1/core/dev/audit/", {"action": "cron.check_dev_alerts"})
                request.tenant = tenant
                force_authenticate(request, user=user)
                response = DevAuditLogListView.as_view()(request)
                self.assertEqual(response.status_code, status)
                self.assertNotIn("private-", str(response.data))
                if status == 200:
                    self.assertIn("Test health 1건", str(response.data))

    def test_unknown_selection_does_not_report_all_clear(self):
        with self.assertRaisesMessage(CommandError, "Unknown alert rule selection"):
            self.run_command("--rule", "unknown")
        self.evaluate.assert_not_called()
        self.assert_audit("failed")
        self.assertNotIn("All clear", self.output.getvalue())

    def test_any_rule_error_is_failure_without_sensitive_exception_text(self):
        sentinel = "synthetic-private-error-body"
        self.evaluate.side_effect = RuntimeError(sentinel)
        with self.assertLogs(alerts.__name__, level="WARNING") as logs:
            with self.assertRaisesRegex(CommandError, "test_health.*RuntimeError") as raised:
                self.run_command()
        audit = self.assert_audit("failed")
        self.assertNotIn(sentinel, str(raised.exception))
        self.assertNotIn(sentinel, audit.error)
        self.assertNotIn(sentinel, self.output.getvalue() + self.errors.getvalue())
        self.assertNotIn(sentinel, "\n".join(logs.output))
        self.assertNotIn("All clear", self.output.getvalue())

    def test_rule_failure_does_not_suppress_other_valid_alerts(self):
        self.evaluate.side_effect = RuntimeError("private")
        healthy_rule = alerts.Rule(
            "other_health", "Other health",
            Mock(return_value={"title": "Finding", "rows": [{"count": 1}]}),
        )
        self.rules.append(healthy_rule)
        with self.assertRaises(CommandError):
            self.run_command()
        healthy_rule.evaluate.assert_called_once()
        self.assertIn("[other_health]", self.output.getvalue())
        audit = self.assert_audit("failed")
        self.assertIn("Other health 1건", audit.summary)
        self.assertEqual(audit.payload["rule_counts"], {"other_health": 1})
        self.assertNotIn("private", audit.error)

    def test_dry_run_still_fails_when_rule_evaluation_fails(self):
        self.evaluate.side_effect = RuntimeError("private")
        with self.assertRaises(CommandError):
            self.run_command("--dry-run")
        self.assert_audit("failed")

    def test_no_findings_reports_all_clear(self):
        self.run_command()
        self.assert_audit("success")
        self.assertIn("All clear", self.output.getvalue())

    def test_interactive_check_displays_findings(self):
        self.evaluate.return_value = {"title": "Finding", "rows": [{"count": 1}]}
        self.run_command()
        self.assert_audit("success")
        self.assertIn("Finding", self.output.getvalue())
        self.assertIn('"count": 1', self.output.getvalue())

    def test_silent_keeps_private_details_out_of_console_and_audit(self):
        title = "synthetic-private-inquiry-title"
        row = "synthetic-private-inquiry-body"
        self.evaluate.return_value = {"title": title, "rows": [{"title": row}]}
        self.run_command("--silent")
        self.assertNotIn(title, self.output.getvalue() + self.errors.getvalue())
        self.assertNotIn(row, self.output.getvalue() + self.errors.getvalue())
        self.assertIn("[test_health] rows=1", self.output.getvalue())
        audit = self.assert_audit("success")
        self.assertNotIn(title, str(audit.payload))
        self.assertNotIn(row, str(audit.payload))
        self.assertNotIn(row, audit.summary)
        self.assertNotIn(title, audit.summary)

    def test_silent_dry_run_does_not_dump_private_findings(self):
        sentinel = "synthetic-private-inquiry"
        self.evaluate.return_value = {"title": sentinel, "rows": [{"title": sentinel}]}
        self.run_command("--silent", "--dry-run")
        self.assertNotIn(sentinel, self.output.getvalue() + self.errors.getvalue())
        self.assertIn("[test_health] rows=1", self.output.getvalue())
        self.assert_audit("success")

    def test_audit_write_failure_does_not_report_success(self):
        with patch.object(OpsAuditLog.objects, "create", side_effect=RuntimeError("private")):
            with self.assertRaisesMessage(CommandError, "invocation audit failed"):
                self.run_command()

    def test_failed_audit_rule_excludes_its_own_cron_failures(self):
        for index in range(5):
            OpsAuditLog.objects.create(
                action="cron.check_dev_alerts",
                summary=f"self failure {index}",
                result="failed",
            )
        for index in range(4):
            OpsAuditLog.objects.create(
                action=f"real.failure.{index}",
                summary=f"real failure {index}",
                result="failed",
            )

        self.assertIsNone(alerts.rule_audit_failed_24h(threshold=5))

        OpsAuditLog.objects.create(
            action="real.failure.4",
            summary="real failure 4",
            result="failed",
        )
        result = alerts.rule_audit_failed_24h(threshold=5)
        self.assertIsNotNone(result)
        self.assertEqual(result["total"], 5)
        self.assertNotIn(
            "cron.check_dev_alerts",
            {row["action"] for row in result["rows"]},
        )


class DevAlertsEvaluatorImportTests(SimpleTestCase):
    def test_import_failures_cannot_be_reported_as_no_findings(self):
        original_import = builtins.__import__

        def failing_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "apps.core.models":
                raise ImportError("synthetic unavailable model")
            return original_import(name, globals, locals, fromlist, level)

        for evaluate in (alerts.rule_unanswered_inbox, alerts.rule_stale_workers, alerts.rule_circuit_breaker_open):
            with self.subTest(rule=evaluate.__name__):
                with patch("builtins.__import__", side_effect=failing_import):
                    with self.assertRaises(ImportError):
                        evaluate()
import builtins
