import hashlib
import json
import os
from pathlib import Path
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch
from uuid import uuid4

from django.core.management import call_command
from django.db import transaction
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.core.management.commands import check_dev_alerts as alerts
from apps.core.models import DeveloperMailEvent, LandingConsultRequest, OpsAuditLog, Tenant
from apps.core.services import developer_mail as mail
from apps.core.services.developer_mail_content import seal_details
from apps.core.services.platform_inbox import (
    SUPPORT_REMINDER_ACK, acknowledge_support_reminder, platform_inbox_summary,
)
from apps.domains.community.models import PostEntity, PostReply
from scripts.v1 import send_developer_mail as sender


def run_mail(*args):
    output = StringIO()
    call_command("developer_mail", *args, stdout=output)
    return json.loads(output.getvalue().removeprefix("ACADEMY_MAIL="))


class SupportReminderTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(code="qa-support", name="QA")
        self.post = PostEntity.objects.create(tenant=self.tenant, support_kind="bug", title="Private")
        PostEntity.objects.filter(pk=self.post.pk).update(created_at=timezone.now() - timedelta(days=2))
        self.target = {"tenant_id": self.tenant.pk, "post_id": self.post.pk, "latest_reply_id": 0}

    def test_ack_is_silent_idempotent_and_expires_on_followup(self):
        self.assertEqual(alerts.rule_unanswered_inbox()["rows"][0]["latest_reply_id"], 0)
        original = DeveloperMailEvent.objects.get()
        summary = platform_inbox_summary()
        audit = acknowledge_support_reminder(**self.target)
        self.assertEqual(acknowledge_support_reminder(**self.target).pk, audit.pk)
        self.assertEqual(OpsAuditLog.objects.get(action=SUPPORT_REMINDER_ACK).pk, audit.pk)
        self.assertEqual(audit.target_tenant_id, self.tenant.pk)
        self.assertEqual(audit.payload, {"post_id": self.post.pk, "latest_reply_id": 0})
        self.assertIsNone(alerts.rule_unanswered_inbox())
        call_command("check_dev_alerts", "--rule", "unanswered_inbox", "--silent", "--queue-mail", stdout=StringIO())
        self.assertEqual(DeveloperMailEvent.objects.get().pk, original.pk)
        self.assertFalse(self.post.replies.exists())
        self.assertEqual(platform_inbox_summary(), summary)
        followup = PostReply.objects.create(tenant=self.tenant, post=self.post, content="Again")
        self.assertTrue(DeveloperMailEvent.objects.filter(kind="followup", key=str(followup.pk)).exists())
        self.assertEqual(alerts.rule_unanswered_inbox()["rows"][0]["latest_reply_id"], followup.pk)
        with self.assertRaises(ValueError):
            acknowledge_support_reminder(**self.target)
        acknowledge_support_reminder(**{**self.target, "latest_reply_id": followup.pk})
        self.assertIsNone(alerts.rule_unanswered_inbox())

    def test_followup_can_generate_a_distinct_same_day_reminder(self):
        rule = next(r for r in alerts.RULES if r.key == "unanswered_inbox")
        reminders = DeveloperMailEvent.objects.filter(kind=rule.key)
        mail.queue_alerts([(rule, alerts.rule_unanswered_inbox())])
        first = reminders.get()
        acknowledge_support_reminder(**self.target)
        self.assertIsNone(alerts.rule_unanswered_inbox())
        self.assertEqual(reminders.get().pk, first.pk)
        PostReply.objects.create(tenant=self.tenant, post=self.post, content="Follow-up")
        for _ in range(2):
            mail.queue_alerts([(rule, alerts.rule_unanswered_inbox())])
        self.assertEqual(reminders.count(), 2)

    def test_wrong_scope_or_unsuccessful_ack_does_not_silence_ticket(self):
        other = Tenant.objects.create(code="qa-other", name="QA")
        ordinary = PostEntity.objects.create(tenant=self.tenant, title="Ordinary")
        for override in ({"tenant_id": other.pk}, {"post_id": ordinary.pk}):
            with self.assertRaises(PostEntity.DoesNotExist):
                acknowledge_support_reminder(**{**self.target, **override})
        for invalid in (None, False, -1, "0"):
            with self.assertRaises(ValueError):
                acknowledge_support_reminder(**{**self.target, "latest_reply_id": invalid})
        self.assertFalse(OpsAuditLog.objects.filter(action=SUPPORT_REMINDER_ACK).exists())
        for tenant, post, result in (
            (other, self.post, "success"),
            (self.tenant, ordinary, "success"),
            (self.tenant, self.post, "failed"),
        ):
            OpsAuditLog.objects.create(
                action=SUPPORT_REMINDER_ACK, target_tenant=tenant, result=result,
                payload={"post_id": post.pk, "latest_reply_id": 0},
            )
        self.assertEqual(alerts.rule_unanswered_inbox()["total"], 1)
        acknowledge_support_reminder(**self.target)
        self.assertIsNone(alerts.rule_unanswered_inbox())

    def test_latest_reply_breaks_timestamp_tie_and_platform_answer_needs_no_ack(self):
        answer = PostReply.objects.create(tenant=self.tenant, post=self.post, author_role="platform_staff")
        self.assertIsNone(alerts.rule_unanswered_inbox())
        with self.assertRaises(ValueError):
            acknowledge_support_reminder(**{**self.target, "latest_reply_id": answer.pk})
        followup = PostReply.objects.create(tenant=self.tenant, post=self.post, content="Follow-up")
        PostReply.objects.filter(pk=followup.pk).update(created_at=answer.created_at)
        self.assertEqual(alerts.rule_unanswered_inbox()["rows"][0]["latest_reply_id"], followup.pk)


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

    def test_sealed_contact_to_sns_stdin_with_receipt_and_no_command_plaintext(self):
        tenant = Tenant.objects.create(code="qa-mail", name="hidden")
        with self.settings(OWNER_TENANT_ID=tenant.pk):
            LandingConsultRequest.objects.create(
                tenant=tenant, source="promo-contact", privacy_agreed=True,
                name="QA 신청자", phone="01000000000", interest="강의 개설",
                message="요일별 명단이 달라요. 010-0000-0000 qa@example.test 비밀번호: qa-secret 인증번호 123456",
            )
            private = ("QA 신청자", "01000000000", "010-0000-0000", "qa@example.test", "요일별")
            queued = str(list(DeveloperMailEvent.objects.values()))
            for value in private:
                self.assertNotIn(value, queued)

            def command(instance, image, operation, *, public_key=None):
                with patch.dict(os.environ, ACADEMY_MAIL_PUBLIC_KEY=public_key or ""):
                    result = run_mail(*operation.split())
                    for value in private:
                        self.assertNotIn(value, str(result))
                    self.assertLess(len(json.dumps(result)), 22000)
                    return result

            with (patch.dict(os.environ, ACADEMY_MAIL_SUBSCRIPTION_SHA256="configured"),
                  patch.object(sender, "run_command", side_effect=command),
                  patch.object(sender, "aws", return_value={"MessageId": "receipt"}) as aws,
                  patch.object(sender, "require_operator", side_effect=RuntimeError("wrong recipient")) as check):
                with self.assertRaisesRegex(RuntimeError, "wrong recipient"):
                    sender.deliver(*CronMailAdapterTests.target)
                self.assertIsNone(DeveloperMailEvent.objects.get().sent_at)
                aws.assert_not_called()
                DeveloperMailEvent.objects.update(available_at=timezone.now())
                check.side_effect = None
                sender.deliver(*CronMailAdapterTests.target)
                aws.assert_called_once()
                self.assertNotIn("강의 개설", str(aws.call_args.args))
                body = aws.call_args.kwargs["stdin"]
                self.assertIn("제목  강의 개설", body)
                self.assertIn("│ 요일별 명단이 달라요.", body)
                for value in private:
                    self.assertNotIn(value, str(aws.call_args.args))
                    self.assertIn(value, body)
                self.assertNotIn("qa-secret", body)
                self.assertNotIn("123456", body)
                self.assertIsNotNone(DeveloperMailEvent.objects.get().sent_at)

    def test_size_limit_defers_other_questions_without_losing_their_text(self):
        owner = Tenant.objects.create(code="qa-size", name="platform")
        with self.settings(OWNER_TENANT_ID=owner.pk):
            for i in range(3):
                LandingConsultRequest.objects.create(
                    tenant=owner, source="promo-contact", privacy_agreed=True,
                    name="qa", phone="01000000000", interest=str(i), message="문" * 2000,
                )
            private, public = sender.transport_key()
            received = []
            for n in (2, 1):
                batch = mail.claim_mail(public_key=public)
                self.assertEqual(batch["counts"], {"contact": n})
                received.extend(sender.open_details(private, batch["claim"], batch["sealed"]))
                self.assertEqual(mail.acknowledge_mail(batch["claim"]), n)
            self.assertEqual([entry[2] for entry in received], ["0", "1", "2"])
            self.assertTrue(all(entry[3].endswith("\n" + "문" * 2000) for entry in received))

    def test_alert_measurements_and_reminder_use_only_eligible_source(self):
        tenant = Tenant.objects.create(code="qa-mail", name="private-name")
        with self.settings(OWNER_TENANT_ID=tenant.pk):
            lead = LandingConsultRequest.objects.create(
                tenant=tenant, source="promo-demo", privacy_agreed=True,
                name="secret-name", phone="01000000000", interest="데모", message="언제 가능할까요?",
            )
            LandingConsultRequest.objects.filter(pk=lead.pk).update(created_at=timezone.now() - timedelta(days=2))
            rules = {r.key: r for r in alerts.RULES}
            for balance in ("3200.50", "3000"):
                mail.queue_alerts([
                    (rules["messaging_delivery_health"], {"rows": [
                        {"provider_balance": balance, "alert_threshold": "10000", "error": "private"},
                    ]}),
                    (rules["unanswered_inbox"], alerts.rule_unanswered_inbox()),
                ])
            private, public = sender.transport_key()
            batch = mail.claim_mail(public_key=public)
            self.assertEqual(batch["counts"], {"demo": 1, "unanswered_inbox": 1, "messaging_delivery_health": 1})
            self.assertNotIn("언제", str(list(DeveloperMailEvent.objects.values())))
            details = sender.open_details(private, batch["claim"], batch["sealed"])
            body = sender.render(batch["counts"], details)[1]
            self.assertIn("3200.50원", body)
            self.assertEqual(body.count("언제 가능할까요?"), 2)
            self.assertEqual(body.count("연락처  01000000000"), 2)
            self.assertEqual(body.count("신청자  secret-name"), 2)
            self.assertNotIn("private", body)
            with self.assertRaises(ValueError):
                sender.open_details(private, uuid4().hex, batch["sealed"])
            with self.assertRaises(ValueError):
                sender.open_details(private, batch["claim"], [batch["sealed"][0], "truncated"])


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
        self.assertIn("inbox?view=landing-design", aws.call_args.kwargs["stdin"])
        self.assertIn("도입 문의 2건", aws.call_args.kwargs["stdin"])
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

    def test_probe_uses_no_db_no_publish_and_never_reserves(self):
        def command(instance, image, operation, *, public_key):
            self.assertEqual(operation, "--probe")
            with patch.dict(os.environ, ACADEMY_MAIL_PUBLIC_KEY=public_key):
                result = run_mail(operation)
                self.assertNotIn("강의 개설 방법", str(result))
                self.assertNotIn("qa@example.test", str(result))
                self.assertNotIn("010-0000-0000", str(result))
                return result

        with (patch.dict(os.environ, ACADEMY_MAIL_SUBSCRIPTION_SHA256="configured"),
              patch.object(sender, "run_command", side_effect=command),
              patch.object(sender, "require_operator") as check,
              patch.object(sender, "aws") as aws):
            sender.deliver(*self.target, probe=True)
            check.assert_called_once()
            aws.assert_not_called()
        with self.assertRaises(ValueError):
            sender.run_command(*self.target, "--claim", public_key="bad;key")

    def test_subscription_is_pinned_and_only_confirmed_email_allowed(self):
        topic = "arn:aws:sns:ap-northeast-2:000000000000:academy-ops-alerts"
        sub = {"TopicArn": topic, "SubscriptionArn": topic + ":unique", "Protocol": "email"}
        pin = hashlib.sha256(sub["SubscriptionArn"].encode()).hexdigest()
        with patch.object(sender, "aws") as aws:
            aws.return_value = {"Subscriptions": [sub]}
            sender.require_operator(topic, pin)
            for bad in ([], [sub, sub], [dict(sub, Protocol="https")],
                        [dict(sub, SubscriptionArn="PendingConfirmation")],
                        [dict(sub, SubscriptionArn=topic + ":other")]):
                aws.return_value = {"Subscriptions": bad}
                with self.assertRaises(RuntimeError):
                    sender.require_operator(topic, pin)
            aws.return_value = {"Subscriptions": [sub], "NextToken": "next"}
            with self.assertRaises(RuntimeError):
                sender.require_operator(topic, pin)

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

    def test_mail_output_requires_one_complete_result_without_echoing_stdout(self):
        parse = sender.parse_mail_output
        result = 'ACADEMY_MAIL={"ack":2}'
        self.assertEqual(parse(f"noise\n{result}\r\n", "--ack receipt"), {"ack": 2})
        self.assertEqual(parse("ACADEMY_MAIL=legacy", "--claim"), {})
        for bad in (None, "", "noise", "ignored " + result, result + "\n" + result,
                    result + "\n ACADEMY_MAIL={}", "ACADEMY_MAIL=private", "ACADEMY_MAIL=[]",
                    'ACADEMY_MAIL={"private":', result + "truncated"):
            with self.subTest(bad=bad), self.assertRaisesRegex(RuntimeError, "^Invalid developer mail command output$"):
                parse(bad, "--claim")
        for operation in ("--probe", "--ack receipt"):
            with self.assertRaises(RuntimeError):
                parse("ACADEMY_MAIL=legacy", operation)


