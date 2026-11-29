from datetime import datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.utils import timezone
from rest_framework.test import APITestCase

from apps.core.models import TenantMembership
from apps.domains.clinic.tests import ClinicAPITestMixin


class ParticipantPendingStatusTransitionAPITest(APITestCase, ClinicAPITestMixin):
    def setUp(self):
        self.data = self.setup_api_tenant("pending_status_api", student_count=2)
        self.tenant = self.data["tenant"]
        self.admin = self.data["admin_user"]
        self.student = self.data["students"][0]
        self.student.user.tenant = self.tenant
        self.student.user.save(update_fields=["tenant"])

    def test_overnight_reminders_use_personal_end_at_intake_dispatch_and_delivery(self):
        from apps.domains.clinic.models import SessionParticipant
        from apps.domains.messaging.models import AutoSendConfig, MessageTemplate, ScheduledNotification
        from apps.domains.messaging.scheduled import process_due_notifications
        from apps.worker.messaging_worker.sqs_main import _assert_clinic_reminder_delivery_active, send_one_alimtalk

        slot = self.data["clinic_session"]
        day = timezone.localdate()
        slot.date, slot.start_time, slot.duration_minutes, slot.booking_mode = day, time(23), 180, "time_range"
        slot.save()
        first, second = self.data["students"]
        for student, start, end in ((first, time(23, 30), time(0, 30)), (second, time(1), time(2))):
            student.phone = "01011112222"
            student.save(update_fields=["phone"])
            SessionParticipant.objects.create(tenant=self.tenant, session=slot, student=student,
                                              status="booked", booking_start_time=start, booking_end_time=end)
        booked = SessionParticipant.objects.get(session=slot, student=first)
        orphan = SessionParticipant.objects.create(tenant=self.tenant, student=first, status="booked", requested_date=day)
        template = MessageTemplate.objects.create(tenant=self.tenant, category="clinic", name="재촉", body="#{시간} 수업입니다.")
        AutoSendConfig.objects.create(tenant=self.tenant, trigger="clinic_reminder", template=template, enabled=True)
        self.client.force_authenticate(user=self.admin)
        headers = self._headers(self.tenant)
        group = f"/api/v1/clinic/sessions/{slot.pk}/send_reminder/"
        single = f"/api/v1/clinic/participants/{booked.pk}/remind/"
        cutoff = timezone.make_aware(datetime.combine(day + timedelta(days=1), time(0, 30)))
        key = {"request_id": str(uuid4())}
        rows = ScheduledNotification.objects.filter(tenant=self.tenant, trigger="clinic_reminder")
        self.assertEqual(self.client.get(f"/api/v1/clinic/participants/{booked.pk}/", **headers).data["manual_reminder_until"], cutoff.isoformat())
        self.assertIsNone(self.client.get(f"/api/v1/clinic/participants/{orphan.pk}/", **headers).data["manual_reminder_until"])
        self.assertEqual(self.client.post(f"/api/v1/clinic/participants/{orphan.pk}/remind/", {}, format="json", **headers).status_code, 404)
        with patch("django.utils.timezone.now", return_value=cutoff - timedelta(seconds=1)):
            for _ in range(2):
                self.assertEqual(self.client.post(single, key, format="json", **headers).status_code, 200)
            self.assertEqual(rows.count(), 1)
            original = rows.get()
            delivery = {**original.payload, "business_idempotency_key": original.business_idempotency_key}
            _assert_clinic_reminder_delivery_active(delivery, business_tenant_id=self.tenant.pk)
        with patch("django.utils.timezone.now", return_value=cutoff):
            self.assertEqual(self.client.post(single, key, format="json", **headers).status_code, 409)
            with patch("apps.domains.messaging.services.enqueue_alimtalk") as queue:
                process_due_notifications(batch_size=10)
                queue.assert_not_called()
            original.refresh_from_db()
            self.assertEqual(original.status, "cancelled")
            self.assertNotIn("to", original.payload)
            def before_provider():
                _assert_clinic_reminder_delivery_active(delivery, business_tenant_id=self.tenant.pk)
                return True

            with patch("apps.worker.messaging_worker.sqs_main._get_solapi_client") as provider:
                failed = send_one_alimtalk(SimpleNamespace(), to="01011112222", sender="01022223333", pf_id="PF",
                                          template_id="KA", replacements=[], before_provider_call=before_provider)
                self.assertEqual((failed["provider_called"], failed["reason"]), (False, "clinic_booking_closed"))
                provider.return_value.send.assert_not_called()
            batch = self.client.post(group, {}, format="json", **headers)
            self.assertEqual((batch.status_code, batch.data["sent"], batch.data["skipped"]), (200, 1, 1))
            valid = rows.exclude(pk=original.pk).get()
            self.assertEqual(valid.payload["target_id"], second.pk)
            self.assertIn("01:00", valid.payload["text"])
            group_delivery = {**valid.payload, "business_idempotency_key": valid.business_idempotency_key}
            observer = {**group_delivery, "target_type": "messaging_observer", "target_id": "user:7", "origin_id": f"outbox:{valid.pk}"}
            for message in (group_delivery, observer):
                _assert_clinic_reminder_delivery_active(message, business_tenant_id=self.tenant.pk)
        with patch("django.utils.timezone.now", return_value=cutoff + timedelta(minutes=90)):
            self.assertEqual(self.client.post(group, {}, format="json", **headers).status_code, 409)
            for message in (group_delivery, observer):
                with self.assertRaisesRegex(ValueError, "clinic_booking_closed"):
                    _assert_clinic_reminder_delivery_active(message, business_tenant_id=self.tenant.pk)
        remaining = SessionParticipant.objects.get(session=slot, student=second)
        with patch("django.utils.timezone.now", return_value=cutoff + timedelta(minutes=35)):
            corrected = self.client.patch(f"/api/v1/clinic/participants/{remaining.pk}/set_status/",
                                          {"status": "no_show"}, format="json", **headers)
            self.assertEqual(corrected.status_code, 200)
            for message in (group_delivery, observer):
                with self.assertRaisesRegex(ValueError, "clinic_booking_closed"):
                    _assert_clinic_reminder_delivery_active(message, business_tenant_id=self.tenant.pk)
        booked.refresh_from_db()
        self.assertEqual((booked.status, booked.checked_in_at, booked.completed_at), ("booked", None, None))

    def _book_fixed_reminder(self):
        from apps.domains.messaging.models import AutoSendConfig, MessageTemplate

        slot = self.make_clinic_session(self.tenant, date=timezone.localdate() + timedelta(days=2), start_time=time(15))
        self.student.phone = "01011112222"
        self.student.save(update_fields=["phone"])
        template = MessageTemplate.objects.create(tenant=self.tenant, category="clinic", name="재촉", body="#{날짜} #{시간} #{장소}")
        AutoSendConfig.objects.create(tenant=self.tenant, trigger="clinic_reminder", template=template, enabled=True)
        self.client.force_authenticate(user=self.admin)
        return slot, self.make_participant(self.tenant, slot, self.student), self._headers(self.tenant)

    def test_range_start_reminder_stops_after_staff_changes_the_room(self):
        from apps.domains.clinic.models import SessionParticipant
        from apps.domains.messaging.models import AutoSendConfig, MessageTemplate, ScheduledNotification
        from apps.domains.messaging.scheduled import _clinic_participant_reminder_is_stale
        from apps.support.clinic.session_dependencies import send_due_clinic_reminders
        from apps.worker.messaging_worker.sqs_main import _assert_clinic_reminder_delivery_active

        day = timezone.localdate() + timedelta(days=1)
        slot = self.data["clinic_session"]
        slot.date, slot.start_time, slot.duration_minutes, slot.booking_mode = day, time(15), 120, "time_range"
        slot.location = "기존 강의실"
        slot.save()
        self.student.phone = "01011112222"
        self.student.save(update_fields=["phone"])
        SessionParticipant.objects.create(tenant=self.tenant, student=self.student, session=slot, status="booked",
                                          booking_start_time=time(16), booking_end_time=time(17))
        template = MessageTemplate.objects.create(tenant=self.tenant, category="clinic", name="재촉", body="#{장소}에서 시작합니다.")
        AutoSendConfig.objects.create(tenant=self.tenant, trigger="clinic_reminder", enabled=True, minutes_before=30, template=template)
        now = timezone.make_aware(datetime.combine(day, time(15, 30)))
        self.client.force_authenticate(user=self.admin)
        with patch("django.utils.timezone.now", return_value=now):
            result = send_due_clinic_reminders(now=now, tenant_id=self.tenant.pk)
            self.assertEqual(result["sent"], 1, result)
            row = ScheduledNotification.objects.get(tenant=self.tenant, trigger="clinic_reminder")
            message = {"event_type": "clinic_reminder", "domain_object_id": row.origin_id, "origin_id": row.origin_id,
                       "business_idempotency_key": row.business_idempotency_key}
            self.assertFalse(_clinic_participant_reminder_is_stale(row))
            _assert_clinic_reminder_delivery_active(message, business_tenant_id=self.tenant.pk)
        with patch("django.utils.timezone.now", return_value=now + timedelta(minutes=1)):
            edited = self.client.patch(f"/api/v1/clinic/sessions/{slot.pk}/", {"location": "변경 강의실"},
                                       format="json", **self._headers(self.tenant))
            self.assertEqual(edited.status_code, 200, edited.data)
            self.assertTrue(_clinic_participant_reminder_is_stale(row))
            with self.assertRaisesRegex(ValueError, "clinic_booking_closed"):
                _assert_clinic_reminder_delivery_active(message, business_tenant_id=self.tenant.pk)

    def test_fixed_booking_updates_invalidate_prior_delivery_and_allow_new_staff_requests(self):
        from apps.domains.messaging.models import ScheduledNotification
        from apps.domains.messaging.clinic_booking_notices import clinic_reminder_is_current

        slot, booked, headers = self._book_fixed_reminder()
        group = f"/api/v1/clinic/sessions/{slot.pk}/send_reminder/"
        single = f"/api/v1/clinic/participants/{booked.pk}/remind/"
        rows = ScheduledNotification.objects.filter(tenant=self.tenant, trigger="clinic_reminder")
        def accepted(path, body):
            response = self.client.post(path, body, format="json", **headers)
            self.assertEqual(response.status_code, 200, response.data)
            return response.data

        def current(row, *, legacy=False):
            body = {**row.payload, "business_idempotency_key": row.business_idempotency_key}
            if legacy:
                rows.filter(pk=row.pk).update(clinic_reminder_guard=None)
                try:
                    return clinic_reminder_is_current(tenant_id=self.tenant.pk, payload=body)
                finally:
                    rows.filter(pk=row.pk).update(clinic_reminder_guard=row.clinic_reminder_guard)
            return clinic_reminder_is_current(tenant_id=self.tenant.pk, payload=body)

        accepted(single, {"request_id": str(uuid4())})
        accepted(group, {})
        old = list(rows)
        self.assertEqual(len(old), 2)
        for row in old:
            self.assertTrue(current(row))
            self.assertTrue(current(row, legacy=True))
        new_day = slot.date + timedelta(days=1)
        changed = self.client.patch(f"/api/v1/clinic/sessions/{slot.pk}/", {
            "date": new_day.isoformat(), "start_time": "16:10", "location": "새 교실",
        }, format="json", **headers)
        self.assertEqual(changed.status_code, 200, changed.data)
        for row in old:
            self.assertFalse(current(row))
            self.assertFalse(current(row, legacy=True))
        self.assertEqual(accepted(group, {})["sent"], 1)
        self.assertEqual(accepted(group, {})["deduplicated"], 1)
        accepted(single, {"request_id": str(uuid4())})
        fresh = list(rows.exclude(pk__in=[row.pk for row in old]))
        self.assertEqual(len(fresh), 2)
        for row in fresh:
            self.assertTrue(current(row))
            self.assertIn("16:10", row.payload["text"])
            self.assertIn("새 교실", row.payload["text"])
        self.assertEqual(len(set(rows.values_list("business_idempotency_key", flat=True))), 4)
        # Changing only a displayed location also invalidates messages for the same participant and window.
        moved = self.client.patch(f"/api/v1/clinic/sessions/{slot.pk}/", {"location": "다른 교실"}, format="json", **headers)
        self.assertEqual(moved.status_code, 200)
        self.assertFalse(any(current(row) for row in fresh))

    def test_rebooking_a_session_does_not_reactivate_its_original_batch_receipt(self):
        from apps.domains.messaging.models import ScheduledNotification
        from apps.domains.messaging.clinic_booking_notices import clinic_reminder_is_current

        slot, booked, headers = self._book_fixed_reminder()
        other = self.make_clinic_session(self.tenant, date=slot.date + timedelta(days=2), start_time=time(17))
        group = f"/api/v1/clinic/sessions/{slot.pk}/send_reminder/"
        self.assertEqual(self.client.post(group, {}, format="json", **headers).status_code, 200)
        original = ScheduledNotification.objects.get(tenant=self.tenant, trigger="clinic_reminder")
        # Staff moves A to B and then back to A through the normal booking workflow.
        last = booked.pk
        for destination in (other, slot):
            change = self.client.post(f"/api/v1/clinic/participants/{last}/change-booking/",
                                      {"new_session_id": destination.pk}, format="json", **headers)
            self.assertEqual(change.status_code, 200, change.data)
            last = change.data["id"]
        self.assertNotEqual(booked.pk, last)
        for guard in (original.clinic_reminder_guard, None):
            ScheduledNotification.objects.filter(pk=original.pk).update(clinic_reminder_guard=guard)
            payload = {**original.payload, "business_idempotency_key": original.business_idempotency_key}
            self.assertFalse(clinic_reminder_is_current(tenant_id=self.tenant.pk, payload=payload))
        again = self.client.post(group, {}, format="json", **headers)
        self.assertEqual((again.status_code, again.data["sent"]), (200, 1))
        fresh = ScheduledNotification.objects.exclude(pk=original.pk).get(tenant=self.tenant, trigger="clinic_reminder")
        self.assertTrue(clinic_reminder_is_current(tenant_id=self.tenant.pk, payload={
            **fresh.payload, "business_idempotency_key": fresh.business_idempotency_key,
        }))

    def test_repeat_without_any_eligible_tick_rejects_before_the_immediate_receipt(self):
        from apps.domains.messaging.models import ScheduledNotification

        slot, participant, headers = self._book_fixed_reminder()
        before_close = timezone.make_aware(datetime.combine(slot.date, time(15, 55)))
        with patch("django.utils.timezone.now", return_value=before_close):
            response = self.client.post(f"/api/v1/clinic/participants/{participant.pk}/remind/", {
                "mode": "repeat", "send_to": "both", "interval_minutes": 10,
                "repeat_until": (before_close + timedelta(minutes=25)).isoformat(),
            }, format="json", **headers)
        self.assertEqual((response.status_code, response.data["status"]), (400, "invalid_schedule"))
        self.assertIn("1회", response.data["detail"])
        self.assertFalse(ScheduledNotification.objects.filter(tenant=self.tenant, trigger="clinic_reminder").exists())

    def test_staff_can_approve_pending_booking(self):
        self.client.force_authenticate(user=self.admin)
        participant = self.make_participant(
            self.tenant,
            self.data["clinic_session"],
            self.student,
            status="pending",
        )

        resp = self.client.patch(
            f"/api/v1/clinic/participants/{participant.id}/set_status/",
            {"status": "booked"},
            format="json",
            **self._headers(self.tenant),
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        participant.refresh_from_db()
        self.assertEqual(participant.status, "booked")
        self.assertEqual(participant.status_changed_by_id, self.admin.id)

    def test_staff_can_correct_no_show_to_attended_and_preserve_study_completion(self):
        self.client.force_authenticate(user=self.admin)
        participant = self.make_participant(
            self.tenant,
            self.data["clinic_session"],
            self.student,
            status="no_show",
        )
        participant.completed_at = timezone.now()
        participant.completed_by = self.admin
        participant.save(update_fields=["completed_at", "completed_by"])

        resp = self.client.patch(
            f"/api/v1/clinic/participants/{participant.id}/set_status/",
            {"status": "attended"},
            format="json",
            **self._headers(self.tenant),
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        participant.refresh_from_db()
        self.assertEqual(participant.status, "attended")
        self.assertIsNotNone(participant.completed_at)
        self.assertEqual(participant.completed_by_id, self.admin.id)

    @patch(
        "apps.domains.clinic.views.participant_views.send_clinic_reminder_for_participant",
        return_value={"status": "ok", "sent": 1, "skipped": 0},
    )
    def test_staff_can_remind_one_booked_participant(self, mock_remind):
        self.client.force_authenticate(user=self.admin)
        participant = self.make_participant(
            self.tenant,
            self.data["clinic_session"],
            self.student,
            status="booked",
        )

        resp = self.client.post(
            f"/api/v1/clinic/participants/{participant.id}/remind/",
            **self._headers(self.tenant),
        )

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["sent"], 1)
        mock_remind.assert_called_once_with(
            tenant_id=self.tenant.id,
            participant_id=participant.id,
            actor_id=self.admin.id,
        )

    def test_staff_cannot_remind_no_show_participant(self):
        self.client.force_authenticate(user=self.admin)
        participant = self.make_participant(
            self.tenant,
            self.data["clinic_session"],
            self.student,
            status="no_show",
        )

        resp = self.client.post(
            f"/api/v1/clinic/participants/{participant.id}/remind/",
            **self._headers(self.tenant),
        )

        self.assertEqual(resp.status_code, 409, resp.data)

    @patch(
        "apps.domains.clinic.views.participant_views.send_clinic_reminder_for_participant",
        return_value={"status": "delivery_failed", "sent": 0, "skipped": 1},
    )
    def test_staff_reminder_reports_delivery_configuration_failure(self, _mock_remind):
        self.client.force_authenticate(user=self.admin)
        participant = self.make_participant(
            self.tenant,
            self.data["clinic_session"],
            self.student,
            status="booked",
        )

        resp = self.client.post(
            f"/api/v1/clinic/participants/{participant.id}/remind/",
            **self._headers(self.tenant),
        )

        self.assertEqual(resp.status_code, 503, resp.data)
        self.assertIn("알림 설정과 학생 전화번호", resp.data["detail"])

    def test_staff_cannot_mark_pending_attended_without_approval(self):
        self.client.force_authenticate(user=self.admin)
        participant = self.make_participant(
            self.tenant,
            self.data["clinic_session"],
            self.student,
            status="pending",
        )

        resp = self.client.patch(
            f"/api/v1/clinic/participants/{participant.id}/set_status/",
            {"status": "attended"},
            format="json",
            **self._headers(self.tenant),
        )

        self.assertEqual(resp.status_code, 400, resp.data)
        participant.refresh_from_db()
        self.assertEqual(participant.status, "pending")

    def test_non_staff_member_cannot_use_staff_status_transition(self):
        member = self.make_user("non_staff_pending_status_api")
        TenantMembership.objects.create(
            user=member,
            tenant=self.tenant,
            role="student",
            is_active=True,
        )
        self.client.force_authenticate(user=member)
        participant = self.make_participant(
            self.tenant,
            self.data["clinic_session"],
            self.student,
            status="pending",
        )

        resp = self.client.patch(
            f"/api/v1/clinic/participants/{participant.id}/set_status/",
            {"status": "booked"},
            format="json",
            **self._headers(self.tenant),
        )

        self.assertEqual(resp.status_code, 403, resp.data)
        participant.refresh_from_db()
        self.assertEqual(participant.status, "pending")

    def test_student_cannot_send_participant_reminder(self):
        self.client.force_authenticate(user=self.student.user)
        participant = self.make_participant(
            self.tenant,
            self.data["clinic_session"],
            self.student,
            status="booked",
        )

        resp = self.client.post(
            f"/api/v1/clinic/participants/{participant.id}/remind/",
            **self._headers(self.tenant),
        )

        self.assertEqual(resp.status_code, 403, resp.data)

    def test_student_can_still_cancel_own_pending_booking(self):
        self.client.force_authenticate(user=self.student.user)
        participant = self.make_participant(
            self.tenant,
            self.data["clinic_session"],
            self.student,
            status="pending",
        )

        with patch(
            "apps.domains.clinic.services.lifecycle.send_clinic_event_notification",
            return_value=True,
        ) as notify:
            resp = self.client.patch(
                f"/api/v1/clinic/participants/{participant.id}/set_status/",
                {"status": "cancelled", "send_to": "parent"},
                format="json",
                **self._headers(self.tenant),
            )

        self.assertEqual(resp.status_code, 200, resp.data)
        participant.refresh_from_db()
        self.assertEqual(participant.status, "cancelled")
        self.assertEqual(participant.status_changed_by_id, self.student.user_id)
        self.assertEqual(notify.call_count, 2)
        self.assertEqual(
            [captured.kwargs["send_to"] for captured in notify.call_args_list],
            ["parent", "student"],
        )
        for captured in notify.call_args_list:
            self.assertEqual(captured.kwargs["tenant"], self.tenant)
            self.assertEqual(captured.kwargs["trigger"], "clinic_cancelled")
            self.assertEqual(captured.kwargs["student"], self.student)
