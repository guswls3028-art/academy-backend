"""Contract for reviewed, local-only clinic calendar changes."""

import threading
from datetime import time, timedelta
from unittest.mock import patch

from django.core import signing
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from apps.core.models import TenantMembership
from tests.clinic_fixtures import ClinicAPITestMixin

from apps.domains.clinic.models import ClinicScheduleReceipt, Session, Test as ClinicTest
from apps.domains.clinic.services.schedule_language import parse_instruction


class ScheduleCommandsTest(ClinicAPITestMixin, APITestCase):
    path = "/api/v1/clinic/schedule-commands/"

    def setUp(self):
        self.data = self.setup_api_tenant("schedules")
        self.tenant = self.data["tenant"]
        self.user = self.data["admin_user"]
        self.student = self.data["students"][0]
        self.client.force_authenticate(self.user)
        self.day = timezone.localdate() + timedelta(days=6)
        self.sessions = Session.objects.filter(tenant=self.tenant, date=self.day)

    def session(self, hour=14, room="301호"):
        return self.make_clinic_session(self.tenant, date=self.day, start_time=time(hour), location=room)

    def call(self, endpoint, form, expected=200, tenant=None):
        response = self.client.post(self.path + endpoint + "/", form, format="json", **self._headers(tenant or self.tenant))
        self.assertEqual(response.status_code, expected, response.data)
        return response.data

    def preview(self, command, expected=200):
        return self.call("preview", {"command": command}, expected)

    def confirm_body(self, command):
        result = self.preview(command)
        self.assertTrue(result["proof"], result)
        return dict(command=command, proof=result["proof"], confirm_operation=result["operation"], confirm_count=len(result["rows"]))

    def test_full_grammar_uses_korean_dates_and_requires_explicit_scope(self):
        today = timezone.localdate()
        op = parse_instruction("다음 주 화요일 전체를 1시간 뒤로", today)
        self.assertEqual(op.dates, (today + timedelta(days=8 - today.weekday()),))
        self.assertEqual(op.minutes, 60)
        self.assertIsNone(op.room)
        self.assertEqual(parse_instruction("내일 담당자와 참가자 조회", today).room, None)
        self.assertEqual(parse_instruction("내일 301호 30분 앞으로", today).minutes, -30)
        for invalid in (
            "내일 삭제", "내일 30분 앞으로", "내일 전체 삭제 후 모레 전체 삭제",
            "내일 전체 삭제; 오늘 전체 조회", "내일 15시 60분 301호 0명 생성",
            "내일, 내일 18:00 90분 301호 10명 생성", "2026-02-30 전체 조회",
        ):
            with self.subTest(command=invalid):
                self.preview(invalid, 400)
        self.assertFalse(ClinicScheduleReceipt.objects.exists())

    def test_bulk_create_preview_writes_nothing_and_replay_preserves_same_receipt(self):
        command = "다음 주 화요일, 목요일 오후 4시 60분 301호 정원 8명 생성"
        before = Session.objects.count()
        body = self.confirm_body(command)
        self.assertEqual(Session.objects.count(), before)
        self.assertFalse(ClinicScheduleReceipt.objects.exists())
        self.call("confirm", dict(body, command=command.replace("8명", "9명")), 409)
        self.call("confirm", dict(body, confirm_count=1), 409)
        self.call("confirm", dict(body, confirm_operation="delete"), 409)
        self.assertEqual(self.call("confirm", body)["count"], 2)
        self.assertTrue(self.call("confirm", body)["replayed"])
        sessions = Session.objects.filter(tenant=self.tenant, location="301호")
        self.assertEqual(sessions.count(), 2)
        for session in sessions:
            self.assertEqual(session.created_by_id, self.user.pk)
            self.assertEqual(session.max_participants, 8)
            self.assertEqual(session.start_time, time(16))
            self.assertEqual(session.booking_mode, self.tenant.clinic_booking_mode)
        self.assertEqual(ClinicScheduleReceipt.objects.count(), 1)
        self.assertIsNone(self.preview(command)["proof"])

    def test_adjacent_group_moves_in_each_direction_then_empty_deletion_is_replayable(self):
        self.session(14)
        self.session(15)
        command = f"{self.day} 전체를 1시간 뒤로"
        result = self.preview(command)
        self.assertEqual(result["rows"][0]["before"]["start"], f"{self.day}T14:00")
        self.assertEqual(result["rows"][0]["after"]["start"], f"{self.day}T15:00")
        body = self.confirm_body(command)
        self.call("confirm", body)
        self.assertTrue(self.call("confirm", body)["replayed"])
        self.assertEqual(sorted(self.sessions.values_list("start_time", flat=True)), [time(15), time(16)])
        self.call("confirm", self.confirm_body(f"{self.day} 301호 60분 앞으로"))
        self.assertEqual(sorted(self.sessions.values_list("start_time", flat=True)), [time(14), time(15)])
        remove = self.confirm_body(f"{self.day} 전체 삭제")
        with patch("apps.domains.clinic.views.participant_views._send_clinic_notification") as send:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.call("confirm", remove)["count"], 2)
                self.assertTrue(self.call("confirm", remove)["replayed"])
            send.assert_not_called()
        self.assertFalse(self.sessions.exists())
        self.assertIsNone(self.preview(command)["proof"])

    def test_new_booking_protects_whole_batch_even_if_cancelled_and_names_stay_scoped(self):
        one, two = self.session(14), self.session(16)
        body = self.confirm_body(f"{self.day} 전체 삭제")
        self.make_participant(self.tenant, one, self.student, status="cancelled")
        self.call("confirm", body, 409)
        self.assertEqual(self.sessions.count(), 2)
        self.assertIsNone(self.preview(f"{self.day} 전체를 1시간 뒤로")["proof"])
        self.user.name = "우리 담당자"
        self.user.save(update_fields=["name"])
        one.notification_teacher = self.user
        one.save()
        foreign = self.setup_api_tenant("schedules_other")
        two.notification_teacher = foreign["admin_user"]
        two.save()
        self.make_participant(self.tenant, two, foreign["students"][0])
        self.make_participant(self.tenant, two, self.student, enrollment=foreign["enrollments"][0])
        result = self.preview(f"{self.day} 담당자와 참가자 확인")
        self.assertEqual(result["operation"], "inspect")
        self.assertIsNone(result["proof"])
        first, second = result["rows"]
        self.assertEqual(first["notification_teacher"], "우리 담당자")
        self.assertEqual(first["participants"], [{"name": self.student.name, "status": "cancelled"}])
        self.assertIsNone(second["notification_teacher"])
        self.assertEqual(second["participants"], [])
        self.assertNotIn("phone", str(result))

    def test_test_and_booking_prompt_history_prevent_cascade(self):
        one, two = self.session(14), self.session(16)
        command = f"{self.day} 전체 삭제"
        body = self.confirm_body(command)
        link = self.make_clinic_link(self.data["enrollments"][0], self.data["lec_session"])
        link.booking_prompt = {"session_id": one.pk, "active": False}
        link.save(update_fields=["booking_prompt"])
        ClinicTest.objects.create(tenant=self.tenant, session=two, date=self.day, title="보존")
        self.call("confirm", body, 409)
        result = self.preview(command)
        self.assertIsNone(result["proof"])
        self.assertIn("안내", result["rows"][0]["blocked"][0])
        self.assertIn("시험", result["rows"][1]["blocked"][0])
        self.assertEqual(self.sessions.count(), 2)

    def test_changed_scope_policy_and_conflicts_require_fresh_preview(self):
        self.session()
        command = f"{self.day} 전체를 1시간 뒤로"
        original = self.confirm_body(command)
        self.session(17)
        self.call("confirm", original, 409)
        fresh = self.confirm_body(command)
        self.tenant.clinic_allow_multi_slot_booking_default = not self.tenant.clinic_allow_multi_slot_booking_default
        self.tenant.save(update_fields=["clinic_allow_multi_slot_booking_default"])
        self.call("confirm", fresh, 409)
        self.assertIsNone(self.preview(f"{self.day} 14:00 301호 3시간 뒤로")["proof"])
        self.assertIsNone(self.preview(f"{self.day} 전체 9시간 뒤로")["proof"])
        self.assertEqual(sorted(self.sessions.values_list("start_time", flat=True)), [time(14), time(17)])

    def test_confirmation_scoped_to_tenant_requester_and_current_permissions(self):
        self.session()
        body = self.confirm_body(f"{self.day} 전체 삭제")
        with patch("django.core.signing.time.time", return_value=signing.time.time() + 700):
            self.call("confirm", body, 409)
        other = self.setup_api_tenant("schedules_cross")
        self.client.force_authenticate(other["admin_user"])
        self.call("confirm", body, 409, other["tenant"])
        colleague = self.make_user("schedule_colleague")
        TenantMembership.ensure_active(tenant=self.tenant, user=colleague, role="teacher")
        self.client.force_authenticate(colleague)
        self.call("confirm", body, 409)
        self.client.force_authenticate(self.student.user)
        self.preview(body["command"], 403)
        self.call("confirm", body, 403)
        self.client.force_authenticate(self.user)
        TenantMembership.objects.filter(tenant=self.tenant, user=self.user).update(is_active=False)
        self.call("confirm", body, 403)
        self.assertEqual(self.sessions.count(), 1)

    def test_late_integrity_error_rolls_back_the_whole_group(self):
        from apps.domains.clinic.serializers import ClinicSessionSerializer
        self.session(14)
        self.session(16)
        body = self.confirm_body(f"{self.day} 전체 1시간 뒤로")
        original = ClinicSessionSerializer.update

        def collide(serializer, instance, validated_data):
            if instance.start_time == time(14):
                raise IntegrityError("synthetic conflict")
            return original(serializer, instance, validated_data)

        with patch.object(ClinicSessionSerializer, "update", collide):
            self.call("confirm", body, 409)
        self.assertEqual(sorted(self.sessions.values_list("start_time", flat=True)), [time(14), time(16)])
        self.assertFalse(ClinicScheduleReceipt.objects.exists())