class LambdaCronMailAdapterTests(SimpleTestCase):
    target = CronMailAdapterTests.target
    topic = "arn:aws:sns:ap-northeast-2:000000000000:academy-ops-alerts"

    def setUp(self):
        subscription = {"TopicArn": self.topic, "SubscriptionArn": self.topic + ":operator", "Protocol": "email"}
        pin = hashlib.sha256(subscription["SubscriptionArn"].encode()).hexdigest()
        self.enterContext(patch.dict(os.environ, ACADEMY_MAIL_SUBSCRIPTION_SHA256=pin))
        self.enterContext(patch.object(sender, "aws", side_effect=AssertionError("Unexpected CLI call")))
        self.transport = Mock(spec=["command", "subscriptions", "publish"])
        self.transport.subscriptions.return_value = {"Subscriptions": [subscription]}
        self.transport.publish.return_value = {"MessageId": "accepted"}
        self.batch = {"claim": uuid4().hex, "counts": {"contact": 1}}

    def test_lambda_counts_only_checks_pin_and_retries_only_ack(self):
        self.transport.command.side_effect = [self.batch, RuntimeError("lost ack"), {"ack": 1}]
        sender.deliver(*self.target, transport=self.transport)
        self.assertEqual([c[0] for c in self.transport.mock_calls],
                         ["command", "subscriptions", "publish", "command", "command"])
        self.transport.subscriptions.assert_called_once_with(self.topic)
        self.transport.publish.assert_called_once_with(self.topic, *sender.render(self.batch["counts"]))
        first, ack, retry = self.transport.command.call_args_list
        self.assertEqual(first.args, (*self.target, "--claim"))
        self.assertTrue(first.kwargs["public_key"])
        self.assertEqual(ack.args, (*self.target, "--ack " + self.batch["claim"]))
        self.assertEqual(ack, retry)

    def test_lambda_requires_pin_and_rejects_mismatch_without_publish_or_ack(self):
        for invalid in ("", "bad"):
            with patch.dict(os.environ, ACADEMY_MAIL_SUBSCRIPTION_SHA256=invalid), self.assertRaises(RuntimeError):
                sender.deliver(*self.target, transport=self.transport)
        self.transport.command.assert_not_called()
        self.transport.command.return_value = self.batch
        with patch.dict(os.environ, ACADEMY_MAIL_SUBSCRIPTION_SHA256="0" * 64), self.assertRaises(RuntimeError):
            sender.deliver(*self.target, transport=self.transport)
        self.transport.command.assert_called_once()
        self.transport.publish.assert_not_called()

    def test_lambda_sealed_mail_never_acknowledges_missing_publish_receipt(self):
        def claim(instance, image, operation, *, public_key):
            self.assertEqual(operation, "--claim")
            details = [["contact", "2000-01-01 00:00", "기능 문의", "강의 개설 방법"]]
            return {**self.batch, "sealed": seal_details(public_key, self.batch["claim"], details)}

        self.transport.command.side_effect = claim
        self.transport.publish.return_value = {}
        with self.assertRaisesRegex(RuntimeError, "Missing SNS publish receipt"):
            sender.deliver(*self.target, transport=self.transport)
        self.transport.command.assert_called_once()
        self.transport.subscriptions.assert_called_once_with(self.topic)
        self.transport.publish.assert_called_once()
        self.assertIn("강의 개설 방법", self.transport.publish.call_args.args[2])

    def test_lambda_probe_checks_subscription_without_claim_or_publish(self):
        def probe(instance, image, operation, *, public_key):
            self.assertEqual(operation, "--probe")
            with patch.dict(os.environ, ACADEMY_MAIL_PUBLIC_KEY=public_key):
                return run_mail(operation)

        self.transport.command.side_effect = probe
        sender.deliver(*self.target, probe=True, transport=self.transport)
        self.transport.subscriptions.assert_called_once_with(self.topic)
        self.transport.command.assert_called_once()
        self.transport.publish.assert_not_called()
