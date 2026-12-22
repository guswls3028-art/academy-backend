import json
from pathlib import Path
from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.db import transaction
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.core.management.commands import check_dev_alerts as alerts
from apps.core.models import DeveloperMailEvent, OpsAuditLog, Tenant
from apps.core.services import developer_mail as mail
from scripts.v1 import send_developer_mail as sender


def run_mail(*args):
    output = StringIO()
    call_command("developer_mail", *args, stdout=output)
    return json.loads(output.getvalue().removeprefix("ACADEMY_MAIL="))


class DeveloperMailTests(TestCase):
    def test_rollback_lease_recovery_and_idempotent_receipt(self):
        with transaction.atomic():
            mail.enqueue_mail(kind="feedback", key="1", tenant_id=None)
            transaction.set_rollback(True)
        self.assertEqual(run_mail("--claim"), {})
        for _ in range(2):
            mail.enqueue_mail(kind="design", key="2", tenant_id=None)
        claim = run_mail("--claim")
        self.assertEqual(claim["counts"], {"design": 1})
        self.assertEqual(run_mail("--claim"), {})
        DeveloperMailEvent.objects.update(available_at=timezone.now() - timedelta(seconds=1))
        retry = run_mail("--claim")
        self.assertEqual(run_mail("--ack", claim["claim"]), {"ack": 0})
        for _ in range(2):
            self.assertEqual(run_mail("--ack", retry["claim"]), {"ack": 1})
        event = DeveloperMailEvent.objects.get()
        self.assertIsNotNone(event.sent_at)
        self.assertEqual(event.attempts, 2)
        self.assertEqual(run_mail("--claim"), {})

    def test_automatic_incidents_are_grouped_and_manual_report_not_repeated(self):
        tenant = Tenant.objects.create(code="qa-operator-mail", name="private-name")
        for source in ("manual", "frontend_exception", "backend_5xx", "backend_5xx"):
            OpsAuditLog.objects.create(
                action="user_incident." + source, target_tenant=tenant,
                payload={"route": "/private-path", "method": "GET"}, summary="private text",
            )
        OpsAuditLog.objects.all().update(created_at=timezone.now())
        for args in ([], ["--queue-mail", "--dry-run"]):
            call_command("check_dev_alerts", "--rule", "user_incidents", "--silent", *args, stdout=StringIO())
        self.assertEqual(DeveloperMailEvent.objects.get().kind, "incident")
        for _ in range(2):
            call_command("check_dev_alerts", "--rule", "user_incidents", "--silent", "--queue-mail", stdout=StringIO())
        result = run_mail("--claim")
        self.assertEqual(result["counts"], {"incident": 1, "user_incidents": 2})
        self.assertNotIn("private", str(result))
        self.assertFalse(DeveloperMailEvent.objects.filter(key__contains="private").exists())

    def test_new_issue_under_same_rule_and_unchanged_daily_reminder(self):
        rule = next(rule for rule in alerts.RULES if rule.key == "messaging_delivery_health")
        for state, count in [("retry", 1), ("retry", 3), ("balance", 2)]:
            mail.queue_alerts([(rule, {"rows": [{"state": state, "count": count}]})])
        self.assertEqual(run_mail("--claim")["counts"], {rule.key: 2})

    def test_batch_limit_and_no_starvation(self):
        DeveloperMailEvent.objects.bulk_create([
            DeveloperMailEvent(kind="feedback", key=str(i)) for i in range(mail.BATCH_SIZE + 1)
        ])
        self.assertEqual(mail.claim_mail()["counts"], {"feedback": mail.BATCH_SIZE})
        self.assertEqual(mail.claim_mail()["counts"], {"feedback": 1})


class CronMailAdapterTests(SimpleTestCase):
    target = ("i-1234abcd", "000000000000.dkr.ecr.ap-northeast-2.amazonaws.com/academy-api@sha256:" + "e" * 64)

    def setUp(self):
        self.batch = {"claim": uuid4().hex, "counts": {"design": 1, "contact": 2}}

    def test_enabled_main_only_after_verified_image_and_not_during_dry_run(self):
        root = Path(__file__).resolve().parents[3]
        workflow = (root / ".github/workflows/dev-alerts-cron.yml").read_text(encoding="utf-8")
        self.assertIn('if [ "$GITHUB_REF" != "refs/heads/main" ]', workflow)
        self.assertIn('if [ "$DRY_RUN" = false ]; then\n            echo "mail_image=$ECR_IMAGE"', workflow)
        self.assertIn("steps.run.outputs.mail_image != '' && vars.ACADEMY_DEVELOPER_MAIL == 'enabled'", workflow)
        self.assertIn("python3 scripts/v1/send_developer_mail.py", workflow)

    def test_all_producers_have_labels_and_do_not_accept_customer_text(self):
        self.assertEqual(set(sender.REQUEST_LABELS), mail.REQUEST_KINDS)
        self.assertEqual(set(sender.ALERT_LABELS), {rule.key for rule in alerts.RULES})
        for counts in ({}, {"private": 1}, {"demo": True}, {"demo": 0}, {"demo": 501}, {"bug": "body"}):
            with self.assertRaises(ValueError):
                sender.render(counts)

    @patch.object(sender, "aws")
    @patch.object(sender, "run_command")
    def test_only_receipt_retried_after_publish(self, command, aws):
        command.side_effect = [self.batch, RuntimeError(), {"ack": 3}]
        aws.return_value = {"MessageId": "accepted"}
        sender.deliver(*self.target)
        self.assertEqual(command.call_count, 3)
        self.assertEqual(command.call_args_list[1], command.call_args_list[2])
        aws.assert_called_once()
        self.assertIn("inbox?view=landing-design", aws.call_args.args[-1])
        self.assertIn("도입 문의 2건", aws.call_args.args[-1])
        self.assertNotIn(self.batch["claim"], str(aws.call_args))

    @patch.object(sender, "aws")
    @patch.object(sender, "run_command")
    def test_failure_never_acknowledged_and_repeated_failures_signal_job_failure(self, command, aws):
        command.return_value = self.batch
        aws.side_effect = [RuntimeError(), {}]
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                sender.deliver(*self.target)
        self.assertTrue(all(call.args[-1] == "--claim" for call in command.call_args_list))

    @patch.object(sender.time, "sleep")
    @patch.object(sender, "aws")
    def test_previous_image_empty_queue_and_untrusted_output(self, aws, sleep):
        for value in ("legacy", "{}", '{"claim":"bad","counts":{"bug":1}}'):
            aws.side_effect = [
                {"Command": {"CommandId": "example"}},
                {"Status": "Success", "StandardOutputContent": "ignored\nACADEMY_MAIL=" + value},
            ]
            if "bad" in value:
                with self.assertRaises(ValueError):
                    sender.deliver(*self.target)
            else:
                sender.deliver(*self.target)
        self.assertTrue(all(call.args[0] == "ssm" for call in aws.call_args_list))
        with self.assertRaises(ValueError):
            sender.deliver(self.target[0], self.target[1] + " invalid")
