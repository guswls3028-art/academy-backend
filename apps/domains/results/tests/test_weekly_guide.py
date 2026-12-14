from datetime import date
from unittest.mock import patch

from django.apps import apps
from django.core.management import call_command
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Program, Tenant, TenantDomain, TenantMembership, User
from apps.domains.results.models import ParentAssessmentComment, Result
from apps.domains.results.services.weekly_guide import COMMON_FIELDS
from apps.domains.results.services.weekly_guide_access import weekly_guide_enabled
from apps.domains.results.views.weekly_guide import (
    ParentWeeklyGuideView,
    WeeklyGuideView,
    WeeklyGuidePreviewView,
    WeeklyGuideConfirmView,
    WeeklyGuideGrantsView,
)
from apps.support.messaging.weekly_guide_delivery import weekly_guide_delivery_is_current


@override_settings(
    SOLAPI_API_KEY="fixture", SOLAPI_API_SECRET="fixture", SOLAPI_SENDER="fixture", SOLAPI_KAKAO_PF_ID="fixture"
)
class WeeklyGuideTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="가상 학원", code="MovementHui", messaging_is_active=True)
        TenantDomain.objects.filter(tenant=self.tenant, is_primary=True).update(
            host="qa-weekly.example.test", is_active=True
        )
        self.admin = self.member("admin")
        self.staff = self.member("staff")
        self.factory = APIRequestFactory()
        self.lecture = apps.get_model("lectures", "Lecture").objects.create(
            tenant=self.tenant, title="과학", name="과학"
        )
        self.session = apps.get_model("lectures", "Session").objects.create(
            lecture=self.lecture, order=1, title="1주", date=date(2026, 10, 1)
        )
        self.exam = apps.get_model("exams", "Exam").objects.create(tenant=self.tenant, title="시험A")
        self.exam.sessions.add(self.session)
        self.roster = []
        for i, score in enumerate([80, 80, 50, 100]):
            student = apps.get_model("students", "Student").objects.create(
                tenant=self.tenant,
                name=f"가상{i}",
                user=User.objects.create(username=f"weekly-pupil-{i}", tenant=self.tenant),
                ps_number=f"week{i}",
                omr_code=f"0000000{i}",
                parent_phone=f"0101234000{i}",
            )
            enrollment = apps.get_model("enrollment", "Enrollment").objects.create(
                tenant=self.tenant, student=student, lecture=self.lecture
            )
            row = apps.get_model("enrollment", "SessionEnrollment").objects.create(
                tenant=self.tenant, enrollment=enrollment, session=self.session
            )
            self.roster.append(row)
            Result.objects.create(
                target_type="exam", target_id=self.exam.id, enrollment=enrollment, total_score=score, max_score=100
            )
        self.groups = [
            apps.get_model("lectures", "SessionSchedule").objects.create(
                session=self.session, label=f"반{i}", date=self.session.date
            )
            for i in (1, 2)
        ]
        for i, row in enumerate(self.roster):
            apps.get_model("lectures", "SessionScheduleMembership").objects.create(
                session_enrollment=row, schedule=self.groups[int(i == 3)]
            )
        self.eid = self.roster[0].enrollment_id
        ParentAssessmentComment.objects.create(
            tenant=self.tenant,
            session=self.session,
            assessment_kind="exam",
            assessment_id=self.exam.pk,
            enrollment_id=self.eid,
            text="학부모 전용 피드백",
        )
        self.save_data = {
            "version": 0,
            "common": dict.fromkeys(COMMON_FIELDS, "수업 내용"),
            "students": [
                {
                    "enrollment_id": self.eid,
                    "completion_percent": 0,
                    "dimensions": {"이해": 92},
                    "exam_feedback": "이번 주 시험",
                    "homework_feedback": "수행 노력",
                }
            ],
        }

    def member(self, role):
        user = User.objects.create(username=f"weekly-{role}", tenant=self.tenant)
        return TenantMembership.objects.create(user=user, tenant=self.tenant, role=role)

    def call(self, view, method="get", data=None, member=None, schedule=None, session=None):
        path = "/" if schedule is None else f"/?schedule={schedule}"
        request = getattr(self.factory, method)(path, data, format="json")
        request.tenant = self.tenant
        force_authenticate(request, user=(member or self.admin).user)
        return view.as_view()(request, session_id=(session or self.session).pk)

    def preview(self, ids=None, **kwargs):
        return self.call(WeeklyGuidePreviewView, "post", {"enrollment_ids": ids or [self.eid]}, **kwargs)

    def confirm(self, token, **kwargs):
        return self.call(WeeklyGuideConfirmView, "post", {"token": token}, **kwargs)

    def test_save_preview_replay_and_worker_revocation(self):
        saved = self.call(WeeklyGuideView, "put", self.save_data)
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(self.call(WeeklyGuideView).data, saved.data)
        self.assertEqual(self.call(WeeklyGuideView, "put", self.save_data).status_code, 409)
        preview = self.preview()
        self.assertEqual(preview.data["eligible_count"], 1, preview.data)
        body = preview.data["recipients"][0]["body"]
        for txt in (
            "시험A",
            "80점/100점",
            "반 평균 70점",
            "3명 중 1등 (상위 33.3%)",
            "과제 수행률 · 0%",
            "학부모 전용 피드백",
            "이번 주 시험",
            "수행 노력",
            "이해 92%",
            "9/28 80%",
            "9/28 시험A 33.3%",
        ):
            self.assertIn(txt, body)
        self.assertNotIn("가상1", body)
        self.assertNotIn("적용 미기록", body)
        with (
            patch("apps.domains.messaging.scheduled.process_due_notifications") as dispatch,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(self.confirm(preview.data["token"]).data, {"accepted_count": 1})
            self.assertEqual(self.confirm(preview.data["token"]).data, {"accepted_count": 1})
            dispatch.assert_not_called()
        row = apps.get_model("messaging", "ScheduledNotification").objects.get()
        dispatch.assert_called_once_with(batch_size=1, notification_ids=[row.pk])
        self.assertEqual(row.payload["text"], body)
        self.assertTrue(weekly_guide_delivery_is_current(row.payload, self.tenant.pk, row.business_idempotency_key))
        self.roster[0].enrollment.student.__class__.objects.filter(pk=self.roster[0].enrollment.student_id).update(
            parent_phone="01099990001"
        )
        self.assertFalse(weekly_guide_delivery_is_current(row.payload, self.tenant.pk, row.business_idempotency_key))

    def test_overlapping_previews_require_review_again_but_retries_and_fresh_resends_work(self):
        teacher = self.member("teacher")
        other = self.roster[1].enrollment_id
        first = self.preview().data["token"]
        overlap = self.preview(ids=[self.eid, other], member=teacher, schedule=self.groups[0].pk).data["token"]
        separate = self.preview(ids=[other]).data["token"]
        self.assertEqual(self.confirm(first).data, {"accepted_count": 1})
        conflict = self.confirm(overlap, member=teacher, schedule=self.groups[0].pk)
        self.assertEqual(conflict.status_code, 409, conflict.data)
        self.assertIn("이미 발송이 접수", str(conflict.data))
        self.assertEqual(self.confirm(first).data, {"accepted_count": 1})
        self.assertEqual(self.confirm(separate).data, {"accepted_count": 1})

        # Two new previews of the same previously published report still compete.
        resend = self.preview(member=teacher).data["token"]
        stale_resend = self.preview().data["token"]
        self.assertEqual(self.confirm(resend, member=teacher).data, {"accepted_count": 1})
        self.assertEqual(self.confirm(stale_resend).status_code, 409)
        self.assertEqual(self.confirm(first).data, {"accepted_count": 1})
        self.assertEqual(apps.get_model("results", "WeeklyGuideDispatch").objects.count(), 3)
        self.assertEqual(apps.get_model("results", "WeeklyGuidePublication").objects.count(), 3)
        self.assertEqual(apps.get_model("messaging", "ScheduledNotification").objects.count(), 3)

    def test_rolled_back_confirmation_never_dispatches(self):
        preview = self.preview().data
        with (
            patch("apps.domains.messaging.scheduled.process_due_notifications") as dispatch,
            self.captureOnCommitCallbacks(execute=True),
            transaction.atomic(),
        ):
            self.assertEqual(self.confirm(preview["token"]).data, {"accepted_count": 1})
            transaction.set_rollback(True)
        dispatch.assert_not_called()
        self.assertFalse(apps.get_model("messaging", "ScheduledNotification").objects.exists())
        self.assertFalse(apps.get_model("results", "WeeklyGuideDispatch").objects.exists())

    def test_two_reports_to_one_phone_retry_only_the_unqueued_child(self):
        ScheduledNotification = apps.get_model("messaging", "ScheduledNotification")
        first, second = (row.enrollment for row in self.roster[:2])
        second.student.parent_phone = first.student.parent_phone
        second.student.save(update_fields=["parent_phone"])
        preview = self.preview(ids=[first.pk, second.pk]).data
        self.assertEqual(preview["eligible_count"], 2)
        with (
            patch("apps.domains.messaging.services.enqueue_alimtalk", side_effect=[True, False]) as enqueue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(self.confirm(preview["token"]).data, {"accepted_count": 2})
            enqueue.assert_not_called()
        calls = [call.kwargs for call in enqueue.call_args_list]
        self.assertCountEqual([call["target_id"] for call in calls], [first.student_id, second.student_id])
        self.assertEqual({call["to"] for call in calls}, {first.student.parent_phone})
        pending = ScheduledNotification.objects.get(status="pending")
        self.assertIsNotNone(pending.next_attempt_at)
        self.assertEqual(ScheduledNotification.objects.filter(status="sent").count(), 1)
        with (
            patch("apps.domains.messaging.services.enqueue_alimtalk", return_value=True) as retry,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(self.confirm(preview["token"]).data, {"accepted_count": 2})
        retry.assert_not_called()
        ScheduledNotification.objects.filter(pk=pending.pk).update(next_attempt_at=timezone.now())
        with patch("apps.domains.messaging.services.enqueue_alimtalk", return_value=True) as retry:
            call_command("process_scheduled_notifications")
        retry.assert_called_once()
        self.assertEqual(retry.call_args.kwargs["occurrence_key"], calls[1]["occurrence_key"])
        self.assertEqual(ScheduledNotification.objects.filter(status="sent").count(), 2)

    def test_trend_uses_actual_teaching_date_and_saved_maximum(self):
        self.groups[0].date = date(2026, 10, 7)
        self.groups[0].save(update_fields=["date"])
        self.exam.max_score = 200
        self.exam.save(update_fields=["max_score"])
        body = self.preview().data["recipients"][0]["body"]
        self.assertIn("80점/100점", body)
        self.assertIn("10/5 80%", body)
        self.assertIn("10/5 시험A 33.3%", body)
        self.assertIn("9/28 미기록", body)

    def later_session(self):
        later = apps.get_model("lectures", "Session").objects.create(
            lecture=self.lecture, order=2, title="2주", date=date(2026, 10, 8)
        )
        apps.get_model("enrollment", "SessionEnrollment").objects.create(
            tenant=self.tenant, enrollment_id=self.eid, session=later
        )
        return later

    def test_shared_exam_counts_once_in_the_students_four_week_trend(self):
        later = self.later_session()
        self.exam.sessions.add(later)
        other = apps.get_model("exams", "Exam").objects.create(tenant=self.tenant, title=self.exam.title)
        other.sessions.add(later)
        Result.objects.create(
            target_type="exam", target_id=other.pk, enrollment_id=self.eid, total_score=20, max_score=100
        )
        preview = self.preview(session=later)
        self.assertEqual(preview.status_code, 200, preview.data)
        body = preview.data["recipients"][0]["body"]
        self.assertIn("9/28 80% / 10/5 20%", body)
        self.assertIn("시험A · 80점/100점", body)
        self.assertIn("시험A · 20점/100점", body)
        self.assertEqual(self.confirm(preview.data["token"], session=later).data, {"accepted_count": 1})
        self.assertEqual(apps.get_model("messaging", "ScheduledNotification").objects.get().payload["text"], body)

    def test_linking_a_historical_exam_after_confirmation_preserves_the_report(self):
        later = self.later_session()
        enrollment = self.roster[0].enrollment
        homework = apps.get_model("homework_results", "Homework").objects.create(
            tenant=self.tenant, session=later, title="현재 과제"
        )
        apps.get_model("homework", "HomeworkAssignment").objects.create(
            tenant=self.tenant, session=later, enrollment=enrollment, homework=homework
        )
        apps.get_model("homework_results", "HomeworkScore").objects.create(
            session=later, enrollment=enrollment, homework=homework, score=5, max_score=10
        )
        preview = self.preview(session=later).data
        self.assertEqual(self.confirm(preview["token"], session=later).data, {"accepted_count": 1})
        notice = apps.get_model("messaging", "ScheduledNotification").objects.get()
        self.exam.sessions.add(later)
        self.assertTrue(
            weekly_guide_delivery_is_current(notice.payload, self.tenant.pk, notice.business_idempotency_key)
        )
        self.exam.sessions.remove(self.session)
        self.assertFalse(
            weekly_guide_delivery_is_current(notice.payload, self.tenant.pk, notice.business_idempotency_key)
        )

    def test_shared_exam_development_preview_rolls_back_its_fixture(self):
        from apps.core.services.weekly_guide_development_scenario import check_shared_exam_preview

        later = self.later_session()
        later.date = date(2026, 10, 15)
        later.save(update_fields=["date"])
        result_count = Result.objects.count()
        check_shared_exam_preview(self.tenant, self.session, self.roster[0].enrollment, self.admin.user)
        later.refresh_from_db()
        self.assertEqual(later.date, date(2026, 10, 15))
        self.assertEqual(Result.objects.count(), result_count)
        self.assertFalse(apps.get_model("exams", "Exam").objects.filter(sessions=later).exists())

    def test_staff_entry_without_grant_and_membership_revocation(self):
        self.assertFalse(self.call(WeeklyGuideView).data["can_manage_grants"])
        self.assertEqual(self.call(WeeklyGuideGrantsView, member=self.staff).status_code, 403)
        self.assertEqual(self.call(WeeklyGuideGrantsView).status_code, 410)
        grant = {"membership_id": self.staff.pk, "granted": False}
        self.assertEqual(self.call(WeeklyGuideGrantsView, "put", grant).status_code, 410)
        saved = self.call(WeeklyGuideView, "put", self.save_data, member=self.staff)
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(self.call(WeeklyGuideView, member=self.staff).data, saved.data)
        self.assertEqual(self.call(WeeklyGuideView, member=self.member("teacher")).status_code, 200)
        self.assertEqual(self.call(WeeklyGuideView, member=self.member("student")).status_code, 403)
        self.assertEqual(self.call(WeeklyGuideView, member=self.member("parent")).status_code, 403)
        preview = self.preview(member=self.staff).data
        self.assertEqual(self.confirm(preview["token"]).status_code, 400)
        TenantMembership.objects.filter(pk=self.staff.pk).update(is_active=False)
        self.assertEqual(self.confirm(preview["token"], member=self.staff).status_code, 403)

    def test_schedule_isolation_and_confirmation_change(self):
        group = self.groups[0].pk
        self.assertEqual(len(self.call(WeeklyGuideView, schedule=group).data["students"]), 3)
        self.assertEqual(self.call(WeeklyGuideView, schedule=0).data["students"], [])
        self.assertEqual(self.call(WeeklyGuideView, schedule=group + 10000).status_code, 404)
        self.assertEqual(self.call(WeeklyGuideView, "put", self.save_data, schedule=self.groups[1].pk).status_code, 400)
        preview = self.preview(schedule=group).data
        self.assertEqual(self.confirm(preview["token"]).status_code, 400)
        self.call(WeeklyGuideView, "put", self.save_data, schedule=group)
        self.assertEqual(self.confirm(preview["token"], schedule=group).status_code, 409)
        self.assertFalse(apps.get_model("messaging", "ScheduledNotification").objects.exists())

    def test_compact_parent_snapshot_authorization_and_visibility_revocation(self):
        guardian = self.member("parent")
        child = self.roster[0].enrollment.student
        child.parent = apps.get_model("parents", "Parent").objects.create(
            tenant=self.tenant, user=guardian.user, name="가상 보호자", phone=child.parent_phone
        )
        child.save(update_fields=["parent"])

        def read(member, student_id):
            request = self.factory.get("/", HTTP_X_STUDENT_ID=str(student_id))
            request.tenant = self.tenant
            force_authenticate(request, user=member.user)
            return ParentWeeklyGuideView.as_view()(request, session_id=self.session.pk)

        self.assertEqual(read(guardian, child.pk).status_code, 404)
        self.save_data["common"] = dict.fromkeys(COMMON_FIELDS, "긴 본문 " * 66)
        self.call(WeeklyGuideView, "put", self.save_data)
        child.parent.phone = "01099990090"
        child.parent.save(update_fields=["phone"])
        self.assertEqual(self.preview().data["eligible_count"], 0)
        child.parent.phone = child.parent_phone
        child.parent.save(update_fields=["phone"])
        preview = self.preview().data
        self.assertEqual(preview["eligible_count"], 1)
        self.assertLessEqual(len(preview["recipients"][0]["body"]), 1000)
        self.assertIn(f"/student/weekly-reports/{self.session.pk}?student={child.pk}", preview["recipients"][0]["body"])
        self.assertEqual(self.confirm(preview["token"]).status_code, 200)
        box = apps.get_model("messaging", "ScheduledNotification").objects.get()
        self.assertTrue(weekly_guide_delivery_is_current(box.payload, self.tenant.pk, box.business_idempotency_key))
        guardian.is_active = False
        guardian.save(update_fields=["is_active"])
        self.assertFalse(weekly_guide_delivery_is_current(box.payload, self.tenant.pk, box.business_idempotency_key))
        guardian.is_active = True
        guardian.save(update_fields=["is_active"])
        initial = read(guardian, child.pk).data
        self.assertIn("주간 학습 안내", initial["body"])
        self.assertGreater(len(initial["body"]), 1000)
        self.save_data.update(version=1, common=dict.fromkeys(COMMON_FIELDS, "새 초안"))
        self.call(WeeklyGuideView, "put", self.save_data)
        self.assertEqual(read(guardian, child.pk).data, initial)
        self.assertEqual(read(guardian, self.roster[1].enrollment.student_id).status_code, 403)
        self.assertEqual(read(self.admin, child.pk).status_code, 403)
        self.exam.student_rank_published = False
        self.exam.save(update_fields=["student_rank_published"])
        self.assertEqual(read(guardian, child.pk).status_code, 404)
        self.assertFalse(weekly_guide_delivery_is_current(box.payload, self.tenant.pk, box.business_idempotency_key))
        public = self.preview().data["recipients"][0]["body"]
        self.assertNotIn("반 평균", public)
        self.assertNotIn("33.3%", public)
        self.assertIn("3명 응시", public)
        self.exam.student_results_published = False
        self.exam.save(update_fields=["student_results_published"])
        self.assertNotIn("시험A", self.preview().data["recipients"][0]["body"])

    def test_empty_preview_and_sparse_report_keep_real_zeroes(self):
        ParentAssessmentComment.objects.filter(tenant=self.tenant, session=self.session).delete()
        Result.objects.filter(target_type="exam", target_id=self.exam.pk).delete()
        blank = self.preview().data
        self.assertEqual(blank["eligible_count"], 0)
        self.assertIsNone(blank["token"])
        self.assertEqual(blank["recipients"][0]["body"], "")
        self.assertIn("보낼 학습 기록이 없습니다", blank["recipients"][0]["reason"])
        self.save_data["common"] = dict.fromkeys(COMMON_FIELDS, "")
        self.save_data["common"]["next_exam"] = "함수 시험"
        self.save_data["students"] = [{"enrollment_id": self.eid, "completion_percent": 0, "dimensions": {"이해": 0}}]
        self.assertEqual(self.call(WeeklyGuideView, "put", self.save_data).status_code, 200)
        preview = self.preview().data
        self.assertEqual(preview["eligible_count"], 1)
        text = preview["recipients"][0]["body"]
        for absent in ("미기록", "[이번 주]", "최근 4주", "시험A", "적용", "수업 ·", "과제 ·"):
            self.assertNotIn(absent, text)
        for present in ("과제 수행률 · 0%", "영역별 성취도 · 이해 0%", "[다음 주]\n시험 · 함수 시험"):
            self.assertIn(present, text)

    def test_homework_zero_score_and_unsubmitted_are_distinct(self):
        homework = apps.get_model("homework_results", "Homework").objects.create(
            tenant=self.tenant,
            session=self.session,
            title="함수 연습",
            grading_mode="SCORE",
        )
        apps.get_model("homework", "HomeworkAssignment").objects.create(
            tenant=self.tenant,
            session=self.session,
            homework=homework,
            enrollment_id=self.eid,
        )
        score = apps.get_model("homework_results", "HomeworkScore").objects.create(
            session=self.session,
            homework=homework,
            enrollment_id=self.eid,
            score=0,
            max_score=20,
        )
        self.assertIn("과제 함수 연습 · 채점 완료 · 0점/20점", self.preview().data["recipients"][0]["body"])
        score.score = None
        score.meta = {"status": "NOT_SUBMITTED"}
        score.save(update_fields=["score", "meta"])
        text = self.preview().data["recipients"][0]["body"]
        self.assertIn("과제 함수 연습 · 미제출", text)
        self.assertNotIn("미제출 · 0점", text)

    def test_synthetic_tenant_requires_explicit_isolated_opt_in(self):
        tenant = Tenant.objects.create(code="qa-new", name="QA")
        self.assertFalse(weekly_guide_enabled(tenant))
        Program.objects.update_or_create(tenant=tenant, defaults={"feature_flags": {"weekly_class_guide": True}})
        with patch.dict("os.environ", ACADEMY_RUNTIME_ENV="production"):
            self.assertFalse(weekly_guide_enabled(tenant))
        with patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development"):
            self.assertTrue(weekly_guide_enabled(tenant))
