from datetime import time, timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantDomain, TenantMembership, User
from apps.domains.attendance.class_alert_views import ClassAlertActionView, ClassAlertView
from apps.domains.attendance.models import (
    Attendance,
    ClassAttendanceAlertDelivery,
    ClassAttendanceAlertRule,
    ClassAttendanceAlertRun,
)
from apps.support.attendance.class_alerts import run_due_class_alerts
from apps.domains.enrollment.models import Enrollment, SessionEnrollment
from apps.domains.lectures.models import Lecture, Session, SessionSchedule, SessionScheduleMembership
from apps.domains.messaging.models import NotificationLog, ScheduledNotification
from apps.domains.results.models.weekly_guide import WeeklyGuideGrant
from apps.domains.students.models import Student
from apps.support.messaging.class_attendance_delivery import (
    class_attendance_delivery_is_current,
    assert_class_attendance_delivery_active,
)


@override_settings(
    SOLAPI_API_KEY="fixture", SOLAPI_API_SECRET="fixture", SOLAPI_SENDER="fixture", SOLAPI_KAKAO_PF_ID="fixture"
)
class ClassAlertTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(code="movementhui", name="가상 과학", messaging_is_active=True)
        TenantDomain.objects.update_or_create(
            tenant=self.tenant, is_primary=True, defaults={"host": "qa-alert.example.test", "is_active": True}
        )
        self.staff = User.objects.create(username="qa-guide-assistant", tenant=self.tenant)
        self.member = TenantMembership.objects.create(tenant=self.tenant, user=self.staff, role="staff")
        self.lecture = Lecture.objects.create(tenant=self.tenant, name="가상 강의", title="가상 강의")
        WeeklyGuideGrant.objects.create(membership=self.member, lecture=self.lecture)
        self.now = timezone.localtime().replace(hour=14, minute=15, second=0, microsecond=0)
        self.session = Session.objects.create(lecture=self.lecture, order=1, date=self.now.date(), title="정규 수업")
        self.rows = []
        for i, status in enumerate(("PRESENT", "UNSET", "ABSENT")):
            student_user = User.objects.create(username=f"qa-alert-student-{i}", tenant=self.tenant)
            student = Student.objects.create(
                tenant=self.tenant,
                user=student_user,
                name=f"가상{i}",
                ps_number=f"alert{i}",
                omr_code=f"0000000{i}",
                parent_phone=f"0101234100{i}",
            )
            enrollment = Enrollment.objects.create(tenant=self.tenant, student=student, lecture=self.lecture)
            SessionEnrollment.objects.create(tenant=self.tenant, enrollment=enrollment, session=self.session)
            self.rows.append(
                Attendance.objects.create(
                    tenant=self.tenant, session=self.session, enrollment=enrollment, status=status
                )
            )

    def request(self, method, data=None, *, action=None, schedule=None, user=None):
        path = "/" if schedule is None else f"/?schedule={schedule}"
        req = getattr(APIRequestFactory(), method)(path, data, format="json")
        req.tenant = self.tenant
        force_authenticate(req, user=user or self.staff)
        handler = (
            ClassAlertView.as_view() if action is None else ClassAlertActionView.as_view(confirm=action == "confirm")
        )
        return handler(req, session_id=self.session.pk)

    def test_checked_only_preview_receipt_reload_and_revocation(self):
        preview = self.request("post", {}, action="preview")
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data["eligible_count"], 2)
        token = {"token": preview.data["token"]}
        with (
            patch("apps.domains.messaging.scheduled.process_due_notifications") as dispatch,
            self.captureOnCommitCallbacks(execute=True),
        ):
            accepted = self.request("post", token, action="confirm")
            self.assertEqual(accepted.data, {"accepted_count": 2})
            self.assertEqual(self.request("post", token, action="confirm").data, accepted.data)
            dispatch.assert_not_called()
        rows = ScheduledNotification.objects.filter(origin_type="class_attendance_alert")
        self.assertEqual(rows.count(), 2)
        dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.kwargs["batch_size"], 2)
        self.assertCountEqual(dispatch.call_args.kwargs["notification_ids"], rows.values_list("pk", flat=True))
        self.assertEqual(self.request("get").data["unchecked"], 1)
        self.assertEqual(self.request("get").data["accepted"], 2)
        self.assertEqual(self.request("post", {}, action="preview").data["eligible_count"], 0)
        notice = ClassAttendanceAlertDelivery.objects.get(enrollment=self.rows[0].enrollment).outbox
        self.assertTrue(
            class_attendance_delivery_is_current(notice.payload, self.tenant.pk, notice.business_idempotency_key)
        )
        self.rows[0].status = "ABSENT"
        self.rows[0].save(update_fields=["status"])
        self.assertFalse(
            class_attendance_delivery_is_current(notice.payload, self.tenant.pk, notice.business_idempotency_key)
        )
        WeeklyGuideGrant.objects.filter(membership=self.member).delete()
        self.assertEqual(self.request("get").status_code, 403)

    def test_recurring_due_time_skips_unchecked_and_admits_once(self):
        with patch("django.utils.timezone.now", return_value=self.now - timedelta(hours=2)):
            self.assertEqual(
                self.request("put", {"enabled": True, "version": 0, "default_time": "13:15"}).status_code, 200
            )
        with patch("django.utils.timezone.now", return_value=self.now - timedelta(minutes=1)):
            self.assertEqual(run_due_class_alerts(), 0)
            self.assertFalse(ClassAttendanceAlertDelivery.objects.exists())
        with (
            patch("django.utils.timezone.now", return_value=self.now),
            patch("apps.domains.messaging.scheduled.process_due_notifications") as dispatch,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(run_due_class_alerts(), 0)
            self.assertEqual(run_due_class_alerts(), 0)
        dispatch.assert_not_called()
        self.assertEqual(ClassAttendanceAlertDelivery.objects.count(), 2)
        self.assertEqual(self.request("get").data["state"], "completed")

    def test_same_time_save_recovers_revoked_scheduler_without_taking_over_an_active_rule(self):
        admin = User.objects.create(username="qa-alert-admin", tenant=self.tenant)
        TenantMembership.objects.create(tenant=self.tenant, user=admin, role="admin")
        values = {"enabled": True, "version": 0, "default_time": "13:15"}
        with patch("django.utils.timezone.now", return_value=self.now - timedelta(hours=2)):
            self.assertEqual(self.request("put", values).data["version"], 1)
        rule = ClassAttendanceAlertRule.objects.get(lecture=self.lecture)
        values["version"] = 1
        self.assertEqual(self.request("put", values, user=admin).data["version"], 1)
        rule.refresh_from_db()
        self.assertEqual(rule.actor_id, self.staff.pk)

        WeeklyGuideGrant.objects.filter(membership=self.member).delete()
        self.assertEqual(self.request("put", values).status_code, 403)
        self.assertEqual(self.request("put", {**values, "version": 0}, user=admin).status_code, 409)
        takeover = self.now - timedelta(minutes=5)
        with patch("django.utils.timezone.now", return_value=takeover):
            self.assertEqual(self.request("put", values, user=admin).data["version"], 2)
        self.assertEqual(self.request("get", user=admin).data["version"], 2)
        self.assertEqual(self.request("put", values, user=admin).data["version"], 2)
        rule.refresh_from_db()
        self.assertEqual(rule.actor_id, admin.pk)
        self.assertEqual(rule.activated_at, takeover)
        with patch("django.utils.timezone.now", return_value=self.now):
            self.assertEqual(run_due_class_alerts(), 0)
            self.assertEqual(run_due_class_alerts(), 0)
        self.assertEqual(ClassAttendanceAlertDelivery.objects.filter(automatic=True, actor_id=admin.pk).count(), 2)

    def test_only_proven_contact_rejection_allows_manual_replacement(self):
        from apps.shared.utils.pii import mask_phone
        from apps.support.attendance.class_alerts import prepare
        from apps.support.messaging.student_dependencies import assert_current_delivery_contact

        token = self.request("post", {}, action="preview").data["token"]
        self.assertEqual(self.request("post", {"token": token}, action="confirm").data["accepted_count"], 2)
        old = ClassAttendanceAlertDelivery.objects.select_related("outbox").get(enrollment=self.rows[0].enrollment)
        box = old.outbox
        student = self.rows[0].enrollment.student
        student.parent_phone = "01099009901"
        student.save(update_fields=["parent_phone"])
        with self.assertRaisesMessage(ValueError, "recipient_contact_changed"):
            assert_current_delivery_contact(box.payload, business_tenant_id=self.tenant.pk)
        owner = Tenant.objects.create(code="qa-guide-owner", name="QA")
        log = NotificationLog.objects.create(
            tenant=owner,
            source_tenant=self.tenant,
            message_mode="alimtalk",
            target_type="parent",
            target_id=str(student.pk),
            notification_type=box.trigger,
            origin_id=box.origin_id,
            origin_type=box.origin_type,
            business_idempotency_key=box.business_idempotency_key,
            recipient_fingerprint=box.recipient_fingerprint,
            success=False,
            status="failed",
            failure_reason="recipient_contact_changed",
        )
        for wrong in (
            {"status": "ambiguous"},
            {"source_tenant": owner},
            {"provider_message_id": "reference"},
            {"failure_reason": "provider_result_unconfirmed"},
            {"recipient_fingerprint": "another"},
            {"origin_id": "another-session"},
            {"business_idempotency_key": "another-delivery"},
        ):
            with self.subTest(wrong=wrong):
                NotificationLog.objects.filter(pk=log.pk).update(**wrong)
                self.assertEqual(self.request("post", {}, action="preview").data["eligible_count"], 0)
                log.save()
        self.assertEqual(prepare(self.session, None), [])  # Automatic processing cannot retarget this admission.
        preview = self.request("post", {}, action="preview").data
        self.assertEqual(preview["eligible_count"], 1)
        self.assertIn(mask_phone(student.parent_phone), preview["recipients"][0]["reason"])
        self.assertNotIn(student.parent_phone, str(preview["recipients"]))
        old.refresh_from_db()
        self.assertTrue(old.current)
        with patch.object(ClassAttendanceAlertDelivery.objects, "create", side_effect=RuntimeError("rollback")):
            with self.assertRaisesMessage(RuntimeError, "rollback"):
                self.request("post", {"token": preview["token"]}, action="confirm")
        old.refresh_from_db()
        self.assertTrue(old.current)
        for _ in range(2):
            self.assertEqual(
                self.request("post", {"token": preview["token"]}, action="confirm").data, {"accepted_count": 1}
            )
        old.refresh_from_db()
        self.assertFalse(old.current)
        new = ClassAttendanceAlertDelivery.objects.get(enrollment=old.enrollment, current=True)
        self.assertEqual(new.outbox.payload["to"], student.parent_phone)
        self.assertNotEqual(new.outbox.business_idempotency_key, box.business_idempotency_key)
        self.assertEqual(ClassAttendanceAlertDelivery.objects.filter(enrollment=old.enrollment).count(), 2)
        self.assertTrue(NotificationLog.objects.filter(pk=log.pk, status="failed").exists())
        self.assertEqual(self.request("post", {}, action="preview").data["eligible_count"], 0)

    def test_changed_preview_and_revoked_scheduler(self):
        initial = self.request("post", {}, action="preview").data
        self.rows[0].status = "UNSET"
        self.rows[0].save(update_fields=["status"])
        self.assertEqual(self.request("post", {"token": initial["token"]}, action="confirm").status_code, 409)
        ClassAttendanceAlertRule.objects.create(
            lecture=self.lecture,
            enabled=True,
            default_time="13:15",
            actor=self.staff,
            activated_at=self.now - timedelta(hours=2),
        )
        WeeklyGuideGrant.objects.filter(membership=self.member).delete()
        with patch("django.utils.timezone.now", return_value=self.now):
            with self.assertLogs("apps.support.attendance.class_alerts", level="ERROR"):
                self.assertEqual(run_due_class_alerts(), 1)
        self.assertFalse(ClassAttendanceAlertDelivery.objects.exists())

    def test_isolated_cleanup_only_accepts_the_owned_synthetic_pre_provider_rejection(self):
        from django.core.management.base import CommandError
        from apps.core.services import development_qa_weekly_receipts as cleanup
        from apps.domains.messaging.security import build_recipient_fingerprint

        self.tenant.code = "qa-ymath-realuse-attendance-review"
        self.tenant.save(update_fields=["code"])
        student = self.rows[2].enrollment.student
        student.ps_number, student.parent_phone = "QA-0002", "01099000002"
        student.save(update_fields=["ps_number", "parent_phone"])
        owner = Tenant.objects.create(code="qa-guide-owner", name="QA")
        start = timezone.now()
        occurrence = dict(
            origin_type="class_attendance_alert",
            origin_id=str(self.session.pk),
            business_idempotency_key="a" * 64,
            recipient_fingerprint=build_recipient_fingerprint("01099000001"),
        )
        box = ScheduledNotification.objects.create(
            tenant=self.tenant,
            status="sent",
            trigger="absent_occurred",
            send_at=start,
            payload={},
            **occurrence,
        )
        ClassAttendanceAlertDelivery.objects.create(
            session=self.session,
            enrollment=self.rows[2].enrollment,
            outbox=box,
            status="ABSENT",
            actor_id=self.staff.pk,
            automatic=True,
        )
        receipt = NotificationLog.objects.create(
            tenant=owner,
            source_tenant=self.tenant,
            status="failed",
            success=False,
            notification_type=box.trigger,
            target_type="parent",
            target_id=str(student.pk),
            sqs_message_id=str(uuid4()),
            message_mode="alimtalk",
            failure_reason="recipient_contact_changed",
            provider_reference_kind="none",
            **occurrence,
        )
        redis = Mock()
        redis.exists.return_value = 0
        self.enterContext(patch.object(cleanup, "check_mock"))
        self.enterContext(patch.object(cleanup, "owner_id", return_value=owner.pk))
        self.enterContext(patch.object(cleanup, "cache_state", return_value=(redis, ["lock"], ["progress"])))
        for wrong in (
            {"provider_message_id": "real-reference"},
            {"provider_reference_kind": "group"},
            {"provider_reference_kind": None},
            {"status": "ambiguous"},
            {"failure_reason": "another-reason"},
            {"amount_deducted": 1},
            {"target_id": "other"},
        ):
            with self.subTest(wrong=wrong):
                NotificationLog.objects.filter(pk=receipt.pk).update(**wrong)
                with self.assertRaises(CommandError):
                    cleanup.deleted_mock_receipts(self.tenant, start)
                self.assertTrue(NotificationLog.objects.filter(pk=receipt.pk).exists())
                receipt.save()
        self.assertEqual(cleanup.deleted_mock_receipts(self.tenant, start), [receipt.pk])

    def test_split_schedule_provider_envelope_after_outbox_redaction(self):
        from apps.domains.messaging.scheduled import process_due_notifications
        from apps.domains.messaging.services.queue_service import enqueue_alimtalk

        slot = SessionSchedule.objects.create(
            session=self.session, date=self.now.date(), start_time=time(13, 15), label="A반"
        )
        member = SessionScheduleMembership.objects.create(
            schedule=slot,
            session_enrollment=SessionEnrollment.objects.get(
                tenant=self.tenant, session=self.session, enrollment=self.rows[0].enrollment
            ),
        )
        preview = self.request("post", {}, action="preview", schedule=slot.pk).data
        self.assertEqual(preview["eligible_count"], 1)
        self.assertEqual(
            self.request("post", {"token": preview["token"]}, action="confirm", schedule=0).status_code, 409
        )
        self.assertEqual(
            self.request("post", {"token": preview["token"]}, action="confirm", schedule=slot.pk).data,
            {"accepted_count": 1},
        )
        delivery = ClassAttendanceAlertDelivery.objects.select_related("outbox").get()
        box = delivery.outbox
        with patch(
            "apps.domains.messaging.services.enqueue_alimtalk", autospec=enqueue_alimtalk, return_value=True
        ) as mock_queue:
            stats = process_due_notifications(notification_ids=[box.pk], batch_size=1)
        self.assertEqual(stats["sent"], 1)
        wire = dict(mock_queue.call_args.kwargs)
        wire["target_id"] = str(wire["target_id"])
        box.refresh_from_db()
        self.assertTrue(box.payload["redacted"])
        self.assertTrue(class_attendance_delivery_is_current(wire, self.tenant.pk, box.business_idempotency_key))
        member.delete()
        with self.assertRaisesRegex(ValueError, "class_attendance_recipient_changed"):
            assert_class_attendance_delivery_active(wire, self.tenant.pk, box.business_idempotency_key)
        self.assertFalse(ClassAttendanceAlertDelivery.objects.get(pk=delivery.pk).current)
        self.assertEqual(self.request("post", {}, action="preview", schedule=0).data["eligible_count"], 2)

    def test_split_date_uses_slot_clock_and_reports_repeated_admission_failure(self):
        from apps.core.management.commands.check_dev_alerts import rule_messaging_delivery_health

        for i in range(2):
            SessionSchedule.objects.create(
                session=self.session, date=self.now.date(), start_time=time(13, 15), label=f"반{i}"
            )
        ClassAttendanceAlertRule.objects.create(
            lecture=self.lecture,
            enabled=True,
            actor=self.staff,
            activated_at=self.now - timedelta(hours=3),
            default_time="08:00",
        )
        WeeklyGuideGrant.objects.filter(membership=self.member).delete()
        with (
            patch("django.utils.timezone.now", return_value=self.now),
            self.assertLogs("apps.support.attendance.class_alerts", level="ERROR"),
        ):
            self.assertEqual(run_due_class_alerts(lecture_id=self.lecture.pk), 2)
            self.assertEqual(ClassAttendanceAlertRun.objects.exclude(error="").count(), 2)
            with patch("apps.domains.messaging.services.solapi_client.get_solapi_client", return_value=None):
                report = rule_messaging_delivery_health()
        self.assertEqual(report["repeated_failures"]["class_attendance_admission_failed"], 2)
        self.assertIn("class_attendance_admission_failed", [row.get("state") for row in report["rows"]])
