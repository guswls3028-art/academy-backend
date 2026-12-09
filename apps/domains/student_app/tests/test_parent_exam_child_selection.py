from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db.models.query import QuerySet
from django.test import TestCase
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import OpsAuditLog, Tenant, TenantMembership
from apps.domains.enrollment.models import Enrollment
from apps.domains.exams.models import AnswerKey, Exam, ExamEnrollment, ExamQuestion, Sheet
from apps.domains.lectures.models import Lecture, Session
from apps.domains.parents.models import Parent
from apps.domains.results.models import ExamAttempt, Result, ResultItem
from apps.domains.student_app.exams.views import (
    StudentExamDetailView,
    StudentExamListView,
    StudentExamQuestionsView,
    StudentExamSubmitView,
)
from apps.domains.student_app.results.views import MyExamResultView
from apps.domains.students.models import Student
from apps.domains.submissions.models import Submission


User = get_user_model()


class ParentExamChildSelectionTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.tenant = Tenant.objects.create(code="parent-exams", name="Parent Exams", is_active=True)
        self.parent_user = User.objects.create_user(
            username="parent-exams-parent",
            password="pw1234",
            tenant=self.tenant,
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=self.parent_user, role="parent")
        self.parent = Parent.objects.create(
            tenant=self.tenant,
            user=self.parent_user,
            name="Parent",
            phone="01011112222",
        )
        self.student_a = self._student("a", "A")
        self.student_b = self._student("b", "B")
        self.exam_a, self.enrollment_a, self.question_a = self._exam_for_student(self.student_a, "A Exam")
        self.exam_b, self.enrollment_b, self.question_b = self._exam_for_student(self.student_b, "B Exam")
        self.result_a = Result.objects.create(
            target_type="exam",
            target_id=self.exam_a.id,
            enrollment=self.enrollment_a,
            total_score=10,
            max_score=10,
            objective_score=10,
            submitted_at=timezone.now(),
        )
        ResultItem.objects.create(
            result=self.result_a,
            question=self.question_a,
            answer="1",
            is_correct=True,
            score=10,
            max_score=10,
            source="online",
        )

    def _student(self, suffix: str, name: str) -> Student:
        user = User.objects.create_user(
            username=f"parent-exams-student-{suffix}",
            password="pw1234",
            tenant=self.tenant,
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=user, role="student")
        return Student.objects.create(
            tenant=self.tenant,
            user=user,
            parent=self.parent,
            ps_number=f"PE-{suffix}",
            omr_code=f"PE{suffix.upper()}0000"[:8],
            name=name,
        )

    def _exam_for_student(self, student: Student, title: str):
        lecture = Lecture.objects.create(
            tenant=self.tenant,
            title=f"{title} Lecture",
            name=f"{title} Lecture",
            subject="MATH",
        )
        session = Session.objects.create(lecture=lecture, order=1, title="1회")
        enrollment = Enrollment.objects.create(
            tenant=self.tenant,
            student=student,
            lecture=lecture,
            status="ACTIVE",
        )
        exam = Exam.objects.create(
            tenant=self.tenant,
            title=title,
            exam_type=Exam.ExamType.REGULAR,
            is_active=True,
            pass_score=0,
            max_score=10,
            answer_visibility=Exam.AnswerVisibility.HIDDEN,
        )
        exam.sessions.add(session)
        ExamEnrollment.objects.create(exam=exam, enrollment=enrollment)
        sheet = Sheet.objects.create(exam=exam, name="MAIN", total_questions=1)
        question = ExamQuestion.objects.create(sheet=sheet, number=1, score=10)
        AnswerKey.objects.create(exam=exam, answers={str(question.id): "1"})
        return exam, enrollment, question

    def _request(self, path: str, *, student: Student):
        request = self.factory.get(path, HTTP_X_STUDENT_ID=str(student.id))
        force_authenticate(request, user=self.parent_user)
        request.tenant = self.tenant
        return request

    def _post_request(self, path: str, *, student: Student, data: dict):
        request = self.factory.post(
            path,
            data,
            format="json",
            HTTP_X_STUDENT_ID=str(student.id),
        )
        force_authenticate(request, user=self.parent_user)
        request.tenant = self.tenant
        return request

    def _student_post_request(self, path: str, *, student: Student, data: dict):
        request = self.factory.post(path, data, format="json")
        force_authenticate(request, user=student.user)
        request.tenant = self.tenant
        return request

    def test_parent_exam_list_uses_selected_child(self):
        view = StudentExamListView.as_view()

        response_a = view(self._request("/student/exams/", student=self.student_a))
        response_b = view(self._request("/student/exams/", student=self.student_b))

        self.assertEqual(response_a.status_code, 200)
        self.assertEqual([row["id"] for row in response_a.data["items"]], [self.exam_a.id])
        self.assertEqual(response_b.status_code, 200)
        self.assertEqual([row["id"] for row in response_b.data["items"]], [self.exam_b.id])

    def test_staff_answer_key_permissions_exclude_student_and_parent_members(self):
        for path in ("/api/v1/exams/answer-keys/", "/api/v1/exams/answer-keys/1/"):
            handler = resolve(path).func
            view = handler.cls(action=handler.actions["get"])
            for user in (self.student_a.user, self.parent_user):
                with self.subTest(user=user.pk, action=view.action):
                    request = SimpleNamespace(user=user, tenant=self.tenant)
                    self.assertFalse(all(p.has_permission(request, view) for p in view.get_permissions()))

    def test_exam_list_and_detail_preserve_fractional_pass_score(self):
        self.exam_b.pass_score = 7.5
        self.exam_b.save(update_fields=["pass_score"])
        listing = StudentExamListView.as_view()(
            self._request("/student/exams/", student=self.student_b)
        )
        detail = StudentExamDetailView.as_view()(
            self._request(f"/student/exams/{self.exam_b.pk}/", student=self.student_b),
            pk=self.exam_b.pk,
        )
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(listing.data["items"][0]["pass_score"], 7.5)
        self.assertEqual(detail.data["pass_score"], 7.5)

    def test_exam_summary_reads_one_submission_status_row_per_exam(self):
        # Legacy completions without canonical attempts count once. Failed retries
        # and superseded records must not change the receipt shown to the parent.
        def submission(status):
            return Submission(
                tenant=self.tenant, user=self.student_b.user, enrollment=self.enrollment_b,
                target_type=Submission.TargetType.EXAM, target_id=self.exam_b.id,
                source=Submission.Source.ONLINE, status=status,
            )

        Submission.objects.bulk_create([
            *(submission(Submission.Status.DONE) for _ in range(60)),
            *(submission(Submission.Status.FAILED) for _ in range(60)),
            *(submission(Submission.Status.SUPERSEDED) for _ in range(60)),
            submission(Submission.Status.GRADING),
        ])
        materialized = []
        fetch = QuerySet._fetch_all

        def record_rows(qs):
            fresh = qs._result_cache is None
            fetch(qs)
            if fresh and qs.model is Submission:
                materialized.append(len(qs._result_cache))

        with patch.object(QuerySet, "_fetch_all", record_rows):
            response = StudentExamListView.as_view()(self._request("/student/exams/", student=self.student_b))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["items"]), 1)
        row = response.data["items"][0]
        self.assertEqual(row["id"], self.exam_b.id)
        self.assertTrue(row["submission_pending"])
        self.assertTrue(row["has_result"])
        self.assertEqual(row["attempt_count"], 1)
        self.assertEqual(materialized, [1])

    def test_parent_request_without_selected_child_fails_closed(self):
        request = self.factory.get("/student/exams/")
        force_authenticate(request, user=self.parent_user)
        request.tenant = self.tenant

        response = StudentExamListView.as_view()(request)

        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(response.data["detail"], "자녀를 선택한 뒤 다시 시도해 주세요.")

    @patch("apps.support.student_app.exam_dependencies.dispatch_student_exam_submission")
    def test_parent_stale_deleted_child_selection_cannot_submit(self, mock_dispatch):
        self.student_b.deleted_at = timezone.now()
        self.student_b.save(update_fields=["deleted_at", "updated_at"])

        response = StudentExamSubmitView.as_view()(
            self._post_request(
                f"/student/exams/{self.exam_b.id}/submit/",
                student=self.student_b,
                data={
                    "answers": [
                        {"exam_question_id": self.question_b.id, "answer": "1"}
                    ]
                },
            ),
            pk=self.exam_b.id,
        )

        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(
            Submission.objects.filter(
                enrollment=self.enrollment_b,
                target_type=Submission.TargetType.EXAM,
                target_id=self.exam_b.id,
            ).exists()
        )
        mock_dispatch.assert_not_called()

    @patch("apps.support.student_app.exam_dependencies.dispatch_student_exam_submission")
    def test_submit_rejects_max_attempts_before_superseding_current_done(self, mock_dispatch):
        self.exam_b.allow_retake = True
        self.exam_b.max_attempts = 2
        self.exam_b.save(update_fields=["allow_retake", "max_attempts", "updated_at"])
        first = Submission.objects.create(
            tenant=self.tenant,
            user=self.student_b.user,
            enrollment=self.enrollment_b,
            target_type=Submission.TargetType.EXAM,
            target_id=self.exam_b.id,
            source=Submission.Source.ONLINE,
            status=Submission.Status.SUPERSEDED,
        )
        second = Submission.objects.create(
            tenant=self.tenant,
            user=self.student_b.user,
            enrollment=self.enrollment_b,
            target_type=Submission.TargetType.EXAM,
            target_id=self.exam_b.id,
            source=Submission.Source.ONLINE,
            status=Submission.Status.DONE,
        )
        ExamAttempt.objects.create(
            exam=self.exam_b,
            enrollment=self.enrollment_b,
            submission_id=first.id,
            attempt_index=1,
            status="done",
            is_representative=False,
        )
        ExamAttempt.objects.create(
            exam=self.exam_b,
            enrollment=self.enrollment_b,
            submission_id=second.id,
            attempt_index=2,
            status="done",
            is_representative=True,
            is_retake=True,
        )

        detail = StudentExamDetailView.as_view()(
            self._request(f"/student/exams/{self.exam_b.id}/", student=self.student_b),
            pk=self.exam_b.id,
        )
        self.assertTrue(detail.data["has_result"])
        self.assertEqual(detail.data["attempt_count"], 2)

        response = StudentExamSubmitView.as_view()(
            self._student_post_request(
                f"/student/exams/{self.exam_b.id}/submit/",
                student=self.student_b,
                data={"answers": [{"exam_question_id": self.question_b.id, "answer": "1"}]},
            ),
            pk=self.exam_b.id,
        )

        self.assertEqual(response.status_code, 409, response.data)
        second.refresh_from_db()
        self.assertEqual(second.status, Submission.Status.DONE)
        self.assertEqual(
            Submission.objects.filter(
                enrollment=self.enrollment_b,
                target_type=Submission.TargetType.EXAM,
                target_id=self.exam_b.id,
            ).count(),
            2,
        )
        mock_dispatch.assert_not_called()

    @patch("apps.support.student_app.exam_dependencies.dispatch_student_exam_submission")
    def test_unlinked_lecture_blocks_student_exam_endpoints(self, mock_dispatch):
        own_session = self.exam_a.sessions.get(lecture=self.enrollment_a.lecture)
        self.exam_a.sessions.add(self.exam_b.sessions.get())
        self.exam_a.sessions.remove(own_session)

        list_response = StudentExamListView.as_view()(
            self._request("/student/exams/", student=self.student_a)
        )
        questions_response = StudentExamQuestionsView.as_view()(
            self._request(
                f"/student/exams/{self.exam_a.id}/questions/",
                student=self.student_a,
            ),
            pk=self.exam_a.id,
        )
        Submission.objects.create(
            tenant=self.tenant,
            user=self.student_a.user,
            enrollment=self.enrollment_a,
            target_type=Submission.TargetType.EXAM,
            target_id=self.exam_a.id,
            source=Submission.Source.ONLINE,
            status=Submission.Status.SUBMITTED,
        )
        submit_response = StudentExamSubmitView.as_view()(
            self._student_post_request(
                f"/student/exams/{self.exam_a.id}/submit/",
                student=self.student_a,
                data={"answers": [{"exam_question_id": self.question_a.id, "answer": "1"}]},
            ),
            pk=self.exam_a.id,
        )

        self.assertNotIn(self.exam_a.id, [row["id"] for row in list_response.data["items"]])
        self.assertEqual(questions_response.status_code, 404)
        self.assertEqual(submit_response.status_code, 404)
        mock_dispatch.assert_not_called()

    def test_ended_lecture_hides_active_exam_but_preserves_published_result(self):
        self.exam_a.essay_numbering = Exam.EssayNumbering.SEPARATE
        self.exam_a.save(update_fields=["essay_numbering"])
        sheet = self.question_a.sheet
        sheet.total_questions = 3
        sheet.choice_count = 1
        sheet.essay_count = 2
        sheet.save(update_fields=["total_questions", "choice_count", "essay_count"])
        self.question_a.question_kind = ExamQuestion.QuestionKind.CHOICE
        self.question_a.save(update_fields=["question_kind"])
        ExamQuestion.objects.create(
            sheet=sheet, number=2, question_kind=ExamQuestion.QuestionKind.ESSAY,
        )
        last_essay = ExamQuestion.objects.create(
            sheet=sheet, number=3, question_kind=ExamQuestion.QuestionKind.ESSAY,
        )
        ResultItem.objects.create(
            result=self.result_a, question=last_essay, answer="essay",
            is_correct=True, score=0, max_score=0, source="online",
        )
        lecture = self.enrollment_a.lecture
        lecture.is_active = False
        lecture.save(update_fields=["is_active", "updated_at"])

        exam_response = StudentExamListView.as_view()(
            self._request("/student/exams/", student=self.student_a)
        )
        result_response = MyExamResultView.as_view()(
            self._request(
                f"/student/results/me/exams/{self.exam_a.id}/",
                student=self.student_a,
            ),
            exam_id=self.exam_a.id,
        )

        self.assertEqual(exam_response.status_code, 200)
        self.assertNotIn(
            self.exam_a.id,
            [row["id"] for row in exam_response.data["items"]],
        )
        self.assertEqual(result_response.status_code, 200, result_response.data)
        self.assertEqual(result_response.data["total_score"], 10)
        self.assertEqual(result_response.data["essay_numbering"], "separate")
        self.assertEqual(
            next(item for item in result_response.data["items"] if item["question_number"] == 3)["essay_index"],
            2,
        )

    def test_exam_list_can_include_upcoming_dashboard_window(self):
        view = StudentExamListView.as_view()
        future_exam, _, _ = self._exam_for_student(self.student_a, "Upcoming Exam")
        future_exam.essay_numbering = future_exam.EssayNumbering.SEPARATE
        future_exam.open_at = timezone.now() + timedelta(days=3)
        future_exam.save(update_fields=["open_at", "essay_numbering"])

        default_response = view(self._request("/student/exams/", student=self.student_a))
        upcoming_response = view(
            self._request("/student/exams/?include_upcoming=true", student=self.student_a)
        )

        self.assertEqual(default_response.status_code, 200)
        self.assertNotIn(future_exam.id, [row["id"] for row in default_response.data["items"]])
        self.assertEqual(upcoming_response.status_code, 200)
        self.assertIn(future_exam.id, [row["id"] for row in upcoming_response.data["items"]])
        upcoming_row = next(row for row in upcoming_response.data["items"] if row["id"] == future_exam.id)
        self.assertEqual(upcoming_row["essay_numbering"], "separate")

    def test_exam_list_excludes_ended_lecture_from_ongoing_count(self):
        self.enrollment_a.lecture.is_active = False
        self.enrollment_a.lecture.save(update_fields=["is_active", "updated_at"])

        response = StudentExamListView.as_view()(
            self._request("/student/exams/?include_upcoming=true", student=self.student_a)
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn(self.exam_a.id, [row["id"] for row in response.data["items"]])

    def test_upcoming_list_uses_inclusive_course_end_without_revoking_history(self):
        lecture = self.enrollment_a.lecture
        view = StudentExamListView.as_view()
        for offset, visible in ((-1, False), (0, True), (1, True)):
            with self.subTest(offset=offset):
                lecture.end_date = timezone.localdate() + timedelta(days=offset)
                lecture.save(update_fields=["end_date", "updated_at"])
                response = view(self._request("/student/exams/?include_upcoming=true", student=self.student_a))
                self.assertEqual(self.exam_a.id in [row["id"] for row in response.data["items"]], visible)
                historical = MyExamResultView.as_view()(
                    self._request(f"/student/results/me/exams/{self.exam_a.id}/", student=self.student_a),
                    exam_id=self.exam_a.id,
                )
                self.assertEqual(historical.status_code, 200, historical.data)
                self.assertEqual(historical.data["total_score"], 10)

    def test_shared_exam_returns_only_selected_child_target_session(self):
        # The earlier session belongs to a sibling, then to an enrolled but untargeted course.
        shared_session = self.exam_a.sessions.get()
        own_session = self.exam_b.sessions.get()
        self.exam_b.sessions.add(shared_session)
        for enroll_in_other_lecture in (False, True):
            with self.subTest(enrolled= enroll_in_other_lecture):
                if enroll_in_other_lecture:
                    Enrollment.objects.create(
                        tenant=self.tenant, student=self.student_b,
                        lecture=shared_session.lecture, status="ACTIVE",
                    )
                response = StudentExamListView.as_view()(
                    self._request("/student/exams/?include_upcoming=true", student=self.student_b)
                )
                row = next(row for row in response.data["items"] if row["id"] == self.exam_b.id)
                self.assertEqual(row["session_id"], own_session.id)

    def test_multiple_sessions_in_the_same_course_list_the_exam_once(self):
        first = self.exam_b.sessions.get()
        second = Session.objects.create(lecture=first.lecture, order=2, date=first.date, title="2회")
        self.exam_b.sessions.add(second)

        response = StudentExamListView.as_view()(
            self._request("/student/exams/", student=self.student_b)
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([(row["id"], row["session_id"]) for row in response.data["items"]],
                         [(self.exam_b.pk, first.pk)])

    def test_planned_exam_does_not_expose_questions_before_opening(self):
        self.exam_b.open_at = timezone.now() + timedelta(days=1)
        self.exam_b.save(update_fields=["open_at", "updated_at"])
        listed = StudentExamListView.as_view()(
            self._request("/student/exams/?include_upcoming=true", student=self.student_b)
        )
        self.assertEqual([row["id"] for row in listed.data["items"]], [self.exam_b.id])
        self.assertTrue(listed.data["items"][0]["learning_todo_eligible"])
        for view in (StudentExamDetailView, StudentExamQuestionsView):
            response = view.as_view()(
                self._request(f"/student/exams/{self.exam_b.id}/", student=self.student_b), pk=self.exam_b.id,
            )
            self.assertEqual(response.status_code, 404)

    def test_manually_recorded_result_is_not_presented_as_unattempted(self):
        self.assertFalse(Submission.objects.filter(target_id=self.exam_a.id).exists())
        response = StudentExamListView.as_view()(
            self._request("/student/exams/?include_upcoming=true", student=self.student_a)
        )
        self.assertTrue(response.data["items"][0]["has_result"])
        self.assertEqual(response.data["items"][0]["attempt_count"], 1)
        attempt = ExamAttempt.objects.create(
            exam=self.exam_a, enrollment=self.enrollment_a, attempt_index=1,
            status="done", meta={"status": "NOT_SUBMITTED"},
        )
        self.result_a.attempt = attempt
        self.result_a.save(update_fields=["attempt", "updated_at"])
        unsubmitted = StudentExamListView.as_view()(
            self._request("/student/exams/?include_upcoming=true", student=self.student_a)
        )
        self.assertFalse(unsubmitted.data["items"][0]["has_result"])
        self.assertEqual(unsubmitted.data["items"][0]["attempt_count"], 0)
        attempt.meta = {"total_score": 0, "max_score": 10}
        attempt.save(update_fields=["meta", "updated_at"])
        self.result_a.total_score = 0
        self.result_a.save(update_fields=["total_score", "updated_at"])
        graded_zero = StudentExamListView.as_view()(
            self._request("/student/exams/?include_upcoming=true", student=self.student_a)
        )
        self.assertTrue(graded_zero.data["items"][0]["has_result"])

    def test_ended_course_submission_does_not_complete_shared_exam_in_new_course(self):
        self.enrollment_a.lecture.end_date = timezone.localdate() - timedelta(days=1)
        self.enrollment_a.lecture.save(update_fields=["end_date", "updated_at"])
        Submission.objects.create(
            tenant=self.tenant, user=self.student_a.user, enrollment=self.enrollment_a,
            target_type="exam", target_id=self.exam_a.id, source="online", status="DONE", payload={},
        )
        lecture = Lecture.objects.create(tenant=self.tenant, title="New course", name="New course", subject="MATH")
        session = Session.objects.create(lecture=lecture, order=1, title="New session")
        enrollment = Enrollment.objects.create(tenant=self.tenant, student=self.student_a, lecture=lecture, status="ACTIVE")
        self.exam_a.sessions.add(session)
        ExamEnrollment.objects.create(exam=self.exam_a, enrollment=enrollment)
        response = StudentExamListView.as_view()(
            self._request("/student/exams/?include_upcoming=true", student=self.student_a)
        )
        row = next(row for row in response.data["items"] if row["id"] == self.exam_a.id)
        self.assertFalse(row["has_result"])
        self.assertEqual(row["attempt_count"], 0)
        self.assertEqual(row["session_id"], session.id)

    def test_parent_exam_result_uses_selected_child(self):
        view = MyExamResultView.as_view()

        response_a = view(
            self._request(f"/student/results/me/exams/{self.exam_a.id}/", student=self.student_a),
            exam_id=self.exam_a.id,
        )
        response_b = view(
            self._request(f"/student/results/me/exams/{self.exam_a.id}/", student=self.student_b),
            exam_id=self.exam_a.id,
        )

        self.assertEqual(response_a.status_code, 200, response_a.data)
        self.assertEqual(response_a.data["total_score"], 10)
        self.assertEqual(response_b.status_code, 404)

    def test_exam_result_get_is_read_only_and_explicit_activity_post_is_scoped(self):
        result_response = MyExamResultView.as_view()(
            self._request(
                f"/student/results/me/exams/{self.exam_a.id}/",
                student=self.student_a,
            ),
            exam_id=self.exam_a.id,
        )

        self.assertEqual(result_response.status_code, 200, result_response.data)
        self.assertFalse(
            OpsAuditLog.objects.filter(action="student_activity.target_open").exists()
        )

        activity_view = resolve(
            "/api/v1/students/me/activity/exam-result-open/"
        ).func
        parent_activity_response = activity_view(
            self._post_request(
                "/students/me/activity/exam-result-open/",
                student=self.student_a,
                data={"exam_id": self.exam_a.id},
            )
        )

        self.assertEqual(parent_activity_response.status_code, 202, parent_activity_response.data)
        self.assertFalse(parent_activity_response.data["accepted"])
        self.assertFalse(
            OpsAuditLog.objects.filter(action="student_activity.target_open").exists()
        )

        activity_response = activity_view(
            self._student_post_request(
                "/students/me/activity/exam-result-open/",
                student=self.student_a,
                data={"exam_id": self.exam_a.id},
            )
        )

        self.assertEqual(activity_response.status_code, 202, activity_response.data)
        self.assertTrue(activity_response.data["accepted"])
        activity = OpsAuditLog.objects.get(action="student_activity.target_open")
        self.assertEqual(activity.target_user_id, self.student_a.user_id)
        self.assertEqual(activity.payload["target_id"], str(self.exam_a.id))

    def test_exam_result_activity_rejects_other_selected_child(self):
        response = resolve(
            "/api/v1/students/me/activity/exam-result-open/"
        ).func(
            self._post_request(
                "/students/me/activity/exam-result-open/",
                student=self.student_b,
                data={"exam_id": self.exam_a.id},
            )
        )

        self.assertEqual(response.status_code, 404, response.data)
        self.assertFalse(
            OpsAuditLog.objects.filter(action="student_activity.target_open").exists()
        )

    def test_unpublished_result_keeps_retake_policy_without_exposing_score(self):
        self.exam_a.student_results_published = False
        self.exam_a.save(update_fields=["student_results_published", "updated_at"])

        response = MyExamResultView.as_view()(
            self._request(
                f"/student/results/me/exams/{self.exam_a.id}/",
                student=self.student_a,
            ),
            exam_id=self.exam_a.id,
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["exam_id"], self.exam_a.id)
        self.assertFalse(response.data["student_results_published"])
        self.assertFalse(response.data["can_retake"])
        self.assertNotIn("total_score", response.data)
        self.assertNotIn("items", response.data)
        self.assertNotIn("rank", response.data)

    @patch("apps.domains.submissions.services.dispatcher.dispatch_submission")
    def test_numeric_short_answer_contract_rejects_invalid_and_normalizes_leading_zeroes(
        self,
        mock_dispatch,
    ):
        # This flow starts before the first graded result exists.
        self.result_a.delete()
        sheet = self.question_a.sheet
        sheet.choice_count = 0
        sheet.essay_count = 1
        sheet.save(update_fields=["choice_count", "essay_count", "updated_at"])
        AnswerKey.objects.update_or_create(
            exam=self.exam_a,
            defaults={"answers": {str(self.question_a.id): "7"}},
        )

        questions_response = StudentExamQuestionsView.as_view()(
            self._request(
                f"/student/exams/{self.exam_a.id}/questions/",
                student=self.student_a,
            ),
            pk=self.exam_a.id,
        )
        self.assertEqual(questions_response.data[0]["question_kind"], "essay")
        invalid_response = StudentExamSubmitView.as_view()(
            self._post_request(
                f"/student/exams/{self.exam_a.id}/submit/",
                student=self.student_a,
                data={
                    "answers": [
                        {"exam_question_id": self.question_a.id, "answer": "1000"}
                    ]
                },
            ),
            pk=self.exam_a.id,
        )
        valid_response = StudentExamSubmitView.as_view()(
            self._post_request(
                f"/student/exams/{self.exam_a.id}/submit/",
                student=self.student_a,
                data={
                    "answers": [
                        {"exam_question_id": self.question_a.id, "answer": "007"}
                    ]
                },
            ),
            pk=self.exam_a.id,
        )

        self.assertEqual(questions_response.status_code, 200, questions_response.data)
        self.assertEqual(questions_response.data[0]["answer_format"], "integer_0_999")
        self.assertEqual(invalid_response.status_code, 400, invalid_response.data)
        self.assertIn("0~999", invalid_response.data["detail"])
        self.assertEqual(valid_response.status_code, 201, valid_response.data)
        submission = Submission.objects.get(id=valid_response.data["submission_id"])
        self.assertEqual(submission.payload["answers"][0]["answer"], "7")
        mock_dispatch.assert_called_once()

        # Pending work hides the submission CTA without consuming a graded attempt.
        student_request = self.factory.get("/student/exams/")
        force_authenticate(student_request, user=self.student_a.user)
        student_request.tenant = self.tenant
        for request in (
            student_request,
            self._request("/student/exams/", student=self.student_a),
        ):
            refreshed = StudentExamListView.as_view()(request)
            self.assertEqual(refreshed.status_code, 200, refreshed.data)
            row = next(item for item in refreshed.data["items"] if item["id"] == self.exam_a.id)
            self.assertEqual(row["attempt_count"], 0)
            self.assertFalse(row["has_result"])
            self.assertTrue(row["submission_pending"])
        other_child = StudentExamListView.as_view()(
            self._request("/student/exams/", student=self.student_b)
        )
        self.assertEqual(other_child.data["items"][0]["attempt_count"], 0)
        self.assertFalse(other_child.data["items"][0]["submission_pending"])

        for status in (Submission.Status.DISPATCHED, Submission.Status.EXTRACTING,
                       Submission.Status.ANSWERS_READY, Submission.Status.GRADING,
                       Submission.Status.FAILED, Submission.Status.SUPERSEDED,
                       Submission.Status.NEEDS_IDENTIFICATION, Submission.Status.DONE):
            with self.subTest(status=status):
                # Fixture transition only: production writers use the submission lifecycle.
                Submission.objects.filter(pk=submission.pk).update(status=status)
                detail = StudentExamDetailView.as_view()(
                    self._request(f"/student/exams/{self.exam_a.id}/", student=self.student_a),
                    pk=self.exam_a.id,
                )
                self.assertEqual(detail.data["submission_pending"], status in {
                    Submission.Status.DISPATCHED, Submission.Status.EXTRACTING,
                    Submission.Status.ANSWERS_READY, Submission.Status.GRADING,
                })
                self.assertEqual(detail.data["has_result"], status == Submission.Status.DONE)

    @patch("apps.domains.submissions.services.dispatcher.dispatch_submission")
    def test_parent_can_submit_same_exam_for_each_selected_child(self, mock_dispatch):
        lecture = Lecture.objects.create(
            tenant=self.tenant,
            title="Shared Lecture",
            name="Shared Lecture",
            subject="MATH",
        )
        session = Session.objects.create(lecture=lecture, order=1, title="1회")
        enrollment_a = Enrollment.objects.create(
            tenant=self.tenant,
            student=self.student_a,
            lecture=lecture,
            status="ACTIVE",
        )
        enrollment_b = Enrollment.objects.create(
            tenant=self.tenant,
            student=self.student_b,
            lecture=lecture,
            status="ACTIVE",
        )
        exam = Exam.objects.create(
            tenant=self.tenant,
            title="Shared Exam",
            exam_type=Exam.ExamType.REGULAR,
            is_active=True,
            pass_score=0,
            max_score=10,
        )
        exam.sessions.add(session)
        ExamEnrollment.objects.create(exam=exam, enrollment=enrollment_a)
        ExamEnrollment.objects.create(exam=exam, enrollment=enrollment_b)
        sheet = Sheet.objects.create(exam=exam, name="MAIN", total_questions=1)
        question = ExamQuestion.objects.create(sheet=sheet, number=1, score=10)
        view = StudentExamSubmitView.as_view()
        AnswerKey.objects.create(exam=exam, answers={str(question.id): "1"})

        response_a = view(
            self._post_request(
                f"/student/exams/{exam.id}/submit/",
                student=self.student_a,
                data={"answers": [{"exam_question_id": question.id, "answer": "1"}]},
            ),
            pk=exam.id,
        )
        response_b = view(
            self._post_request(
                f"/student/exams/{exam.id}/submit/",
                student=self.student_b,
                data={"answers": [{"exam_question_id": question.id, "answer": "2"}]},
            ),
            pk=exam.id,
        )

        self.assertEqual(response_a.status_code, 201, response_a.data)
        self.assertEqual(response_b.status_code, 201, response_b.data)
        submissions = list(
            Submission.objects.filter(target_type=Submission.TargetType.EXAM, target_id=exam.id)
            .order_by("enrollment_id")
        )
        self.assertEqual(len(submissions), 2)
        self.assertEqual(submissions[0].user_id, self.student_a.user_id)
        self.assertEqual(submissions[1].user_id, self.student_b.user_id)
        self.assertEqual(submissions[0].meta["submitted_by_user_id"], self.parent_user.id)
        self.assertEqual(submissions[1].meta["submitted_by_user_id"], self.parent_user.id)
        self.assertEqual(mock_dispatch.call_count, 2)
