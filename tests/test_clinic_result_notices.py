from unittest.mock import patch

from django.test import TestCase

from apps.domains.clinic.tests import ClinicTestMixin
from apps.domains.exams.models import Exam
from apps.domains.homework_results.models import Homework
from apps.domains.messaging.alimtalk_content_builders import build_unified_replacements
from apps.domains.messaging.default_templates import DEFAULT_TEMPLATES
from apps.domains.progress.services.clinic_resolution_service import ClinicResolutionService as Service
from apps.domains.results.models.exam_attempt import ExamAttempt
from apps.support.progress.clinic_resolution_notification_dependencies import send_clinic_resolution_notification


class ClinicResultNotices(ClinicTestMixin, TestCase):
    def setUp(self):
        d = self.setup_full_tenant("result_notice", student_count=1)
        self.tenant = d["tenant"]
        self.session = d["lec_session"]
        self.enrollment = d["enrollments"][0]
        self.exam = Exam.objects.create(tenant=self.tenant, title="생명 시스템", exam_type="regular")
        self.exam.sessions.add(self.session)
        self.link = self.make_clinic_link(self.enrollment, self.session, source_id=self.exam.pk)
        self.send = self.enterContext(patch("apps.domains.messaging.services.send_event_notification"))
        self.enterContext(patch("apps.domains.progress.services.clinic_resolution_service._dispatch_progress_for_link"))

    def card(self, call, body=None):
        trigger = call.kwargs["trigger"]
        values = build_unified_replacements(
            trigger, body if body is not None else DEFAULT_TEMPLATES[trigger]["body"],
            call.kwargs["context"], "학원", "학생", "https://example.com",
        )
        return {v["key"]: v["value"] for v in values}

    def replay(self):
        self.link.refresh_from_db()
        send_clinic_resolution_notification(
            link_id=self.link.pk, enrollment_id=self.enrollment.pk,
            resolved_at=self.link.resolved_at, resolution_type=self.link.resolution_type,
        )

    def test_retake_and_homework_same_session_distinct_both_recipients(self):
        attempt = ExamAttempt.objects.create(
            enrollment=self.enrollment, exam=self.exam, attempt_index=2, is_retake=True,
        )
        hw = Homework.objects.create(tenant=self.tenant, session=self.session, title="연습 문제")
        self.make_clinic_link(self.enrollment, self.session, source_type="homework", source_id=hw.pk)
        args = dict(enrollment_id=self.enrollment.pk, session_id=self.session.pk)
        with self.captureOnCommitCallbacks(execute=True):
            Service.resolve_by_exam_pass(**args, exam_id=self.exam.pk, attempt_id=attempt.pk,
                                         score=100, max_score=100)
            Service.resolve_by_homework_pass(**args, homework_id=hw.pk, score=87.5, max_score=100)
        calls = self.send.call_args_list
        self.assertEqual([c.kwargs["send_to"] for c in calls], ["parent", "student"] * 2)
        key = calls[0].kwargs["context"]["_domain_object_id"]
        self.assertNotEqual(key, calls[2].kwargs["context"]["_domain_object_id"])
        card = self.card(calls[0])
        self.assertEqual(card["클리닉장소"], "방문 일정 안내 아님")
        self.assertIn("처리일", card["클리닉날짜"])
        self.assertIn("처리 시각", card["클리닉시간"])
        for value in (self.enrollment.lecture.title, self.session.title, "생명 시스템", "재시험 통과", "100/100점"):
            self.assertIn(value, card["선생님메모"])
        self.assertNotIn("문의", card["선생님메모"])
        memo = self.card(calls[2], "#{학생이름} 수고했습니다.")["선생님메모"]
        for value in ("연습 문제", "과제 통과", "87.5/100점", "학생 수고했습니다."):
            self.assertIn(value, memo)
        self.replay()
        self.assertEqual(key, self.send.call_args.kwargs["context"]["_domain_object_id"])

    def test_manual_waiver_and_undo(self):
        with self.captureOnCommitCallbacks(execute=True):
            Service.resolve_manually(clinic_link_id=self.link.pk, memo="내부 메모")
        memo = self.card(self.send.call_args)["선생님메모"]
        self.assertIn("선생님 확인으로 보충 완료", memo)
        for value in ("통과", "내부 메모", "점수"):
            self.assertNotIn(value, memo)
        self.link.refresh_from_db()
        Service.unresolve(clinic_link_id=self.link.pk, expected_resolved_at=self.link.resolved_at)
        with self.captureOnCommitCallbacks(execute=True):
            Service.waive(clinic_link_id=self.link.pk, memo="면제")
        self.assertIn("보충 면제", self.card(self.send.call_args)["선생님메모"])
        self.send.reset_mock()
        send_clinic_resolution_notification(
            link_id=self.link.pk, enrollment_id=self.enrollment.pk,
            resolved_at=self.link.resolved_at, resolution_type=self.link.resolution_type,
        )
        self.send.assert_not_called()

    def test_unrelated_exam_cannot_supply_title(self):
        other = self.setup_full_tenant("result_other", student_count=1)
        foreign = Exam.objects.create(tenant=other["tenant"], title="비공개", exam_type="regular")
        self.link.source_id = foreign.pk
        self.link.save(update_fields=["source_id"])
        with self.captureOnCommitCallbacks(execute=True):
            Service.resolve_manually(clinic_link_id=self.link.pk, memo="완료")
        self.send.assert_not_called()