class ScheduleCommandBookingRace(ClinicAPITestMixin, APITransactionTestCase):
    def test_confirm_after_booking_lock_never_removes_the_new_participant(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL row locks")
        from apps.domains.clinic.services import schedule_commands

        data = self.setup_api_tenant("clinic_command_race")
        tenant = data["tenant"]
        headers = self._headers(tenant)
        session = self.make_clinic_session(tenant, date=timezone.localdate() + timedelta(days=5))
        url = "/api/v1/clinic/schedule-commands/"
        command = f"{session.date} 전체 삭제"
        self.client.force_authenticate(data["admin_user"])
        preview = self.client.post(url + "preview/", {"command": command}, format="json", **headers)
        self.assertEqual(preview.status_code, 200, preview.data)
        request = {"command": command, "proof": preview.data["proof"], "confirm_operation": "delete", "confirm_count": 1}
        before_selection = threading.Event()
        outcomes = []
        select = schedule_commands._selection

        def waiting(*args, **kwargs):
            before_selection.set()
            return select(*args, **kwargs)

        def confirm():
            try:
                client = APIClient()
                client.force_authenticate(data["admin_user"])
                result = client.post(url + "confirm/", request, format="json", **headers)
                outcomes.append(result.status_code)
            finally:
                close_old_connections()

        with patch.object(schedule_commands, "_selection", waiting):
            with transaction.atomic():
                locked = Session.objects.select_for_update().get(pk=session.pk)
                self.make_participant(tenant, locked, data["students"][0], data["enrollments"][0])
                worker = threading.Thread(target=confirm)
                worker.start()
                self.assertTrue(before_selection.wait(timeout=12))
            worker.join(timeout=15)
        self.assertEqual(outcomes, [409])
        self.assertEqual(session.participants.count(), 1)
        self.assertFalse(ClinicScheduleReceipt.objects.filter(tenant=tenant).exists())
