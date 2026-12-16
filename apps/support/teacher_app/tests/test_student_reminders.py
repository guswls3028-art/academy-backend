from base64 import b64encode
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.enrollment.test_support import create_enrollment_fixture, create_session_enrollment_fixture
from apps.domains.homework.test_support import create_homework_assignment_fixture
from apps.domains.homework_results.test_support import create_homework_fixture
from apps.domains.lectures.test_support import create_lecture_fixture, create_session_fixture
from apps.domains.teacher_app.models import StudentReminder, StudentReminderDelivery, PushSubscription, StudentPushDevice
from apps.domains.teacher_app.push.reminder_dispatch import run_due_student_reminders
from apps.support.teacher_app.ops_assistant_dependencies import Attendance, Student


@override_settings(STUDENT_VAPID_PUBLIC_KEY="test-key", STUDENT_VAPID_PRIVATE_KEY="test-only")
class StudentReminderTest(TestCase):
    def setUp(self):
        self.client_factory = APIRequestFactory()
        self.tenant = Tenant.objects.create(code="qa-push", name="qa-push", is_active=True)
        self.other = Tenant.objects.create(code="qa-other", name="qa-other", is_active=True)
        self.teacher = self.account("teacher")
        self.parent = self.account("parent")
        self.user = self.account("student")
        self.student = Student.objects.create(
            tenant=self.tenant, user=self.user, name="테스트", ps_number="ST-PUSH",
            phone="01011112222", parent_phone="01033334444", omr_code="99010199",
        )
        self.lecture = create_lecture_fixture(tenant=self.tenant, title="수학", name="수학", subject="MATH")
        self.session = create_session_fixture(lecture=self.lecture, order=1, title="1차시")
        self.hw = create_homework_fixture(tenant=self.tenant, session=self.session, title="연습")
        self.enrollment = create_enrollment_fixture(tenant=self.tenant, student=self.student, lecture=self.lecture)
        create_session_enrollment_fixture(tenant=self.tenant, session=self.session, enrollment=self.enrollment)
        create_homework_assignment_fixture(tenant=self.tenant, session=self.session, homework=self.hw, enrollment=self.enrollment)
        point = generate_private_key(SECP256R1()).public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        self.keys = {
            "endpoint": "https://web.push.apple.com/qa-student",
            "p256dh_key": b64encode(point).decode(),
            "auth_key": b64encode(bytes(16)).decode(),
        }
        self.url = f"/api/v1/teacher-app/push/homework/{self.hw.pk}/"
        self.future = (timezone.now() + timedelta(hours=3)).isoformat()

    def account(self, role):
        user = get_user_model().objects.create_user(username="push-" + role, name=role, tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=user, role=role)
        return user

    def request(self, method, path, user, data=None, *, tenant=None, support=False, fmt="json"):
        request = getattr(self.client_factory, method)(path, data=data, format=fmt)
        request.tenant = tenant or self.tenant
        if support:
            request.student_support_session_id = "qa-support"
        force_authenticate(request, user=user)
        match = resolve(path.split("?", 1)[0])
        return match.func(request, **match.kwargs)

    def device(self, action="subscribe", **kwargs):
        return self.request("post", f"/api/v1/student/push/{action}/", kwargs.pop("user", self.user), self.keys, **kwargs)

    def save(self, send_at, expected_id=None, expected_state=None):
        return self.request("put", self.url, self.teacher, {
            "send_at": send_at, "expected_id": expected_id,
            "expected_state": expected_state or ("scheduled" if expected_id else "none"),
        })

    def due(self):
        response = self.save(self.future)
        self.assertEqual(response.status_code, 200, response.data)
        StudentReminder.objects.filter(tenant=self.tenant, id=response.data["id"]).update(
            send_at=timezone.now() - timedelta(seconds=1),
        )
        return response.data["id"]

    def test_isolated_development_check_rolls_back(self):
        from apps.core.services.weekly_guide_development_scenario import check_student_reminder

        check_student_reminder(self.tenant, self.session, self.enrollment, self.teacher)
        self.assertFalse(StudentReminder.objects.exists())
        self.assertFalse(StudentPushDevice.objects.exists())

    def test_student_only_explicit_consent(self):
        self.assertEqual(self.device("status").data, {"subscribed": False})
        self.assertEqual(self.device(user=self.parent).status_code, 403)
        self.assertEqual(self.device(user=self.teacher).status_code, 403)
        self.assertEqual(self.device(support=True).status_code, 403)
        self.assertEqual(self.device(tenant=self.other).status_code, 403)
        with self.settings(STUDENT_VAPID_PRIVATE_KEY=""):
            self.assertEqual(self.device().status_code, 503)
        self.assertFalse(StudentPushDevice.objects.exists())
        for _ in range(2):
            self.assertEqual(self.device().data, {"subscribed": True})
        self.assertEqual(StudentPushDevice.objects.count(), 1)
        self.assertEqual(self.device("status").data, {"subscribed": True})
        self.assertEqual(self.device("unsubscribe").data, {"subscribed": False})
        self.assertEqual(self.device("status").data, {"subscribed": False})
        self.keys["endpoint"] = "https://example.com/qa"
        self.assertEqual(self.device().status_code, 400)

    def test_cannot_register_staff_endpoint_as_student(self):
        PushSubscription.objects.create(tenant=self.tenant, user=self.teacher, **self.keys)
        self.assertEqual(self.device().status_code, 409)
        self.assertFalse(StudentPushDevice.objects.exists())

    def test_teacher_time_readback_conflicts_and_cancel(self):
        for user in (self.user, self.parent):
            self.assertEqual(self.request("get", self.url, user).status_code, 403)
        self.assertEqual(self.request("get", self.url, self.teacher, tenant=self.other).status_code, 403)
        self.assertEqual(self.save(timezone.now().isoformat()).status_code, 400)
        slot = self.save(self.future).data
        self.assertEqual(slot["state"], "scheduled")
        self.assertEqual(self.save(self.future).data, slot)
        self.assertEqual(self.request("get", self.url, self.teacher).data["id"], slot["id"])
        new_time = (timezone.now() + timedelta(days=1)).isoformat()
        self.assertEqual(self.save(new_time).status_code, 409)
        new_slot = self.save(new_time, slot["id"]).data
        self.assertEqual(self.save(None, slot["id"]).status_code, 409)
        self.assertEqual(self.save(None, new_slot["id"]).data["state"], "cancelled")
        self.assertEqual(self.save(self.future, new_slot["id"]).status_code, 409)
        self.assertEqual(self.save(new_time, new_slot["id"], "cancelled").data["state"], "scheduled")

    @patch("pywebpush.webpush")
    def test_scheduler_respects_time_and_device_receipts(self, send):
        self.device()
        slot = self.save(self.future).data
        run_due_student_reminders()
        send.assert_not_called()
        StudentReminder.objects.filter(pk=slot["id"]).update(send_at=timezone.now() - timedelta(seconds=1))
        for _ in range(2):
            call_command("process_scheduled_notifications", stdout=StringIO())
        send.assert_called_once()
        self.assertNotIn(self.hw.title, send.call_args.kwargs["data"])
        result = self.request("get", self.url, self.teacher).data
        self.assertEqual((result["state"], result["accepted"]), ("finished", 1))
        self.assertEqual(self.save(self.future, result["id"]).status_code, 409)
        self.assertEqual(StudentReminder.objects.count(), 1)

    @patch("pywebpush.webpush")
    def test_submission_between_scheduling_and_dispatch(self, send):
        self.device()
        self.due()
        path = f"/api/v1/submissions/submissions/homework/{self.hw.pk}/media/"
        with patch("apps.domains.submissions.services.homework_media.upload_fileobj_to_r2"):
            response = self.request("post", path, self.user, {
                "enrollment_id": self.enrollment.pk, "client_file_id": str(uuid4()),
                "upload_batch_id": str(uuid4()), "position": 0,
                "file": SimpleUploadedFile("qa.jpg", bytes.fromhex("ffd8ffe0") + b"sample", content_type="image/jpeg"),
            }, fmt="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(run_due_student_reminders(), 0)
        send.assert_not_called()

    @patch("pywebpush.webpush")
    def test_absent_and_disconnected_devices(self, send):
        self.device()
        self.due()
        Attendance.objects.create(tenant=self.tenant, session=self.session, enrollment=self.enrollment, status="ABSENT")
        self.assertEqual(run_due_student_reminders(), 0)
        send.assert_not_called()

    @patch("pywebpush.webpush")
    def test_transient_rejection_does_not_repeat_accepted_device(self, send):
        self.device()
        self.keys["endpoint"] += "-second"
        self.device()
        self.due()
        error = RuntimeError("provider")
        error.response = SimpleNamespace(status_code=503)
        send.side_effect = [None, error, None]
        for _ in range(3):
            self.assertEqual(run_due_student_reminders(), 0)
        self.assertEqual(send.call_count, 3)
        self.assertEqual(self.request("get", self.url, self.teacher).data["accepted"], 2)

    @patch("pywebpush.webpush")
    def test_disabling_tenant_stops_remaining_deliveries(self, send):
        self.device()
        self.keys["endpoint"] += "-second"
        self.device()
        self.due()
        send.side_effect = lambda **kwargs: Tenant.objects.filter(pk=self.tenant.pk).update(is_active=False)
        self.assertEqual(run_due_student_reminders(), 0)
        send.assert_called_once()

    @patch("pywebpush.webpush")
    def test_does_not_repeat_in_flight_delivery_after_restart(self, send):
        self.device()
        pk = self.due()
        StudentReminder.objects.filter(pk=pk).update(state="running")
        StudentReminderDelivery.objects.create(
            reminder_id=pk, device_id=StudentPushDevice.objects.get().id, state="sending", attempts=1,
        )
        self.assertEqual(run_due_student_reminders(), 1)
        self.assertEqual(run_due_student_reminders(), 0)
        self.assertEqual(StudentReminderDelivery.objects.get().state, "failed")
        send.assert_not_called()

    @patch("pywebpush.webpush", side_effect=TimeoutError)
    def test_unknown_receipt_signals_scheduler_without_resend(self, send):
        self.device()
        self.due()
        with self.assertRaisesRegex(CommandError, "Student reminder failed"):
            call_command("process_scheduled_notifications", stdout=StringIO())
        self.assertEqual(run_due_student_reminders(), 0)
        self.assertEqual(self.request("get", self.url, self.teacher).data["failed"], 1)
        send.assert_called_once()

    @patch("pywebpush.webpush")
    def test_opt_out_and_expired_endpoint(self, send):
        self.device()
        self.keys["endpoint"] += "-removed"
        self.device()
        self.due()
        self.device("unsubscribe")
        error = RuntimeError("expired")
        error.response = SimpleNamespace(status_code=410)
        send.side_effect = error
        self.assertEqual(run_due_student_reminders(), 0)
        send.assert_called_once()
        self.assertFalse(StudentPushDevice.objects.exists())

    @patch("pywebpush.webpush")
    def test_teacher_loses_access_before_send(self, send):
        self.device()
        self.due()
        TenantMembership.objects.filter(tenant=self.tenant, user=self.teacher).update(is_active=False)
        self.assertEqual(run_due_student_reminders(), 0)
        send.assert_not_called()

    def exam(self):
        from apps.domains.exams.models import Exam, ExamEnrollment

        exam = Exam.objects.create(tenant=self.tenant, title="시험")
        exam.sessions.add(self.session)
        ExamEnrollment.objects.create(exam=exam, enrollment=self.enrollment)
        self.url = f"/api/v1/teacher-app/push/exam/{exam.pk}/"
        return exam

    def survey(self):
        from apps.domains.surveys.models import Survey, SurveyRecipient

        survey = Survey.objects.create(tenant=self.tenant, title="설문", status="open")
        SurveyRecipient.objects.create(tenant=self.tenant, survey=survey, student=self.student)
        self.url = f"/api/v1/teacher-app/push/survey/{survey.pk}/"
        return survey

    def report(self, notify=True, **period):
        from urllib.parse import urlencode
        from apps.domains.community.models import CommunityNotification

        self.url = "/api/v1/teacher-app/push/school-report/?" + urlencode(period)
        if notify:
            CommunityNotification.objects.create(
                tenant=self.tenant, recipient=self.user,
                kind=CommunityNotification.KIND_SCHOOL_REPORT_REQUEST, payload=period,
            )

    @patch("pywebpush.webpush")
    def test_independent_scopes_same_schedule_time(self, send):
        self.device()
        paths = [self.url]
        self.exam()
        paths.append(self.url)
        self.survey()
        paths.append(self.url)
        self.report(academic_year=2026, semester=1, exam_round="first")
        paths.append(self.url)
        for self.url in paths:
            self.assertEqual(self.request("get", self.url, self.user).status_code, 403)
            self.assertEqual(self.request("get", self.url, self.teacher).data["state"], "none")
            self.assertEqual(self.save(self.future).status_code, 200)
        StudentReminder.objects.filter(tenant=self.tenant).update(send_at=timezone.now() - timedelta(seconds=2))
        self.assertEqual(run_due_student_reminders(), 0)
        self.assertEqual(run_due_student_reminders(), 0)
        self.assertEqual(send.call_count, 4)
        for url in paths:
            self.assertEqual(self.request("get", url, self.teacher).data["accepted"], 1)
        for call in send.call_args_list:
            self.assertNotIn(self.student.name, call.kwargs["data"])

    @patch("pywebpush.webpush")
    def test_pending_exam_submission_and_recorded_result_excluded(self, send):
        from apps.domains.results.models import Result
        from apps.domains.submissions.models import Submission

        self.device()
        exam = self.exam()
        self.due()
        Submission.objects.create(
            tenant=self.tenant, user=self.user, enrollment=self.enrollment,
            target_type="exam", target_id=exam.pk, source="online", status=Submission.Status.SUBMITTED,
        )
        graded = self.exam()
        self.due()
        Result.objects.create(
            target_type="exam", target_id=graded.pk, enrollment=self.enrollment, total_score=90, max_score=100,
        )
        self.assertEqual(run_due_student_reminders(), 0)
        send.assert_not_called()

    @patch("pywebpush.webpush")
    def test_survey_answer_and_closed_survey_excluded(self, send):
        from apps.domains.surveys.models import SurveyResponse

        self.device()
        survey = self.survey()
        self.due()
        SurveyResponse.objects.create(tenant=self.tenant, survey=survey, student=self.student, submitted_by=self.parent)
        closed = self.survey()
        self.due()
        closed.status = "closed"
        closed.save(update_fields=["status"])
        self.assertEqual(run_due_student_reminders(), 0)
        send.assert_not_called()

    @patch("pywebpush.webpush")
    def test_report_only_requested_outstanding_exact_period(self, send):
        from apps.domains.results.models import StudentReportedScore

        self.device()
        term = {"academic_year": 2026, "semester": 1, "exam_round": "second"}
        self.report(**term)
        self.due()
        StudentReportedScore.objects.create(
            tenant=self.tenant, student=self.student, direct_entry=True, source="school_exam",
            subject="수학", status="self_entered", score=90, max_score=100, **term,
        )
        self.report(notify=False, academic_year=2026, semester=2, exam_round="second")
        self.due()
        self.report(academic_year=2026, source="national_mock", exam_month=3)
        pending = self.due()
        self.assertEqual(run_due_student_reminders(), 0)
        send.assert_called_once()
        self.assertEqual(StudentReminderDelivery.objects.get(state="accepted").reminder_id, pending)

    def test_denies_outside_period_invalid_term_and_foreign_target(self):
        exam = self.exam()
        exam.close_at = timezone.now() + timedelta(minutes=20)
        exam.save(update_fields=["close_at"])
        self.assertEqual(self.save(self.future).status_code, 400)
        exam.tenant = self.other
        exam.save(update_fields=["tenant"])
        self.assertEqual(self.request("get", self.url, self.teacher).status_code, 404)
        survey = self.survey()
        survey.opens_at = timezone.now() + timedelta(days=1)
        survey.save(update_fields=["opens_at"])
        self.assertEqual(self.save(self.future).status_code, 400)
        survey.tenant = self.other
        survey.save(update_fields=["tenant"])
        self.assertEqual(self.request("get", self.url, self.teacher).status_code, 404)
        self.report(notify=False, academic_year=2026)
        self.assertEqual(self.save(self.future).status_code, 400)
        self.assertFalse(StudentReminder.objects.exists())
