from __future__ import annotations

import json
from datetime import timedelta
from io import BytesIO, StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.results.models import (
    ExamAttempt,
    ExamResult,
    Result,
    ResultFact,
    ResultItem,
    ScoreEditDraft,
)
from apps.domains.results.services.exam_analysis_export import build_exam_analysis_export
from apps.domains.results.services.grading_service import grade_submission
from apps.domains.results.services.sync_result_from_submission import (
    sync_result_from_exam_submission,
)
from apps.domains.results.services.manual_subjective_score import (
    explicit_manual_total_score_for_result,
)
from apps.domains.results.services.manual_exam_grading import (
    apply_manual_grading,
    build_manual_grading_sheet,
    plan_manual_grading,
)
from apps.domains.results.services.omr_subjective_completion import (
    finalize_omr_result_if_ready,
    omr_subjective_completion_states,
)
from apps.domains.results.services.student_result_service import (
    get_my_exam_result_data,
)
from apps.domains.results.utils.ranking import compute_exam_rankings
from apps.domains.results.utils.exam_achievement import (
    compute_exam_achievement_bulk,
)
from apps.domains.results.views.admin_exam_subjective_score_view import (
    AdminExamSubjectiveScoreView,
)
from apps.domains.results.views.admin_exam_summary_view import AdminExamSummaryView
from apps.domains.results.views.admin_session_exams_summary_view import (
    AdminSessionExamsSummaryView,
)
from apps.domains.results.views.admin_student_grades_view import (
    AdminStudentGradesView,
)
from apps.domains.results.services.session_score_summary_service import (
    SessionScoreSummaryService,
)
from apps.support.results.enterprise_analytics import (
    build_teacher_enterprise_analytics,
)
from apps.support.student_app.results_summary import build_student_grades_summary
from apps.domains.results.views.admin_exam_analysis_insights_view import AdminExamAnalysisInsightsView
from apps.domains.results.views.admin_exam_result_detail_view import (
    AdminExamResultDetailView,
)
from apps.domains.results.views.admin_exam_results_view import (
    AdminExamResultsView,
)
from apps.domains.results.views.admin_exam_item_score_view import (
    AdminExamItemScoreView,
)
from apps.domains.results.views.admin_exam_objective_score_view import (
    AdminExamObjectiveScoreView,
)
from apps.domains.results.views.admin_exam_total_score_view import (
    AdminExamTotalScoreView,
)
from apps.domains.results.views.session_scores_view import (
    SessionScoreCorrectionView,
    SessionScoresView,
)
from apps.support.results.tests.omr_subjective_completion_fixtures import (
    AnswerKey,
    AssessmentCorrection,
    ClinicLink,
    Enrollment,
    Exam,
    ExamEnrollment,
    ExamQuestion,
    Lecture,
    OmrUploadBatch,
    OmrUploadBatchItem,
    OmrUploadBatchCompletionClaimView,
    OmrUploadBatchDetailView,
    OmrUploadBatchListView,
    ProgressPolicy,
    Session,
    SessionEnrollment,
    SessionProgress,
    SessionProgressCalculator,
    Sheet,
    Student,
    Submission,
    SubmissionAnswer,
    dispatch_progress_pipeline,
)


User = get_user_model()


class MixedOmrSubjectiveProjectionPostgresTests(TestCase):
    """A mixed OMR score is staff-visible but not published until grading is complete."""

    def setUp(self):
        self.tenant = Tenant.objects.create(
            code="mixed-omr-pending",
            name="Mixed OMR pending",
            is_active=True,
        )
        self.staff = User.objects.create_user(
            username="mixed-omr-staff",
            password="pw1234",
            tenant=self.tenant,
            is_staff=True,
        )
        TenantMembership.ensure_active(
            tenant=self.tenant,
            user=self.staff,
            role="admin",
        )
        self.factory = APIRequestFactory()
        student_user = User.objects.create_user(
            username="mixed-omr-student",
            password="pw1234",
            tenant=self.tenant,
        )
        self.student = Student.objects.create(
            tenant=self.tenant,
            user=student_user,
            name="Mixed OMR student",
            ps_number="MIXED-OMR-1",
            omr_code="87654321",
        )
        self.lecture = Lecture.objects.create(
            tenant=self.tenant,
            title="Mixed OMR lecture",
            name="Mixed OMR lecture",
            subject="MATH",
        )
        self.session = Session.objects.create(
            lecture=self.lecture,
            order=1,
            title="Mixed OMR session",
        )
        self.enrollment = Enrollment.objects.create(
            tenant=self.tenant,
            student=self.student,
            lecture=self.lecture,
            status="ACTIVE",
        )
        SessionEnrollment.objects.create(
            tenant=self.tenant,
            session=self.session,
            enrollment=self.enrollment,
        )
        self.exam = Exam.objects.create(
            tenant=self.tenant,
            title="Mixed OMR exam",
            exam_type=Exam.ExamType.REGULAR,
            grading_mode=Exam.GradingMode.CHOICE,
            pass_score=90,
            max_score=100,
            student_results_published=True,
        )
        self.exam.sessions.add(self.session)
        ExamEnrollment.objects.create(exam=self.exam, enrollment=self.enrollment)
        self.sheet = Sheet.objects.create(
            exam=self.exam,
            name="MAIN",
            total_questions=2,
            choice_count=1,
            essay_count=1,
        )
        self.choice = ExamQuestion.objects.create(
            sheet=self.sheet,
            number=1,
            score=80,
            question_kind=ExamQuestion.QuestionKind.CHOICE,
        )
        self.essay = ExamQuestion.objects.create(
            sheet=self.sheet,
            number=2,
            score=20,
            question_kind=ExamQuestion.QuestionKind.ESSAY,
        )
        AnswerKey.objects.create(
            exam=self.exam,
            answers={str(self.choice.id): "1", str(self.essay.id): "해설참조"},
        )
        ProgressPolicy.objects.create(
            lecture=self.lecture,
            video_required_rate=0,
            exam_start_session_order=1,
            exam_end_session_order=9999,
            exam_pass_score=90,
            exam_aggregate_strategy=ProgressPolicy.ExamAggregateStrategy.MAX,
            exam_pass_source=ProgressPolicy.ExamPassSource.EXAM,
            homework_start_session_order=9999,
            homework_end_session_order=9999,
            homework_pass_type=ProgressPolicy.HomeworkPassType.TEACHER_APPROVAL,
        )
        self.submission = Submission.objects.create(
            tenant=self.tenant,
            user=self.staff,
            enrollment=self.enrollment,
            target_type=Submission.TargetType.EXAM,
            target_id=self.exam.id,
            source=Submission.Source.OMR_SCAN,
            status=Submission.Status.ANSWERS_READY,
            meta={"manual_review": {"required": False}},
        )
        SubmissionAnswer.objects.create(
            tenant=self.tenant,
            submission=self.submission,
            exam_question_id=self.choice.id,
            answer="1",
        )

    def _grade_objective_only(self) -> tuple[ExamResult, Result]:
        legacy = grade_submission(self.submission.id)
        canonical = Result.objects.get(
            target_type="exam",
            target_id=self.exam.id,
            enrollment=self.enrollment,
        )
        return legacy, canonical

    def _new_omr_submission(self, *, answer: str = "1") -> Submission:
        submission = Submission.objects.create(
            tenant=self.tenant,
            user=self.staff,
            enrollment=self.enrollment,
            target_type=Submission.TargetType.EXAM,
            target_id=self.exam.id,
            source=Submission.Source.OMR_SCAN,
            status=Submission.Status.ANSWERS_READY,
            meta={"manual_review": {"required": False}},
        )
        SubmissionAnswer.objects.create(
            tenant=self.tenant,
            submission=submission,
            exam_question_id=self.choice.id,
            answer=answer,
        )
        return submission

    def _patch_item_score(self, *, question: ExamQuestion, score: float):
        request = self.factory.patch(
            "/results/admin/exams/items/",
            {"score": score},
            format="json",
            HTTP_X_SCORE_EDITOR_CLIENT="mixed-omr-browser",
            HTTP_X_SCORE_SESSION_ID=str(self.session.id),
        )
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)
        return AdminExamItemScoreView.as_view()(
            request,
            exam_id=self.exam.id,
            enrollment_id=self.enrollment.id,
            question_id=question.id,
        )

    def _configure_paper_math_numeric_keys(self):
        self.exam.grading_mode = Exam.GradingMode.MIXED
        self.exam.max_score = 50
        self.exam.pass_score = 15
        self.exam.save(update_fields=["grading_mode", "max_score", "pass_score", "updated_at"])
        self.sheet.total_questions = 32
        self.sheet.choice_count = 30
        self.sheet.essay_count = 2
        self.sheet.save(update_fields=["total_questions", "choice_count", "essay_count"])
        self.choice.score = 1
        self.choice.save(update_fields=["score"])
        self.essay.number = 31
        self.essay.score = 10
        self.essay.save(update_fields=["number", "score"])
        choices = [self.choice, *ExamQuestion.objects.bulk_create([
            ExamQuestion(sheet=self.sheet, number=number, score=1,
                         question_kind=ExamQuestion.QuestionKind.CHOICE)
            for number in range(2, 31)
        ])]
        essays = [self.essay, ExamQuestion.objects.create(
            sheet=self.sheet, number=32, score=10,
            question_kind=ExamQuestion.QuestionKind.ESSAY,
        )]
        key = AnswerKey.objects.get(exam=self.exam)
        key.answers = {str(question.id): "1" for question in choices}
        key.answers.update({str(question.id): "0" for question in essays})
        key.save(update_fields=["answers", "updated_at"])
        SubmissionAnswer.objects.bulk_create([
            SubmissionAnswer(tenant=self.tenant, submission=self.submission,
                             exam_question_id=question.id, answer="1")
            for question in choices[1:]
        ])
        return key, essays

    def test_paper_math_numeric_keys_keep_manual_scores_through_review_and_regrade(self):
        key, essays = self._configure_paper_math_numeric_keys()
        client = APIClient()
        client.force_authenticate(user=self.staff)
        for answer, expected_score in [("2", 29), ("1", 30)]:
            response = client.post(
                f"/api/v1/submissions/submissions/{self.submission.id}/manual-edit/",
                {"answers": [{"exam_question_id": self.choice.id, "answer": answer}]},
                format="json", HTTP_HOST="api.hakwonplus.com",
                HTTP_X_TENANT_CODE=self.tenant.code,
                HTTP_X_SCORE_EDITOR_CLIENT="mixed-omr-browser",
            )
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(float(response.data["score"]), expected_score)
            self.assertFalse(response.data["projection_ready"])
            self.assertEqual(response.data["grading_status"], "subjective_pending")
        canonical = Result.objects.get(target_type="exam", target_id=self.exam.id,
                                       enrollment=self.enrollment)
        self.assertFalse(ResultItem.objects.filter(result=canonical, question__in=essays).exists())
        ScoreEditDraft.objects.create(
            tenant=self.tenant, session=self.session, editor_user=self.staff,
            client_id="mixed-omr-browser",
            payload={"client_id": "mixed-omr-browser", "changes": []},
        )
        for essay, score in zip(essays, [8, 9]):
            response = self._patch_item_score(question=essay, score=score)
            self.assertEqual(response.status_code, 200, response.data)
        canonical.refresh_from_db()
        self.assertEqual(float(canonical.total_score), 47)

        # An answer-key and maximum-score correction must not reinterpret the
        # teacher's paper essay scores as numeric auto-graded answers.
        key.answers[str(self.choice.id)] = "2"
        key.save(update_fields=["answers", "updated_at"])
        self.choice.score = 2
        self.choice.save(update_fields=["score"])
        self.exam.max_score = 51
        self.exam.save(update_fields=["max_score", "updated_at"])
        from academy.application.use_cases.omr.grading_readiness import (
            grade_omr_submission_if_ready,
        )
        decision = grade_omr_submission_if_ready(self.submission.id, allow_done_regrade=True)
        self.assertTrue(decision.graded)
        canonical.refresh_from_db()
        legacy = ExamResult.objects.get(submission=self.submission)
        self.assertEqual(float(canonical.objective_score), 29)
        self.assertEqual(float(canonical.total_score), 46)
        self.assertEqual(float(canonical.max_score), 51)
        self.assertEqual(legacy.status, ExamResult.Status.FINAL)
        self.assertEqual(float(legacy.subjective_score), 17)
        self.assertEqual(float(legacy.total_score), 46)
        self.assertEqual(list(ResultItem.objects.filter(result=canonical, question__in=essays)
                              .order_by("question__number").values_list("score", flat=True)), [8, 9])
        self.assertFalse(SubmissionAnswer.objects.filter(submission=self.submission,
                                                        exam_question_id__in=[q.id for q in essays]).exists())

    def _confirm_scan(self, submission, *, allow_duplicate=False):
        client = APIClient()
        client.force_authenticate(user=self.staff)
        url = f"/api/v1/submissions/submissions/{submission.id}/manual-edit/"
        return client.post(
            url + ("?allow_duplicate=1" if allow_duplicate else ""),
            {"identifier": {"enrollment_id": self.enrollment.id},
             "answers": list(submission.answers.values("exam_question_id", "answer"))},
            format="json", HTTP_HOST="api.hakwonplus.com", HTTP_X_TENANT_CODE=self.tenant.code,
            HTTP_X_SCORE_EDITOR_CLIENT="mixed-omr-browser",
        )

    def _graded_math_paper_and_rescan(self):
        _, essays = self._configure_paper_math_numeric_keys()
        _, result = self._grade_objective_only()
        self._acquire_score_lease()
        for essay, score in zip(essays, (8, 9)):
            response = self._patch_item_score(question=essay, score=score)
            self.assertEqual(response.status_code, 200, response.data)
        result.refresh_from_db()
        self.assertEqual(result.total_score, 47)
        marked_item = result.items.get(question__number=2)
        marked_item.include_in_wrong_note = True
        marked_item.save(update_fields=["include_in_wrong_note"])

        replacement = self._new_omr_submission(answer="2")
        SubmissionAnswer.objects.bulk_create([
            SubmissionAnswer(tenant=self.tenant, submission=replacement,
                             exam_question_id=row.exam_question_id, answer=row.answer)
            for row in self.submission.answers.exclude(exam_question_id=self.choice.id)
        ])
        return result, essays, marked_item, replacement

    def test_manual_overwrite_regrades_replacement_scan_and_preserves_teacher_marks(self):
        from apps.domains.results.services.question_stats_service import QuestionStatsService

        result, essays, marked_item, replacement = self._graded_math_paper_and_rescan()
        attempt_id = result.attempt_id
        conflict = self._confirm_scan(replacement)
        self.assertEqual(conflict.status_code, 409, conflict.data)
        self.assertEqual(conflict.data["code"], "DUPLICATE_ENROLLMENT")
        result.refresh_from_db()
        self.assertEqual(result.total_score, 47)
        self.assertEqual(result.attempt.submission_id, self.submission.id)

        accepted = self._confirm_scan(replacement, allow_duplicate=True)
        self.assertEqual(accepted.status_code, 200, accepted.data)
        result.refresh_from_db()
        self.assertEqual((result.objective_score, result.total_score), (29, 46))
        attempt = ExamAttempt.objects.get(exam=self.exam, enrollment=self.enrollment)
        self.assertEqual((attempt.id, attempt.submission_id, attempt.is_representative),
                         (attempt_id, replacement.id, True))
        self.assertEqual(list(result.items.filter(question__in=essays).order_by("question__number")
                              .values_list("score", flat=True)), [8, 9])
        marked_item.refresh_from_db()
        self.assertTrue(marked_item.include_in_wrong_note)
        stats = QuestionStatsService.per_question_stats(exam_id=self.exam.id)
        first = next(row for row in stats if row["question_id"] == self.choice.id)
        self.assertEqual((first["attempts"], first["correct"]), (1, 0))
        legacy = ExamResult.objects.get(submission=replacement)
        self.assertEqual((legacy.status, legacy.total_score), (ExamResult.Status.FINAL, 46))
        grades = build_student_grades_summary(tenant=self.tenant, student=self.student)
        self.assertEqual(grades["exams"][0]["total_score"], 46)

        # Repeating an already accepted scan must not append new grading facts.
        facts = list(ResultFact.objects.filter(attempt=attempt).order_by("id").values())
        repeat = self._confirm_scan(replacement, allow_duplicate=True)
        self.assertEqual(repeat.status_code, 200, repeat.data)
        self.assertEqual(list(ResultFact.objects.filter(attempt=attempt).order_by("id").values()), facts)
        attempt.refresh_from_db()
        self.assertEqual(len(attempt.meta["omr_scan_replacements"]), 1)

    def test_incomplete_replacement_rolls_back_both_adoption_actions_until_repaired(self):
        from django.apps import apps

        result, _, _, replacement = self._graded_math_paper_and_rescan()
        missing_id = replacement.answers.order_by("exam_question_id").last().exam_question_id
        replacement.answers.filter(exam_question_id=missing_id).delete()
        apps.get_model("submissions", "OMRRecognitionRun").objects.create(
            tenant=self.tenant, submission=replacement, status="DONE", answer_count=29,
            contract_snapshot={"auto_detect_count": 30},
        )
        original = self._exam_grading_snapshot(result)
        scans = Submission.objects.filter(pk__in=[self.submission.pk, replacement.pk]).order_by("pk")
        original_scans = list(scans.values())
        matches = apps.get_model("submissions", "OMRStudentMatch").objects.filter(submission=replacement)
        original_matches = list(matches.values())
        client = APIClient()
        client.force_authenticate(user=self.staff)
        accept_url = f"/api/v1/submissions/submissions/{replacement.id}/accept-from-duplicates/"
        def accept():
            return client.post(accept_url, {}, format="json", HTTP_HOST="api.hakwonplus.com",
                               HTTP_X_TENANT_CODE=self.tenant.code)

        for action in (lambda: self._confirm_scan(replacement, allow_duplicate=True), accept):
            response = action()
            self.assertEqual(response.status_code, 409, response.data)
            self.assertEqual(response.data["code"], "OMR_REPLACEMENT_NOT_READY")
            self.assertIn("answers:29/30", response.data["missing"])
            self.assertEqual(self._exam_grading_snapshot(result), original)
            self.assertEqual(list(scans.values()), original_scans)
            self.assertEqual(list(matches.values()), original_matches)
        SubmissionAnswer.objects.create(tenant=self.tenant, submission=replacement,
                                        exam_question_id=missing_id, answer="1")
        recovered = accept()
        self.assertEqual(recovered.status_code, 200, recovered.data)
        result.refresh_from_db()
        self.assertEqual((result.total_score, result.attempt.submission_id), (46, replacement.id))
        facts = list(ResultFact.objects.filter(attempt=result.attempt).order_by("pk").values())
        self.assertEqual(accept().status_code, 200)
        self.assertEqual(list(ResultFact.objects.filter(attempt=result.attempt).order_by("pk").values()), facts)

    def test_replacement_scan_preserves_explicit_total_on_same_sitting(self):
        _, result = self._grade_objective_only()
        saved = self._patch_aggregate_score(65, view=AdminExamTotalScoreView)
        self.assertEqual(saved.status_code, 200, saved.data)
        replacement = self._new_omr_submission(answer="2")
        accepted = self._confirm_scan(replacement, allow_duplicate=True)
        self.assertEqual(accepted.status_code, 200, accepted.data)
        result.refresh_from_db()
        self.assertEqual((result.objective_score, result.total_score), (0, 65))
        self.assertEqual(result.attempt.submission_id, replacement.id)

    def test_paper_math_numeric_keys_still_reject_missing_objective_answer(self):
        self._configure_paper_math_numeric_keys()
        SubmissionAnswer.objects.filter(submission=self.submission,
                                        exam_question_id=self.choice.id).delete()
        from apps.domains.results.services.exam_grading_service import ExamGradingService
        from apps.domains.results.services.sync_result_from_submission import (
            sync_result_from_exam_submission,
        )
        for grade in [
            lambda: ExamGradingService().auto_grade_objective(submission_id=self.submission.id),
            lambda: sync_result_from_exam_submission(self.submission.id),
        ]:
            with self.assertRaises(DjangoValidationError) as raised:
                grade()
            self.assertEqual(raised.exception.message_dict["code"], ["OMR_ANSWERS_INCOMPLETE"])
        self.assertFalse(ExamResult.objects.filter(submission=self.submission).exists())
        self.assertFalse(Result.objects.filter(target_type="exam", target_id=self.exam.id).exists())
        self.assertFalse(ResultFact.objects.filter(submission_id=self.submission.id).exists())

    def test_objective_only_mixed_omr_stays_draft_and_dispatches_projection_retraction(self):
        with patch(
            "apps.domains.results.services.grading_service.dispatch_progress_pipeline"
        ) as dispatch:
            legacy, canonical = self._grade_objective_only()

        self.assertEqual(legacy.status, ExamResult.Status.DRAFT)
        self.assertIsNone(legacy.finalized_at)
        self.assertEqual(float(canonical.objective_score), 80.0)
        self.assertEqual(float(canonical.total_score), 80.0)
        self.assertEqual(float(canonical.max_score), 100.0)
        dispatch.assert_called_once_with(submission_id=self.submission.id)

    def test_sitting_waits_for_final_essay_and_keeps_prior_attempt_during_retake(self):
        from apps.domains.results.services.exam_sitting import SittingConflict, confirm_sitting, history_sittings

        legacy, canonical = self._grade_objective_only()
        first_id = canonical.attempt_id
        attempts = ExamAttempt.objects.filter(exam=self.exam, enrollment=self.enrollment)

        def history():
            return history_sittings(tenant=self.tenant, attempts=attempts.all())

        def save(revision):
            return confirm_sitting(
                tenant=self.tenant, actor_id=self.staff.pk, exam_id=self.exam.pk,
                enrollment_id=self.enrollment.pk, attempt_id=first_id,
                session_ids=[self.session.pk], revision=revision,
            )

        self.assertEqual(legacy.status, ExamResult.Status.DRAFT)
        self.assertEqual(history(), {})
        self._patch_aggregate_score(0)
        ScoreEditDraft.objects.filter(session=self.session, editor_user=self.staff).delete()
        revision = history()[first_id]["revision"]
        # The attempt itself is unchanged when a final submission goes back to review.
        Submission.objects.filter(pk=self.submission.pk).update(meta={"manual_review": {"required": True}})
        self.assertEqual(history(), {})
        with self.assertRaises(SittingConflict):
            save(revision)
        Submission.objects.filter(pk=self.submission.pk).update(meta={})
        ExamResult.objects.filter(pk=legacy.pk).update(status=ExamResult.Status.DRAFT)
        with self.assertRaises(SittingConflict):
            save(revision)
        self.assertEqual(attempts.get().sitting_record, {})
        ExamResult.objects.filter(pk=legacy.pk).update(status=ExamResult.Status.FINAL)
        saved = save(revision)
        self.exam.allow_retake = True
        self.exam.max_attempts = 2
        self.exam.save(update_fields=["allow_retake", "max_attempts", "updated_at"])
        self.assertEqual(grade_submission(self._new_omr_submission().id).status, ExamResult.Status.DRAFT)
        self.assertEqual(attempts.count(), 2)
        self.assertEqual(history(), {first_id: saved})

    def test_new_pending_scan_retracts_prior_final_progress_and_recovers_after_subjective_save(self):
        self._grade_objective_only()
        draft = ScoreEditDraft.objects.create(
            tenant=self.tenant,
            session=self.session,
            editor_user=self.staff,
            client_id="mixed-omr-progress-recovery",
            payload={"client_id": "mixed-omr-progress-recovery", "changes": []},
        )

        def patch_subjective(score: float):
            request = self.factory.patch(
                "/results/admin/exams/subjective/",
                {"score": score},
                format="json",
                HTTP_X_SCORE_EDITOR_CLIENT="mixed-omr-progress-recovery",
                HTTP_X_SCORE_SESSION_ID=str(self.session.id),
            )
            request.tenant = self.tenant
            force_authenticate(request, user=self.staff)
            with self.captureOnCommitCallbacks(execute=True):
                return AdminExamSubjectiveScoreView.as_view()(
                    request,
                    exam_id=self.exam.id,
                    enrollment_id=self.enrollment.id,
                )

        first_final = patch_subjective(20)
        self.assertEqual(first_final.status_code, 200, first_final.data)
        self.assertTrue(first_final.data["projection_ready"])
        progress = SessionProgress.objects.get(
            enrollment=self.enrollment,
            session=self.session,
        )
        self.assertTrue(progress.exam_passed)
        self.assertEqual(float(progress.exam_aggregate_score), 100.0)

        self.exam.allow_retake = True
        self.exam.max_attempts = 2
        self.exam.save(update_fields=["allow_retake", "max_attempts", "updated_at"])
        second_submission = self._new_omr_submission()
        second_legacy = grade_submission(second_submission.id)
        self.assertEqual(second_legacy.status, ExamResult.Status.DRAFT)

        progress.refresh_from_db()
        self.assertFalse(progress.exam_passed)
        self.assertIsNone(progress.exam_aggregate_score)
        score_request = self.factory.get(
            f"/results/admin/sessions/{self.session.id}/scores/"
        )
        score_request.tenant = self.tenant
        force_authenticate(score_request, user=self.staff)
        pending_response = SessionScoresView.as_view()(
            score_request,
            session_id=self.session.id,
        )
        pending_block = pending_response.data["rows"][0]["exams"][0]["block"]
        self.assertEqual(pending_block["grading_status"], "subjective_pending")
        self.assertIsNone(pending_block["passed"])

        draft.payload = {
            "client_id": "mixed-omr-progress-recovery",
            "changes": [],
        }
        draft.save(update_fields=["payload", "updated_at"])
        second_final = patch_subjective(20)
        self.assertEqual(second_final.status_code, 200, second_final.data)
        self.assertTrue(second_final.data["projection_ready"])
        progress.refresh_from_db()
        self.assertTrue(progress.exam_passed)
        self.assertEqual(float(progress.exam_aggregate_score), 100.0)

    def test_omr_review_save_reports_objective_regrade_without_final_projection(self):
        unrelated_submission = Submission.objects.create(
            tenant=self.tenant,
            user=self.staff,
            enrollment=self.enrollment,
            target_type=Submission.TargetType.EXAM,
            target_id=self.exam.id,
            source=Submission.Source.ONLINE,
            status=Submission.Status.DONE,
        )
        ExamResult.objects.create(
            submission=unrelated_submission,
            exam=self.exam,
        )
        self._grade_objective_only()
        client = APIClient()
        client.force_authenticate(user=self.staff)
        response = client.post(
            f"/api/v1/submissions/submissions/{self.submission.id}/manual-edit/",
            {
                "answers": [
                    {
                        "exam_question_id": self.choice.id,
                        "answer": "1",
                    }
                ],
                "note": "mixed_omr_realuse_review",
            },
            format="json",
            HTTP_HOST="api.hakwonplus.com",
            HTTP_X_TENANT_CODE=self.tenant.code,
        )

        payload = response.json()
        self.assertEqual(response.status_code, 200, payload)
        self.assertTrue(payload["graded"])
        self.assertFalse(payload["projection_ready"])
        self.assertEqual(payload["grading_status"], "subjective_pending")
        self.assertEqual(float(payload["score"]), 80.0)

    def test_omr_result_sync_failure_rolls_back_and_skips_projection_dispatch(self):
        with patch(
            "apps.domains.results.services.grading_service.sync_result_from_exam_submission",
            side_effect=RuntimeError("result sync failed"),
        ), patch(
            "apps.domains.results.services.grading_service.dispatch_progress_pipeline"
        ) as dispatch:
            with self.assertRaises(RuntimeError):
                grade_submission(self.submission.id)

        self.assertFalse(
            ExamResult.objects.filter(submission=self.submission).exists()
        )
        dispatch.assert_not_called()

    def test_objective_only_mixed_omr_is_hidden_from_student_and_rank(self):
        _legacy, canonical = self._grade_objective_only()
        request = SimpleNamespace(tenant=self.tenant, user=self.student.user)

        with patch(
            "apps.domains.results.services.student_result_service.get_request_student",
            return_value=self.student,
        ):
            payload = get_my_exam_result_data(request, self.exam.id, tenant=self.tenant)
        rankings = compute_exam_rankings(
            exam_id=self.exam.id,
            tenant=self.tenant,
            lecture_ids={self.lecture.id},
        )

        self.assertFalse(payload["student_results_published"])
        self.assertEqual(payload["grading_status"], "subjective_pending")
        self.assertNotIn("total_score", payload)
        self.assertNotIn(self.enrollment.id, rankings)
        self.assertEqual(float(canonical.objective_score), 80.0)

    def test_historical_final_partial_omr_is_still_hidden(self):
        legacy, _canonical = self._grade_objective_only()
        legacy.status = ExamResult.Status.FINAL
        legacy.save(update_fields=["status", "updated_at"])
        request = SimpleNamespace(tenant=self.tenant, user=self.student.user)

        with patch(
            "apps.domains.results.services.student_result_service.get_request_student",
            return_value=self.student,
        ):
            payload = get_my_exam_result_data(request, self.exam.id, tenant=self.tenant)
        rankings = compute_exam_rankings(
            exam_id=self.exam.id,
            tenant=self.tenant,
            lecture_ids={self.lecture.id},
        )

        self.assertFalse(payload["student_results_published"])
        self.assertEqual(payload["grading_status"], "subjective_pending")
        self.assertNotIn("total_score", payload)
        self.assertNotIn(self.enrollment.id, rankings)

    def test_pending_partial_is_visible_but_scoreless_in_student_parent_and_staff_history(self):
        self._grade_objective_only()

        student_payload = build_student_grades_summary(
            tenant=self.tenant,
            student=self.student,
        )
        student_exam = student_payload["exams"][0]
        self.assertEqual(student_exam["grading_status"], "subjective_pending")
        self.assertTrue(student_exam["is_provisional"])
        self.assertIsNone(student_exam["total_score"])
        self.assertIsNone(student_exam["is_pass"])
        self.assertIsNone(student_exam["rank"])
        self.assertEqual(student_exam["total_questions"], 0)
        self.assertEqual(student_exam["wrong_question_numbers"], [])
        self.assertEqual(student_payload["exam_summary"]["scored_count"], 0)
        self.assertEqual(student_payload["exam_trend"], [])

        # Parent grades use the same authorized student read model. Keep this
        # assertion explicit so future parent-only shaping cannot leak the score.
        parent_payload = build_student_grades_summary(
            tenant=self.tenant,
            student=self.student,
        )
        self.assertIsNone(parent_payload["exams"][0]["total_score"])
        self.assertEqual(
            parent_payload["exams"][0]["grading_status"],
            "subjective_pending",
        )

        staff_request = self.factory.get(
            "/results/admin/student-grades/",
            {"student_id": self.student.id},
        )
        staff_request.tenant = self.tenant
        force_authenticate(staff_request, user=self.staff)
        staff_response = AdminStudentGradesView.as_view()(staff_request)
        self.assertEqual(staff_response.status_code, 200, staff_response.data)
        staff_exam = staff_response.data["exams"][0]
        self.assertIsNone(staff_exam["total_score"])
        self.assertIsNone(staff_exam["rank"])
        self.assertEqual(staff_exam["grading_status"], "subjective_pending")
        self.assertEqual(staff_response.data["exam_summary"]["scored_count"], 0)

    def test_pending_partial_is_excluded_from_all_staff_score_aggregates(self):
        self._grade_objective_only()

        exam_request = self.factory.get(
            f"/results/admin/exams/{self.exam.id}/summary/"
        )
        exam_request.tenant = self.tenant
        force_authenticate(exam_request, user=self.staff)
        exam_response = AdminExamSummaryView.as_view()(
            exam_request,
            exam_id=self.exam.id,
        )
        self.assertEqual(exam_response.status_code, 200, exam_response.data)
        self.assertEqual(float(exam_response.data["avg_score"]), 0.0)
        self.assertEqual(exam_response.data["pass_count"], 0)
        self.assertEqual(exam_response.data["fail_count"], 0)

        session_request = self.factory.get(
            f"/results/admin/sessions/{self.session.id}/exams/summary/"
        )
        session_request.tenant = self.tenant
        force_authenticate(session_request, user=self.staff)
        session_response = AdminSessionExamsSummaryView.as_view()(
            session_request,
            session_id=self.session.id,
        )
        self.assertEqual(session_response.status_code, 200, session_response.data)
        session_exam = session_response.data["exams"][0]
        self.assertEqual(float(session_exam["avg_score"]), 0.0)
        self.assertEqual(session_exam["participant_count"], 0)
        self.assertEqual(session_exam["pass_count"], 0)
        self.assertEqual(session_exam["fail_count"], 0)

        score_summary = SessionScoreSummaryService.build(session_id=self.session.id)
        self.assertEqual(float(score_summary["avg_score"]), 0.0)
        self.assertEqual(float(score_summary["min_score"]), 0.0)
        self.assertEqual(float(score_summary["max_score"]), 0.0)

        analytics = build_teacher_enterprise_analytics(
            tenant=self.tenant,
            days=365,
        )
        self.assertEqual(analytics["summary"]["scored_count"], 0)
        self.assertIsNone(analytics["summary"]["avg_score_pct"])
        self.assertEqual(analytics["top_exams"], [])
        self.assertEqual(analytics["weak_questions"], [])

    def test_reconcile_command_dry_run_then_retracts_historical_projections(self):
        legacy, _canonical = self._grade_objective_only()
        legacy.status = ExamResult.Status.FINAL
        legacy.save(update_fields=["status", "updated_at"])
        progress, _ = SessionProgress.objects.update_or_create(
            enrollment=self.enrollment,
            session=self.session,
            defaults={
                "exam_attempted": True,
                "exam_aggregate_score": 80,
                "exam_passed": True,
            },
        )
        link = ClinicLink.objects.create(
            tenant=self.tenant,
            enrollment=self.enrollment,
            session=self.session,
            reason=ClinicLink.Reason.AUTO_FAILED,
            is_auto=True,
            source_type="exam",
            source_id=self.exam.id,
        )

        session_request = self.factory.get(
            f"/results/admin/sessions/{self.session.id}/exams/summary/"
        )
        session_request.tenant = self.tenant
        force_authenticate(session_request, user=self.staff)
        session_response = AdminSessionExamsSummaryView.as_view()(
            session_request,
            session_id=self.session.id,
        )
        self.assertEqual(session_response.status_code, 200, session_response.data)
        self.assertEqual(float(session_response.data["pass_rate"]), 0.0)
        self.assertEqual(float(session_response.data["clinic_rate"]), 0.0)

        exam_request = self.factory.get(
            f"/results/admin/exams/{self.exam.id}/summary/"
        )
        exam_request.tenant = self.tenant
        force_authenticate(exam_request, user=self.staff)
        exam_response = AdminExamSummaryView.as_view()(
            exam_request,
            exam_id=self.exam.id,
        )
        self.assertEqual(exam_response.data["clinic_count"], 0)

        dry_output = StringIO()
        call_command(
            "reconcile_mixed_omr_projections",
            tenant=self.tenant.id,
            stdout=dry_output,
            as_json=True,
        )
        dry_payload = json.loads(dry_output.getvalue())
        self.assertTrue(dry_payload["dry_run"])
        self.assertEqual(dry_payload["pending_result_count"], 1)
        self.assertEqual(dry_payload["stale_progress_count"], 1)
        self.assertEqual(dry_payload["stale_clinic_count"], 1)
        progress.refresh_from_db()
        link.refresh_from_db()
        self.assertEqual(float(progress.exam_aggregate_score), 80.0)
        self.assertTrue(progress.exam_passed)
        self.assertIsNone(link.resolved_at)

        apply_output = StringIO()
        call_command(
            "reconcile_mixed_omr_projections",
            tenant=self.tenant.id,
            apply=True,
            stdout=apply_output,
            as_json=True,
        )
        apply_payload = json.loads(apply_output.getvalue())
        self.assertFalse(apply_payload["dry_run"])
        self.assertEqual(apply_payload["reconciled_count"], 1)
        progress.refresh_from_db()
        link.refresh_from_db()
        self.assertIsNone(progress.exam_aggregate_score)
        self.assertFalse(progress.exam_passed)
        self.assertEqual(
            progress.exam_meta["exams"][0]["grading_status"],
            "subjective_pending",
        )
        self.assertIsNotNone(link.resolved_at)
        self.assertEqual(
            link.resolution_type,
            ClinicLink.ResolutionType.GRADING_RETRACTED,
        )

    def test_objective_only_mixed_omr_does_not_create_clinic_projection(self):
        self._grade_objective_only()

        dispatch_progress_pipeline(submission_id=self.submission.id)

        self.assertFalse(
            ClinicLink.objects.filter(
                tenant=self.tenant,
                enrollment=self.enrollment,
                source_type="exam",
                source_id=self.exam.id,
            ).exists()
        )

    def _work_grading(self, params=None):
        from django.urls import resolve

        url = f"/api/v1/results/admin/sessions/{self.session.pk}/work-roster/"
        request = self.factory.get(url, params or {})
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)
        match = resolve(url)
        response = match.func(request, **match.kwargs)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["grading"]

    def test_work_roster_differentiates_review_objective_absence_and_ordinary_grading(self):
        _, result = self._grade_objective_only()
        self._work_grading()
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self._work_grading()[0]["reason"], "subjective_pending")
        self.assertFalse(any(q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for q in queries))
        self.assertFalse(ScoreEditDraft.objects.exists())
        self.submission.refresh_from_db()
        self.submission.meta = {**self.submission.meta, "manual_review": {"required": True}}
        self.submission.save(update_fields=["meta"])
        review = self._work_grading()[0]
        self.assertEqual(review["reason"], "manual_review_required")
        self.assertEqual(review["submission_id"], self.submission.pk)
        attempt = result.attempt
        attempt.meta = {**attempt.meta, "status": "NOT_SUBMITTED"}
        attempt.save(update_fields=["meta"])
        self.assertEqual(self._work_grading(), [])
        attempt.submission_id = 0
        attempt.meta = {"awaiting_omr_objective": {}}
        attempt.save(update_fields=["submission_id", "meta"])
        unmatched = self._work_grading()[0]
        self.assertEqual(unmatched["reason"], "objective_pending")
        self.assertNotIn("submission_id", unmatched)
        attempt.meta = {"total_score": 0}
        attempt.save(update_fields=["meta"])
        self.assertEqual(self._work_grading(), [])

    def test_work_roster_filters_to_assigned_exam_while_reusing_its_current_result(self):
        from django.apps import apps

        self._grade_objective_only()
        other = Student.objects.create(
            tenant=self.tenant, name="Other", ps_number="MIXED-OTHER", omr_code="11112222",
            user=User.objects.create_user(tenant=self.tenant, username="work-peer"),
        )
        peer = Enrollment.objects.create(tenant=self.tenant, student=other, lecture=self.lecture)
        ExamEnrollment.objects.create(exam=self.exam, enrollment=peer)
        ExamEnrollment.objects.filter(exam=self.exam, enrollment=self.enrollment).delete()
        self.assertEqual(self._work_grading(), [])
        ExamEnrollment.objects.create(exam=self.exam, enrollment=self.enrollment)
        self.assertEqual(len(self._work_grading()), 1)
        mark = apps.get_model("attendance", "Attendance").objects.create(
            tenant=self.tenant, session=self.session, enrollment=self.enrollment, status="ABSENT",
        )
        self.assertEqual(self._work_grading(), [])
        mark.status = "ONLINE"
        mark.save(update_fields=["status"])
        self.assertEqual(len(self._work_grading()), 1)
        mark.status = "SECESSION"
        mark.save(update_fields=["status"])
        self.assertEqual(self._work_grading(), [])

    def test_session_score_entry_shows_actionable_pending_without_clinic_or_correction(self):
        self._grade_objective_only()
        ClinicLink.objects.create(
            tenant=self.tenant,
            enrollment=self.enrollment,
            session=self.session,
            reason=ClinicLink.Reason.AUTO_FAILED,
            is_auto=True,
            source_type="exam",
            source_id=self.exam.id,
        )
        request = self.factory.get(
            f"/results/admin/sessions/{self.session.id}/scores/"
        )
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)

        response = SessionScoresView.as_view()(request, session_id=self.session.id)

        self.assertEqual(response.status_code, 200, response.data)
        row = next(
            item
            for item in response.data["rows"]
            if item["enrollment_id"] == self.enrollment.id
        )
        exam_entry = next(
            item for item in row["exams"] if item["exam_id"] == self.exam.id
        )
        self.assertEqual(
            exam_entry["block"]["grading_status"],
            "subjective_pending",
        )
        self.assertEqual(float(exam_entry["block"]["objective_score"]), 80.0)
        tasks = self._work_grading()
        self.assertEqual(tasks, [{
            "enrollment_id": self.enrollment.id, "student_name": self.student.name,
            "exam_id": self.exam.id, "exam_title": self.exam.title,
            "reason": exam_entry["block"]["grading_pending_reason"],
        }])
        self.assertEqual(tasks[0]["reason"], "subjective_pending")
        self.assertEqual(self._work_grading({"schedule": 0}), tasks)
        self.assertEqual(float(exam_entry["block"]["score"]), 80.0)
        self.assertIsNone(exam_entry["block"]["subjective_score"])
        self.assertIsNone(exam_entry["block"]["passed"])
        self.assertFalse(exam_entry["block"]["clinic_required"])
        self.assertIsNone(exam_entry["block"]["correction_status"])
        self.assertIsNone(exam_entry["clinic_link_id"])
        self.assertFalse(row["clinic_required"])

    def test_pending_mixed_omr_rejects_correction_without_side_effects_then_allows_final(self):
        _legacy, canonical = self._grade_objective_only()
        link = ClinicLink.objects.create(
            tenant=self.tenant,
            enrollment=self.enrollment,
            session=self.session,
            reason=ClinicLink.Reason.AUTO_FAILED,
            is_auto=True,
            source_type="exam",
            source_id=self.exam.id,
        )

        def correction_request():
            request = self.factory.patch(
                f"/results/admin/sessions/{self.session.id}/corrections/",
                {
                    "enrollment_id": self.enrollment.id,
                    "source_type": "exam",
                    "source_id": self.exam.id,
                    "completed": True,
                    "note": "검증 완료",
                },
                format="json",
            )
            request.tenant = self.tenant
            force_authenticate(request, user=self.staff)
            return request

        with patch(
            "apps.domains.progress.services.clinic_resolution_service._send_resolution_notification"
        ) as notify:
            with self.captureOnCommitCallbacks(execute=True):
                pending_response = SessionScoreCorrectionView.as_view()(
                    correction_request(),
                    session_id=self.session.id,
                )

        self.assertEqual(pending_response.status_code, 400, pending_response.data)
        self.assertFalse(
            AssessmentCorrection.objects.filter(
                tenant=self.tenant,
                enrollment=self.enrollment,
                session=self.session,
                source_type="exam",
                source_id=self.exam.id,
            ).exists()
        )
        link.refresh_from_db()
        self.assertIsNone(link.resolved_at)
        self.assertIsNone(link.resolution_type)
        self.assertEqual(link.resolution_history, [])
        notify.assert_not_called()

        ResultFact.objects.create(
            target_type="exam",
            target_id=self.exam.id,
            enrollment=self.enrollment,
            submission_id=self.submission.id,
            attempt_id=canonical.attempt_id,
            question_id=0,
            answer="",
            is_correct=True,
            score=15,
            max_score=20,
            source="manual_subjective",
            meta={"manual_subjective": True, "subjective_score": 15},
        )
        canonical.total_score = 95
        canonical.save(update_fields=["total_score", "updated_at"])
        from apps.domains.results.services.omr_subjective_completion import (
            finalize_omr_result_if_ready,
        )

        decision = finalize_omr_result_if_ready(result_id=canonical.id)
        self.assertTrue(decision.projection_ready)

        with patch(
            "apps.domains.progress.services.clinic_resolution_service._send_resolution_notification"
        ) as notify:
            with self.captureOnCommitCallbacks(execute=True):
                final_response = SessionScoreCorrectionView.as_view()(
                    correction_request(),
                    session_id=self.session.id,
                )

        self.assertEqual(final_response.status_code, 200, final_response.data)
        correction = AssessmentCorrection.objects.get(
            tenant=self.tenant,
            enrollment=self.enrollment,
            session=self.session,
            source_type="exam",
            source_id=self.exam.id,
        )
        self.assertTrue(correction.completed)
        link.refresh_from_db()
        self.assertIsNotNone(link.resolved_at)
        self.assertEqual(
            link.resolution_type,
            ClinicLink.ResolutionType.MANUAL_OVERRIDE,
        )
        self.assertEqual(len(link.resolution_history), 1)
        notify.assert_called_once_with(
            link.id,
            self.enrollment.id,
            link.resolved_at,
            ClinicLink.ResolutionType.MANUAL_OVERRIDE,
        )

    def test_latest_session_aggregate_ignores_newer_pending_mixed_omr(self):
        now = timezone.now()
        confirmed_exam = Exam.objects.create(
            tenant=self.tenant,
            title="Confirmed earlier exam",
            exam_type=Exam.ExamType.REGULAR,
            grading_mode=Exam.GradingMode.CHOICE,
            pass_score=60,
            max_score=100,
        )
        confirmed_exam.sessions.add(self.session)
        ExamEnrollment.objects.create(
            exam=confirmed_exam,
            enrollment=self.enrollment,
        )
        confirmed_attempt = ExamAttempt.objects.create(
            exam=confirmed_exam,
            enrollment=self.enrollment,
            submission_id=0,
            attempt_index=1,
            is_representative=True,
            status="done",
            meta={"total_score": 70, "max_score": 100},
        )
        Result.objects.create(
            target_type="exam",
            target_id=confirmed_exam.id,
            enrollment=self.enrollment,
            attempt=confirmed_attempt,
            total_score=70,
            max_score=100,
            objective_score=70,
            submitted_at=now - timedelta(hours=1),
        )
        _legacy, pending = self._grade_objective_only()
        pending.submitted_at = now
        pending.save(update_fields=["submitted_at", "updated_at"])
        policy = ProgressPolicy.objects.get(lecture=self.lecture)
        policy.exam_aggregate_strategy = ProgressPolicy.ExamAggregateStrategy.LATEST
        policy.save(update_fields=["exam_aggregate_strategy", "updated_at"])

        _passed, aggregate_score, _all_not_submitted, meta = (
            SessionProgressCalculator._aggregate_exam_results(
                enrollment_id=self.enrollment.id,
                session=self.session,
                policy=policy,
            )
        )

        self.assertEqual(aggregate_score, 70.0)
        pending_row = next(
            row for row in meta["exams"] if row["exam_id"] == self.exam.id
        )
        self.assertIsNone(pending_row["score"])
        self.assertEqual(pending_row["grading_status"], "subjective_pending")

    def test_legacy_pending_exam_clinic_link_is_hidden_without_hiding_other_exam(self):
        self._grade_objective_only()
        pending_link = ClinicLink.objects.create(
            tenant=self.tenant,
            enrollment=self.enrollment,
            session=self.session,
            reason=ClinicLink.Reason.AUTO_FAILED,
            is_auto=True,
            source_type=None,
            source_id=None,
            meta={"exam_id": self.exam.id},
        )

        def session_score_row():
            request = self.factory.get(
                f"/results/admin/sessions/{self.session.id}/scores/"
            )
            request.tenant = self.tenant
            force_authenticate(request, user=self.staff)
            response = SessionScoresView.as_view()(
                request,
                session_id=self.session.id,
            )
            self.assertEqual(response.status_code, 200, response.data)
            return next(
                row
                for row in response.data["rows"]
                if row["enrollment_id"] == self.enrollment.id
            )

        pending_only_row = session_score_row()
        self.assertFalse(pending_only_row["clinic_required"])

        out = StringIO()
        call_command(
            "repair_assessment_state_drift",
            "--tenant",
            str(self.tenant.id),
            "--apply",
            "--json",
            stdout=out,
        )
        pending_link.refresh_from_db()
        self.assertIsNone(pending_link.resolved_at)
        self.assertEqual(
            json.loads(out.getvalue())["resolved_non_live_source_clinic_link_count"],
            0,
        )

        other_exam = Exam.objects.create(
            tenant=self.tenant,
            title="Other confirmed clinic source",
            exam_type=Exam.ExamType.REGULAR,
            grading_mode=Exam.GradingMode.CHOICE,
            pass_score=60,
            max_score=100,
        )
        other_exam.sessions.add(self.session)
        ExamEnrollment.objects.create(exam=other_exam, enrollment=self.enrollment)
        other_link = ClinicLink.objects.create(
            tenant=self.tenant,
            enrollment=self.enrollment,
            session=self.session,
            reason=ClinicLink.Reason.AUTO_FAILED,
            is_auto=True,
            source_type="exam",
            source_id=other_exam.id,
        )

        mixed_row = session_score_row()
        self.assertTrue(mixed_row["clinic_required"])
        pending_entry = next(
            entry for entry in mixed_row["exams"] if entry["exam_id"] == self.exam.id
        )
        other_entry = next(
            entry for entry in mixed_row["exams"] if entry["exam_id"] == other_exam.id
        )
        self.assertIsNone(pending_entry["clinic_link_id"])
        self.assertEqual(other_entry["clinic_link_id"], other_link.id)

    def test_representative_pending_retake_suppresses_initial_pass_achievement(self):
        first_attempt = ExamAttempt.objects.create(
            exam=self.exam,
            enrollment=self.enrollment,
            submission_id=0,
            attempt_index=1,
            is_representative=False,
            status="done",
            meta={
                "initial_snapshot": {
                    "total_score": 100,
                    "max_score": 100,
                    "source": "test",
                },
                "total_score": 100,
                "max_score": 100,
            },
        )
        pending_attempt = ExamAttempt.objects.create(
            exam=self.exam,
            enrollment=self.enrollment,
            submission_id=self.submission.id,
            attempt_index=2,
            is_retake=True,
            is_representative=True,
            status="done",
            meta={"total_score": 80, "max_score": 100},
        )
        Result.objects.create(
            target_type="exam",
            target_id=self.exam.id,
            enrollment=self.enrollment,
            attempt=pending_attempt,
            total_score=80,
            max_score=100,
            objective_score=80,
        )
        ExamResult.objects.create(
            submission=self.submission,
            exam=self.exam,
            total_score=80,
            max_score=100,
            objective_score=80,
            subjective_score=0,
            status=ExamResult.Status.DRAFT,
        )

        achievement = compute_exam_achievement_bulk(
            items=[{
                "enrollment_id": self.enrollment.id,
                "exam_id": self.exam.id,
                "total_score": 100,
                "pass_score": 90,
                "attempt_id": pending_attempt.id,
                "session_id": self.session.id,
            }],
            tenant=self.tenant,
        )[(self.enrollment.id, self.exam.id)]

        self.assertIsNone(achievement["is_pass"])
        self.assertIsNone(achievement["final_pass"])
        self.assertIsNone(achievement["achievement"])
        self.assertTrue(achievement["is_provisional"])

        request = self.factory.get(
            f"/results/admin/exams/{self.exam.id}/results/"
        )
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)
        response = AdminExamResultsView.as_view()(request, exam_id=self.exam.id)

        self.assertEqual(response.status_code, 200, response.data)
        row = response.data["results"][0]
        self.assertEqual(row["exam_score"], 100.0)
        self.assertEqual(row["grading_status"], "subjective_pending")
        self.assertIsNone(row["passed"])
        self.assertIsNone(row["final_pass"])
        self.assertIsNone(row["achievement"])
        self.assertTrue(row["is_provisional"])
        self.assertEqual(first_attempt.meta["initial_snapshot"]["total_score"], 100)

        detail_request = self.factory.get(
            f"/results/admin/exams/{self.exam.id}/enrollments/{self.enrollment.id}/"
        )
        detail_request.tenant = self.tenant
        force_authenticate(detail_request, user=self.staff)
        detail_response = AdminExamResultDetailView.as_view()(
            detail_request,
            exam_id=self.exam.id,
            enrollment_id=self.enrollment.id,
        )

        self.assertEqual(detail_response.status_code, 200, detail_response.data)
        self.assertEqual(
            detail_response.data["grading_status"],
            "subjective_pending",
        )
        self.assertEqual(float(detail_response.data["total_score"]), 100.0)
        self.assertIsNone(detail_response.data["passed"])
        self.assertIsNone(detail_response.data["final_pass"])
        self.assertIsNone(detail_response.data["achievement"])
        self.assertFalse(detail_response.data["remediated"])
        self.assertIsNone(detail_response.data["clinic_retake"])
        self.assertTrue(detail_response.data["is_provisional"])

        def report():
            request = self.factory.get(f"/results/admin/exams/{self.exam.id}/analysis-insights/")
            request.tenant = self.tenant
            force_authenticate(request, user=self.staff)
            response = AdminExamAnalysisInsightsView.as_view()(request, exam_id=self.exam.id)
            self.assertEqual(response.status_code, 200, response.data)
            return response.data

        self.assertEqual(report()["scored_count"], 1)
        self.assertEqual(report()["recommended_cutoff"], 100)
        workbook = load_workbook(BytesIO(build_exam_analysis_export(exam=self.exam, tenant=self.tenant)))
        ranked = workbook["학생별 등수"]
        self.assertEqual((ranked["A6"].value, ranked["E6"].value, ranked["K6"].value), (1, 100, "완료"))

        # A worker still processing the first attempt must not enter analysis.
        first_attempt.status = "grading"
        first_attempt.save(update_fields=["status"])
        self.assertEqual(report()["scored_count"], 0)
        self.assertIsNone(report()["recommended_cutoff"])

    def test_admin_list_and_detail_keep_pending_score_out_of_rank_and_clinic(self):
        self._grade_objective_only()
        request = self.factory.get(f"/results/admin/exams/{self.exam.id}/analysis-insights/")
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)
        analysis = AdminExamAnalysisInsightsView.as_view()(request, exam_id=self.exam.id)
        self.assertEqual(analysis.status_code, 200, analysis.data)
        self.assertEqual(analysis.data["scored_count"], 0)
        self.assertIsNone(analysis.data["recommended_cutoff"])

        ClinicLink.objects.create(
            tenant=self.tenant,
            enrollment=self.enrollment,
            session=self.session,
            reason=ClinicLink.Reason.AUTO_FAILED,
            is_auto=True,
            source_type="exam",
            source_id=self.exam.id,
        )

        list_request = self.factory.get(
            f"/results/admin/exams/{self.exam.id}/results/"
        )
        list_request.tenant = self.tenant
        force_authenticate(list_request, user=self.staff)
        list_response = AdminExamResultsView.as_view()(
            list_request,
            exam_id=self.exam.id,
        )

        self.assertEqual(list_response.status_code, 200, list_response.data)
        list_row = list_response.data["results"][0]
        self.assertEqual(list_row["grading_status"], "subjective_pending")
        self.assertTrue(list_row["is_provisional"])
        self.assertEqual(list_row["result_status"], "PARTIAL")
        self.assertEqual(float(list_row["exam_score"]), 80.0)
        self.assertEqual(float(list_row["final_score"]), 80.0)
        self.assertIsNone(list_row["passed"])
        self.assertIsNone(list_row["rank"])
        self.assertIsNone(list_row["ranking_score"])
        self.assertFalse(list_row["clinic_required"])
        self.assertIsNone(list_row["correction_status"])
        self.assertFalse(list_row["name_highlight_clinic_target"])

        detail_request = self.factory.get(
            f"/results/admin/exams/{self.exam.id}/enrollments/{self.enrollment.id}/"
        )
        detail_request.tenant = self.tenant
        force_authenticate(detail_request, user=self.staff)
        detail_response = AdminExamResultDetailView.as_view()(
            detail_request,
            exam_id=self.exam.id,
            enrollment_id=self.enrollment.id,
        )

        self.assertEqual(detail_response.status_code, 200, detail_response.data)
        self.assertEqual(
            detail_response.data["grading_status"],
            "subjective_pending",
        )
        self.assertTrue(detail_response.data["is_provisional"])
        self.assertEqual(float(detail_response.data["total_score"]), 80.0)
        self.assertIsNone(detail_response.data["passed"])
        self.assertFalse(detail_response.data["clinic_required"])

    def test_subjective_completion_finalizes_once_and_enables_projections(self):
        legacy, canonical = self._grade_objective_only()
        attempt = canonical.attempt
        ResultFact.objects.create(
            target_type="exam",
            target_id=self.exam.id,
            enrollment=self.enrollment,
            submission_id=self.submission.id,
            attempt_id=attempt.id,
            question_id=0,
            answer="",
            is_correct=True,
            score=20,
            max_score=20,
            source="manual_subjective",
            meta={"manual_subjective": True, "subjective_score": 20},
        )
        canonical.total_score = 100
        canonical.save(update_fields=["total_score", "updated_at"])

        from apps.domains.results.services.omr_subjective_completion import (
            finalize_omr_result_if_ready,
        )

        first = finalize_omr_result_if_ready(result_id=canonical.id)
        legacy.refresh_from_db()
        first_finalized_at = legacy.finalized_at
        second = finalize_omr_result_if_ready(result_id=canonical.id)
        legacy.refresh_from_db()

        self.assertTrue(first.projection_ready)
        self.assertTrue(first.transitioned)
        self.assertTrue(second.projection_ready)
        self.assertFalse(second.transitioned)
        self.assertEqual(legacy.status, ExamResult.Status.FINAL)
        self.assertEqual(legacy.finalized_at, first_finalized_at)
        self.assertEqual(float(legacy.objective_score), 80.0)
        self.assertEqual(float(legacy.subjective_score), 20.0)
        self.assertEqual(float(legacy.total_score), 100.0)

        request = SimpleNamespace(tenant=self.tenant, user=self.student.user)
        with patch(
            "apps.domains.results.services.student_result_service.get_request_student",
            return_value=self.student,
        ):
            payload = get_my_exam_result_data(request, self.exam.id, tenant=self.tenant)
        rankings = compute_exam_rankings(
            exam_id=self.exam.id,
            tenant=self.tenant,
            lecture_ids={self.lecture.id},
        )
        self.assertTrue(payload["student_results_published"])
        self.assertEqual(float(payload["total_score"]), 100.0)
        self.assertEqual(rankings[self.enrollment.id]["ranking_score"], 100.0)

    def test_subjective_score_endpoint_finalizes_pending_omr_and_dispatches_once(self):
        self.assertEqual(self._work_grading(), [])
        legacy, canonical = self._grade_objective_only()
        self.assertEqual(len(self._work_grading()), 1)
        ScoreEditDraft.objects.create(
            tenant=self.tenant,
            session=self.session,
            editor_user=self.staff,
            client_id="mixed-omr-browser",
            payload={"client_id": "mixed-omr-browser", "changes": []},
        )
        request = self.factory.patch(
            "/results/admin/exams/subjective/",
            {"score": 20},
            format="json",
            HTTP_X_SCORE_EDITOR_CLIENT="mixed-omr-browser",
            HTTP_X_SCORE_SESSION_ID=str(self.session.id),
        )
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)

        with patch(
            "apps.domains.results.views.admin_exam_subjective_score_view.dispatch_progress_pipeline"
        ) as dispatch, self.captureOnCommitCallbacks(execute=True):
            response = AdminExamSubjectiveScoreView.as_view()(
                request,
                exam_id=self.exam.id,
                enrollment_id=self.enrollment.id,
            )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["ok"])
        self.assertTrue(response.data["saved"])
        self.assertTrue(response.data["projection_ready"])
        self.assertIsNone(response.data["grading_status"])
        legacy.refresh_from_db()
        canonical.refresh_from_db()
        self.assertEqual(legacy.status, ExamResult.Status.FINAL)
        self.assertEqual(float(legacy.total_score), 100.0)
        self.assertEqual(float(canonical.total_score), 100.0)
        dispatch.assert_called_once_with(submission_id=self.submission.id)
        self.assertEqual(self._work_grading(), [])

    def test_objective_quick_edit_saves_but_does_not_claim_final_success(self):
        legacy, _canonical = self._grade_objective_only()
        ScoreEditDraft.objects.create(
            tenant=self.tenant,
            session=self.session,
            editor_user=self.staff,
            client_id="mixed-omr-browser",
            payload={"client_id": "mixed-omr-browser", "changes": []},
        )
        request = self.factory.patch(
            "/results/admin/exams/objective/",
            {"score": 75},
            format="json",
            HTTP_X_SCORE_EDITOR_CLIENT="mixed-omr-browser",
            HTTP_X_SCORE_SESSION_ID=str(self.session.id),
        )
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)

        with patch(
            "apps.domains.results.views.admin_exam_objective_score_view.dispatch_progress_pipeline"
        ) as dispatch, self.captureOnCommitCallbacks(execute=True):
            response = AdminExamObjectiveScoreView.as_view()(
                request,
                exam_id=self.exam.id,
                enrollment_id=self.enrollment.id,
            )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["ok"])
        self.assertTrue(response.data["saved"])
        self.assertFalse(response.data["projection_ready"])
        self.assertEqual(response.data["grading_status"], "subjective_pending")
        legacy.refresh_from_db()
        self.assertEqual(legacy.status, ExamResult.Status.DRAFT)
        dispatch.assert_not_called()

    def test_total_quick_edit_is_explicit_complete_score_and_finalizes(self):
        legacy, _canonical = self._grade_objective_only()
        ScoreEditDraft.objects.create(
            tenant=self.tenant,
            session=self.session,
            editor_user=self.staff,
            client_id="mixed-omr-browser",
            payload={"client_id": "mixed-omr-browser", "changes": []},
        )
        request = self.factory.patch(
            "/results/admin/exams/score/",
            {"score": 95, "max_score": 100},
            format="json",
            HTTP_X_SCORE_EDITOR_CLIENT="mixed-omr-browser",
            HTTP_X_SCORE_SESSION_ID=str(self.session.id),
        )
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)

        with patch(
            "apps.domains.results.views.admin_exam_total_score_view.dispatch_progress_pipeline"
        ) as dispatch:
            response = AdminExamTotalScoreView.as_view()(
                request,
                exam_id=self.exam.id,
                enrollment_id=self.enrollment.id,
            )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["ok"])
        self.assertTrue(response.data["saved"])
        self.assertTrue(response.data["projection_ready"])
        self.assertIsNone(response.data["grading_status"])
        legacy.refresh_from_db()
        self.assertEqual(legacy.status, ExamResult.Status.FINAL)
        self.assertEqual(float(legacy.total_score), 95.0)
        self.assertEqual(float(legacy.subjective_score), 15.0)
        dispatch.assert_called_once_with(submission_id=self.submission.id)

    def test_latest_total_override_survives_repeated_same_submission_regrades(self):
        _legacy, canonical = self._grade_objective_only()
        for total_score in (95, 0):
            self._patch_aggregate_score(total_score, view=AdminExamTotalScoreView)
            override = ResultFact.objects.filter(
                attempt_id=canonical.attempt_id, source="manual_total",
            ).latest("id")
            for answer, objective_score in (("1", 80), ("2", 0), ("1", 80)):
                with self.subTest(total_score=total_score, answer=answer):
                    SubmissionAnswer.objects.filter(
                        submission=self.submission, exam_question_id=self.choice.id,
                    ).update(answer=answer)
                    Submission.objects.filter(pk=self.submission.pk).update(
                        status=Submission.Status.ANSWERS_READY,
                    )
                    regraded = grade_submission(self.submission.id, force_regrade=True)
                    canonical.refresh_from_db()
                    regraded.refresh_from_db()
                    self.assertEqual(regraded.status, ExamResult.Status.FINAL)
                    self.assertEqual(float(canonical.total_score), total_score)
                    self.assertEqual(float(regraded.total_score), total_score)
                    self.assertEqual(float(canonical.objective_score), objective_score)
                    self.assertEqual(float(regraded.objective_score), objective_score)
                    self.assertEqual(
                        float(regraded.subjective_score), max(0, total_score - objective_score),
                    )
                    state = omr_subjective_completion_states([canonical])[canonical.id]
                    self.assertTrue(state.aggregate_score_recorded)
                    self.assertTrue(state.projection_ready)
                    override.refresh_from_db()
                    self.assertEqual(float(override.score), total_score)
                    self.assertFalse(ResultItem.objects.filter(
                        result=canonical, question=self.essay,
                    ).exists())

    def _mark_not_submitted(self):
        self._acquire_score_lease()
        request = self.factory.patch(
            "/results/admin/exams/total/",
            {"meta_status": "NOT_SUBMITTED"},
            format="json",
            HTTP_X_SCORE_EDITOR_CLIENT="mixed-omr-browser",
            HTTP_X_SCORE_SESSION_ID=str(self.session.id),
        )
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)
        response = AdminExamTotalScoreView.as_view()(
            request, exam_id=self.exam.id, enrollment_id=self.enrollment.id,
        )
        self.assertEqual(response.status_code, 200, response.data)

    def _exam_grading_snapshot(self, canonical):
        return {
            "result": Result.objects.filter(pk=canonical.pk).values().get(),
            "items": list(ResultItem.objects.filter(result=canonical).order_by("id").values()),
            "facts": list(ResultFact.objects.filter(
                target_type="exam", target_id=self.exam.id, enrollment=self.enrollment,
            ).order_by("id").values()),
            "attempts": list(ExamAttempt.objects.filter(
                exam=self.exam, enrollment=self.enrollment,
            ).order_by("id").values()),
            "legacy": list(ExamResult.objects.filter(
                exam=self.exam, submission__enrollment=self.enrollment,
            ).order_by("id").values()),
            "progress": list(SessionProgress.objects.filter(
                enrollment=self.enrollment,
            ).order_by("id").values()),
            "clinic": list(ClinicLink.objects.filter(
                enrollment=self.enrollment,
            ).order_by("id").values()),
        }

    def test_not_submitted_invalidates_total_override_until_explicit_total_resume(self):
        _legacy, canonical = self._grade_objective_only()
        self._patch_aggregate_score(95, view=AdminExamTotalScoreView)
        override = ResultFact.objects.filter(
            attempt_id=canonical.attempt_id, source="manual_total",
        ).latest("id")
        self._mark_not_submitted()
        canonical.refresh_from_db()
        attempt = ExamAttempt.objects.get(pk=canonical.attempt_id)
        absence = ResultFact.objects.filter(
            attempt=attempt, source="manual_not_submitted",
        ).latest("id")
        self.assertGreater(absence.id, override.id)
        self.assertEqual(attempt.meta["status"], "NOT_SUBMITTED")
        self.assertEqual(float(canonical.total_score), 0)
        self.assertFalse(ResultItem.objects.filter(result=canonical).exists())
        self.assertIsNone(explicit_manual_total_score_for_result(
            result=canonical,
            attempt=attempt,
            score_shape=SimpleNamespace(question_kind_by_id={
                self.choice.id: "choice", self.essay.id: "essay",
            }),
        ))
        override.refresh_from_db()
        self.assertEqual(float(override.score), 95)

        # Exercise the ordinary grading entry before the explicit resume.
        # Repeated delivery must retain scores, items, audit and projections.
        absent_snapshot = self._exam_grading_snapshot(canonical)
        for _ in range(2):
            retained = grade_submission(self.submission.id, force_regrade=True)
            self.assertEqual(retained.pk, _legacy.pk)
            self.assertEqual(self._exam_grading_snapshot(canonical), absent_snapshot)
            canonical.refresh_from_db()
            attempt.refresh_from_db()
            self.assertEqual(float(canonical.total_score), 0)
            self.assertEqual(float(canonical.objective_score), 0)
            self.assertEqual(attempt.meta["status"], "NOT_SUBMITTED")
            self.assertFalse(ResultItem.objects.filter(result=canonical).exists())

        # A late callback may already have advanced to ANSWERS_READY. It must
        # finish its normal lifecycle without resurrecting the cancelled score.
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.Status.ANSWERS_READY,
        )
        grade_submission(self.submission.id, force_regrade=True)
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, Submission.Status.DONE)
        self.assertEqual(self._exam_grading_snapshot(canonical), absent_snapshot)

        # A teacher's new score explicitly resumes grading; automatic regrading
        # must preserve that new input, not the cancelled 95-point total.
        self._patch_aggregate_score(70, view=AdminExamTotalScoreView)
        attempt.refresh_from_db()
        self.assertNotEqual(attempt.meta.get("status"), "NOT_SUBMITTED")
        for _ in range(2):
            Submission.objects.filter(pk=self.submission.pk).update(
                status=Submission.Status.ANSWERS_READY,
            )
            regraded = grade_submission(self.submission.id, force_regrade=True)
            canonical.refresh_from_db()
            self.assertEqual(canonical.attempt_id, attempt.id)
            self.assertEqual(float(canonical.total_score), 70)
            self.assertEqual(float(regraded.total_score), 70)
            self.assertEqual(regraded.status, ExamResult.Status.FINAL)
        absence.refresh_from_db()
        self.assertEqual(absence.meta["status"], "NOT_SUBMITTED")

    def test_direct_sync_preserves_not_submitted_result_without_writes(self):
        _legacy, canonical = self._grade_objective_only()
        self._patch_aggregate_score(95, view=AdminExamTotalScoreView)
        self._mark_not_submitted()
        canonical.refresh_from_db()
        absent_snapshot = self._exam_grading_snapshot(canonical)

        for _ in range(2):
            synced = sync_result_from_exam_submission(self.submission.id)
            self.assertEqual(synced.pk, canonical.pk)
            self.assertEqual(self._exam_grading_snapshot(canonical), absent_snapshot)
            self.assertEqual(float(synced.total_score), 0)
            self.assertEqual(float(synced.objective_score), 0)
            self.assertEqual(synced.attempt.meta["status"], "NOT_SUBMITTED")
            self.assertFalse(ResultItem.objects.filter(result=synced).exists())

    def test_new_attempt_after_absence_survives_old_submission_regrade(self):
        _legacy, canonical = self._grade_objective_only()
        self._patch_aggregate_score(95, view=AdminExamTotalScoreView)
        self._mark_not_submitted()
        canonical.refresh_from_db()
        absent_attempt_id = canonical.attempt_id
        self.exam.allow_retake = True
        self.exam.max_attempts = 2
        self.exam.save(update_fields=["allow_retake", "max_attempts"])

        new_submission = self._new_omr_submission()
        new_legacy = grade_submission(new_submission.id)
        canonical.refresh_from_db()
        self.assertNotEqual(canonical.attempt_id, absent_attempt_id)
        self.assertEqual(float(canonical.total_score), 80)
        self.assertEqual(new_legacy.status, ExamResult.Status.DRAFT)
        self.assertNotEqual((canonical.attempt.meta or {}).get("status"), "NOT_SUBMITTED")
        self.assertTrue(ResultItem.objects.filter(result=canonical).exists())

        self._patch_aggregate_score(70, view=AdminExamTotalScoreView)
        current_snapshot = self._exam_grading_snapshot(canonical)
        grade_submission(self.submission.id, force_regrade=True)
        synced = sync_result_from_exam_submission(self.submission.id)
        self.assertEqual(synced.attempt_id, canonical.attempt_id)
        self.assertEqual(self._exam_grading_snapshot(canonical), current_snapshot)

        Submission.objects.filter(pk=new_submission.pk).update(
            status=Submission.Status.ANSWERS_READY,
        )
        regraded = grade_submission(new_submission.id, force_regrade=True)
        canonical.refresh_from_db()
        self.assertEqual(float(canonical.total_score), 70)
        self.assertEqual(float(regraded.total_score), 70)
        self.assertEqual(regraded.status, ExamResult.Status.FINAL)
        absent_attempt = ExamAttempt.objects.get(pk=absent_attempt_id)
        self.assertEqual(absent_attempt.meta["status"], "NOT_SUBMITTED")

    def test_attached_zero_placeholder_is_replaced_but_later_explicit_zero_survives(self):
        attempt = ExamAttempt.objects.create(
            exam=self.exam, enrollment=self.enrollment, submission_id=0,
            attempt_index=1, is_representative=True, status="done",
            meta={"initial_snapshot": {
                "source": "admin_manual_total", "total_score": 0, "max_score": 100,
            }},
        )
        canonical = Result.objects.create(
            target_type="exam", target_id=self.exam.id, enrollment=self.enrollment,
            attempt=attempt, total_score=0, objective_score=0, max_score=100,
        )
        ResultFact.objects.create(
            target_type="exam", target_id=self.exam.id, enrollment=self.enrollment,
            attempt=attempt, submission_id=self.submission.id, question_id=0,
            score=0, max_score=100, source="manual_total",
        )
        for _ in range(2):
            Submission.objects.filter(pk=self.submission.pk).update(
                status=Submission.Status.ANSWERS_READY,
            )
            regraded = grade_submission(self.submission.id, force_regrade=True)
            canonical.refresh_from_db()
            self.assertEqual(canonical.attempt_id, attempt.id)
            self.assertEqual(float(canonical.total_score), 80)
            regraded.refresh_from_db()
            self.assertEqual(regraded.status, ExamResult.Status.DRAFT)
            state = omr_subjective_completion_states([canonical])[canonical.id]
            self.assertFalse(state.aggregate_score_recorded)
            self.assertFalse(state.projection_ready)
        self._patch_aggregate_score(0, view=AdminExamTotalScoreView)
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.Status.ANSWERS_READY,
        )
        regraded = grade_submission(self.submission.id, force_regrade=True)
        canonical.refresh_from_db()
        self.assertEqual(regraded.status, ExamResult.Status.FINAL)
        self.assertEqual(float(canonical.total_score), 0)
        self.assertEqual(float(regraded.total_score), 0)
        state = omr_subjective_completion_states([canonical])[canonical.id]
        self.assertTrue(state.aggregate_score_recorded)
        self.assertTrue(state.projection_ready)

    def test_total_placeholder_completion_uses_strict_attachment_time_boundary(self):
        _legacy, canonical = self._grade_objective_only()
        self._patch_aggregate_score(0, view=AdminExamTotalScoreView)
        attempt = ExamAttempt.objects.get(pk=canonical.attempt_id)
        override = ResultFact.objects.filter(
            attempt=attempt, source="manual_total",
        ).latest("id")
        for offset, consumed in ((1, True), (0, False), (-1, False)):
            with self.subTest(attachment_offset_microseconds=offset):
                attempt.meta["manual_score_placeholder"] = {
                    "attached_submission_id": self.submission.id,
                    "attached_at": (
                        override.created_at + timedelta(microseconds=offset)
                    ).isoformat(),
                }
                attempt.save(update_fields=["meta", "updated_at"])
                total = explicit_manual_total_score_for_result(
                    result=canonical,
                    attempt=attempt,
                    score_shape=SimpleNamespace(question_kind_by_id={
                        self.choice.id: "choice", self.essay.id: "essay",
                    }),
                )
                self.assertEqual(total, None if consumed else 0)
                state = omr_subjective_completion_states([canonical])[canonical.id]
                self.assertEqual(state.aggregate_score_recorded, not consumed)
                self.assertEqual(state.projection_ready, not consumed)

    def test_latest_total_override_preserves_old_essay_item_without_using_its_score(self):
        _legacy, canonical = self._grade_objective_only()
        self._acquire_score_lease()
        response = self._patch_item_score(question=self.essay, score=5)
        self.assertEqual(response.status_code, 200, response.data)
        self._patch_aggregate_score(95, view=AdminExamTotalScoreView)
        regraded = self._regrade_with_wrong_objective()
        canonical.refresh_from_db()
        self.assertEqual(regraded.status, ExamResult.Status.FINAL)
        self.assertEqual(float(canonical.total_score), 95)
        self.assertEqual(float(regraded.total_score), 95)
        self.assertEqual(float(ResultItem.objects.get(
            result=canonical, question=self.essay,
        ).score), 5)

    def test_new_subjective_aggregate_supersedes_total_override_through_regrade(self):
        _legacy, canonical = self._grade_objective_only()
        self._patch_aggregate_score(95, view=AdminExamTotalScoreView)
        self._patch_aggregate_score(7)
        regraded = self._regrade_with_wrong_objective()
        canonical.refresh_from_db()
        self.assertEqual(regraded.status, ExamResult.Status.FINAL)
        self.assertEqual(float(canonical.total_score), 7)
        self.assertEqual(float(regraded.total_score), 7)

    def test_new_objective_item_does_not_resurrect_old_total_override_on_regrade(self):
        _legacy, canonical = self._grade_objective_only()
        self._acquire_score_lease()
        response = self._patch_item_score(question=self.essay, score=5)
        self.assertEqual(response.status_code, 200, response.data)
        self._patch_aggregate_score(95, view=AdminExamTotalScoreView)
        response = self._patch_item_score(question=self.choice, score=75)
        self.assertEqual(response.status_code, 200, response.data)
        canonical.refresh_from_db()
        self.assertEqual(float(canonical.total_score), 80)
        regraded = self._regrade_with_wrong_objective()
        canonical.refresh_from_db()
        self.assertEqual(regraded.status, ExamResult.Status.FINAL)
        self.assertEqual(float(canonical.total_score), 5)
        self.assertEqual(float(regraded.total_score), 5)

    def test_new_attempt_does_not_inherit_prior_total_override(self):
        self.exam.allow_retake = True
        self.exam.max_attempts = 2
        self.exam.save(update_fields=["allow_retake", "max_attempts", "updated_at"])
        _legacy, canonical = self._grade_objective_only()
        self._patch_aggregate_score(95, view=AdminExamTotalScoreView)
        prior_attempt_id = canonical.attempt_id
        second_submission = self._new_omr_submission()
        regraded = grade_submission(second_submission.id)
        canonical.refresh_from_db()
        self.assertNotEqual(canonical.attempt_id, prior_attempt_id)
        self.assertEqual(regraded.status, ExamResult.Status.DRAFT)
        self.assertEqual(float(canonical.total_score), 80)
        self.assertTrue(ResultFact.objects.filter(
            attempt_id=prior_attempt_id, source="manual_total", score=95,
        ).exists())

    def test_completed_subjective_score_survives_objective_regrade(self):
        legacy, canonical = self._grade_objective_only()
        ResultFact.objects.create(
            target_type="exam",
            target_id=self.exam.id,
            enrollment=self.enrollment,
            submission_id=self.submission.id,
            attempt_id=canonical.attempt_id,
            question_id=0,
            answer="",
            is_correct=True,
            score=20,
            max_score=20,
            source="manual_subjective",
            meta={"manual_subjective": True, "subjective_score": 20},
        )
        canonical.total_score = 100
        canonical.save(update_fields=["total_score", "updated_at"])
        from apps.domains.results.services.omr_subjective_completion import (
            finalize_omr_result_if_ready,
        )

        finalize_omr_result_if_ready(result_id=canonical.id)
        SubmissionAnswer.objects.filter(
            submission=self.submission,
            exam_question_id=self.choice.id,
        ).update(answer="2")
        self.submission.status = Submission.Status.ANSWERS_READY
        self.submission.save(update_fields=["status", "updated_at"])

        with patch(
            "apps.domains.results.services.grading_service.dispatch_progress_pipeline"
        ) as dispatch:
            regraded = grade_submission(self.submission.id, force_regrade=True)

        canonical.refresh_from_db()
        self.assertEqual(regraded.status, ExamResult.Status.FINAL)
        self.assertEqual(float(regraded.objective_score), 0.0)
        self.assertEqual(float(regraded.subjective_score), 20.0)
        self.assertEqual(float(regraded.total_score), 20.0)
        self.assertEqual(float(canonical.objective_score), 0.0)
        self.assertEqual(float(canonical.total_score), 20.0)
        dispatch.assert_called_once_with(submission_id=self.submission.id)

    def _acquire_score_lease(self):
        ScoreEditDraft.objects.update_or_create(
            tenant=self.tenant,
            session=self.session,
            defaults={
                "editor_user": self.staff,
                "client_id": "mixed-omr-browser",
                "payload": {"client_id": "mixed-omr-browser", "changes": []},
            },
        )

    def _patch_aggregate_score(self, score, *, view=AdminExamSubjectiveScoreView):
        self._acquire_score_lease()
        request = self.factory.patch(
            "/results/admin/exams/subjective/",
            {"score": score},
            format="json",
            HTTP_X_SCORE_EDITOR_CLIENT="mixed-omr-browser",
            HTTP_X_SCORE_SESSION_ID=str(self.session.id),
        )
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)
        response = view.as_view()(
            request, exam_id=self.exam.id, enrollment_id=self.enrollment.id,
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["projection_ready"], response.data)
        return response

    def _regrade_with_wrong_objective(self):
        SubmissionAnswer.objects.filter(
            submission=self.submission, exam_question_id=self.choice.id,
        ).update(answer="2")
        Submission.objects.filter(pk=self.submission.pk).update(
            status=Submission.Status.ANSWERS_READY,
        )
        return grade_submission(self.submission.id, force_regrade=True)

    def _publish_grid_score(self, score):
        # Release this test client's quick-entry lease before using the grid.
        ScoreEditDraft.objects.filter(
            tenant=self.tenant, session=self.session, editor_user=self.staff,
        ).delete()
        sheet = build_manual_grading_sheet(exam=self.exam, tenant=self.tenant)
        row = next(
            row for row in sheet["rows"]
            if row["enrollment_id"] == self.enrollment.id
        )
        plan = plan_manual_grading(
            exam=self.exam,
            tenant=self.tenant,
            payload={"rows": [{
                "enrollment_id": self.enrollment.id,
                "expected_version": row["expected_version"],
                "attendance": "present",
                "cells": {str(self.essay.id): {"score": score}},
            }]},
        )
        self.assertTrue(plan.can_apply, plan.errors)
        return apply_manual_grading(plan=plan, user_id=self.staff.id)

    def test_latest_aggregate_replaces_old_item_through_objective_edit_and_regrade(self):
        _legacy, canonical = self._grade_objective_only()
        for subjective_score in (18, 0):
            with self.subTest(subjective_score=subjective_score):
                self._acquire_score_lease()
                response = self._patch_item_score(question=self.essay, score=5)
                self.assertEqual(response.status_code, 200, response.data)
                self._patch_aggregate_score(subjective_score)
                aggregate = ResultFact.objects.filter(
                    attempt_id=canonical.attempt_id, source="manual_subjective",
                ).latest("id")

                response = self._patch_item_score(question=self.choice, score=75)
                self.assertEqual(response.status_code, 200, response.data)
                canonical.refresh_from_db()
                self.assertEqual(float(canonical.total_score), 75 + subjective_score)
                regraded = self._regrade_with_wrong_objective()
                canonical.refresh_from_db()
                self.assertEqual(regraded.status, ExamResult.Status.FINAL)
                self.assertEqual(float(regraded.subjective_score), subjective_score)
                self.assertEqual(float(canonical.total_score), subjective_score)
                self.assertEqual(
                    float(ResultItem.objects.get(result=canonical, question=self.essay).score), 5,
                )
                aggregate.refresh_from_db()
                self.assertEqual(float(aggregate.score), subjective_score)

    def test_latest_subjective_item_replaces_aggregate_through_regrade(self):
        _legacy, canonical = self._grade_objective_only()
        self._patch_aggregate_score(18)
        response = self._patch_item_score(question=self.essay, score=7)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["projection_ready"])
        canonical.refresh_from_db()
        self.assertEqual(float(canonical.total_score), 87)
        regraded = self._regrade_with_wrong_objective()
        canonical.refresh_from_db()
        self.assertEqual(regraded.status, ExamResult.Status.FINAL)
        self.assertEqual(float(regraded.subjective_score), 7)
        self.assertEqual(float(canonical.total_score), 7)
        self.assertTrue(ResultFact.objects.filter(
            attempt_id=canonical.attempt_id, source="manual_subjective", score=18,
        ).exists())

    def test_unchanged_grid_publish_replaces_aggregate_and_survives_regrade(self):
        self.exam.grading_mode = Exam.GradingMode.MIXED
        self.exam.manual_grading_method = Exam.ManualGradingMethod.SCORE
        self.exam.save(update_fields=["grading_mode", "manual_grading_method", "updated_at"])
        _legacy, canonical = self._grade_objective_only()
        self._publish_grid_score(6)
        self._patch_aggregate_score(19)
        aggregate_id = ResultFact.objects.filter(
            attempt_id=canonical.attempt_id, source="manual_subjective",
        ).latest("id").id
        self._publish_grid_score(6)
        canonical.refresh_from_db()
        self.assertEqual(float(canonical.total_score), 86)
        latest = ResultFact.objects.filter(attempt_id=canonical.attempt_id).latest("id")
        self.assertEqual(latest.source, "manual_grid")
        self.assertGreater(latest.id, aggregate_id)
        count = ResultFact.objects.filter(attempt_id=canonical.attempt_id).count()
        self._publish_grid_score(6)
        self.assertEqual(ResultFact.objects.filter(attempt_id=canonical.attempt_id).count(), count)
        regraded = self._regrade_with_wrong_objective()
        canonical.refresh_from_db()
        self.assertEqual(regraded.status, ExamResult.Status.FINAL)
        self.assertEqual(float(canonical.total_score), 6)
        self.assertEqual(float(regraded.subjective_score), 6)

    def test_partial_item_after_aggregate_retracts_final_until_all_essays_are_scored(self):
        self.essay.score = 10
        self.essay.save(update_fields=["score"])
        second_essay = ExamQuestion.objects.create(
            sheet=self.sheet, number=3, score=10,
            question_kind=ExamQuestion.QuestionKind.ESSAY,
        )
        legacy, canonical = self._grade_objective_only()
        self._patch_aggregate_score(20)
        with patch(
            "apps.domains.results.views.admin_exam_item_score_view.dispatch_progress_pipeline"
        ) as dispatch, self.captureOnCommitCallbacks(execute=True):
            response = self._patch_item_score(question=self.essay, score=7)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["saved"])
        self.assertFalse(response.data["projection_ready"])
        self.assertEqual(response.data["grading_status"], "subjective_pending")
        dispatch.assert_called_once_with(submission_id=self.submission.id)
        legacy.refresh_from_db()
        self.assertEqual(legacy.status, ExamResult.Status.DRAFT)
        self.assertIsNone(legacy.finalized_at)
        self.assertEqual(compute_exam_rankings(
            exam_id=self.exam.id, tenant=self.tenant, lecture_ids={self.lecture.id},
        ), {})
        regraded = self._regrade_with_wrong_objective()
        canonical.refresh_from_db()
        self.assertEqual(regraded.status, ExamResult.Status.DRAFT)
        self.assertEqual(float(canonical.total_score), 7)
        state = omr_subjective_completion_states([canonical])[canonical.id]
        self.assertFalse(state.aggregate_score_recorded)
        self.assertTrue(state.pending)
        self._acquire_score_lease()
        response = self._patch_item_score(question=second_essay, score=5)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["projection_ready"])
        legacy.refresh_from_db()
        self.assertEqual(legacy.status, ExamResult.Status.FINAL)
        self.assertEqual(float(legacy.total_score), 12)

    def test_subjective_item_after_total_override_survives_objective_regrade(self):
        _legacy, canonical = self._grade_objective_only()
        self._acquire_score_lease()
        response = self._patch_item_score(question=self.essay, score=5)
        self.assertEqual(response.status_code, 200, response.data)
        self._patch_aggregate_score(95, view=AdminExamTotalScoreView)
        response = self._patch_item_score(question=self.essay, score=7)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["projection_ready"])
        regraded = self._regrade_with_wrong_objective()
        canonical.refresh_from_db()
        self.assertEqual(regraded.status, ExamResult.Status.FINAL)
        self.assertEqual(float(canonical.total_score), 7)
        self.assertEqual(float(regraded.subjective_score), 7)
        self.assertTrue(ResultFact.objects.filter(
            attempt_id=canonical.attempt_id, source="manual_total", score=95,
        ).exists())

    def test_automatic_essay_and_mismatched_aggregate_are_not_manual_completion(self):
        legacy, canonical = self._grade_objective_only()
        ResultItem.objects.create(
            result=canonical, question=self.essay, score=20, max_score=20,
            source="omr", answer="", is_correct=True,
        )
        ResultFact.objects.create(
            target_type="exam", target_id=self.exam.id + 1,
            enrollment=self.enrollment, submission_id=self.submission.id,
            attempt_id=canonical.attempt_id, question_id=0, score=20, max_score=20,
            source="manual_subjective", answer="", is_correct=True,
        )
        decision = finalize_omr_result_if_ready(result_id=canonical.id)
        self.assertFalse(decision.projection_ready)
        self.assertEqual(decision.pending_reason, "subjective_pending")
        legacy.refresh_from_db()
        self.assertEqual(legacy.status, ExamResult.Status.DRAFT)
        regraded = self._regrade_with_wrong_objective()
        canonical.refresh_from_db()
        self.assertEqual(regraded.status, ExamResult.Status.DRAFT)
        self.assertEqual(float(canonical.total_score), 0)

    def _batch_for_submission(self, submission):
        batch = OmrUploadBatch.objects.create(
            tenant=self.tenant, created_by=self.staff, exam_id=self.exam.id,
            session_id=self.session.id, total_count=1,
        )
        OmrUploadBatchItem.objects.create(
            tenant=self.tenant, exam_id=self.exam.id, batch=batch, ordinal=1,
            submission=submission, admission_status=OmrUploadBatchItem.AdmissionStatus.RECEIVED,
        )
        return batch

    def _read_batch(self, batch=None, *, user=None, tenant=None):
        request = self.factory.get("/submissions/omr/batches/")
        request.tenant = tenant or self.tenant
        force_authenticate(request, user=user or self.staff)
        if batch:
            return OmrUploadBatchDetailView.as_view()(request, batch_id=batch.id)
        return OmrUploadBatchListView.as_view()(request)

    def test_batch_processing_completion_is_separate_from_subjective_completion(self):
        legacy, _canonical = self._grade_objective_only()
        batch = self._batch_for_submission(self.submission)
        with CaptureQueriesContext(connection) as queries:
            pending = self._read_batch(batch)
        self.assertEqual(pending.status_code, 200, pending.data)
        self.assertTrue(pending.data["terminal"])
        self.assertEqual(pending.data["overall_status"], "completed")
        self.assertEqual(pending.data["counts"]["completed"], 1)
        self.assertFalse(pending.data["grading_complete"])
        self.assertEqual(pending.data["grading_status"], "subjective_pending")
        self.assertEqual(pending.data["subjective_pending_ordinals"], [1])
        self.assertEqual(pending.data["grading_counts"]["subjective_pending"], 1)
        self.assertFalse(any(
            query["sql"].lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}
            for query in queries
        ))
        request = self.factory.post("/submissions/omr/batches/claim/", {}, format="json")
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)
        claimed = OmrUploadBatchCompletionClaimView.as_view()(request, batch_id=batch.id)
        self.assertEqual(claimed.status_code, 200, claimed.data)
        batch.refresh_from_db()
        self.assertIsNotNone(batch.completion_notice_claimed_at)

        self._patch_aggregate_score(0)
        completed = self._read_batch(batch)
        self.assertEqual(completed.status_code, 200, completed.data)
        self.assertTrue(completed.data["grading_complete"])
        self.assertEqual(completed.data["grading_status"], "completed")
        self.assertEqual(completed.data["grading_counts"]["completed"], 1)
        self.assertEqual(completed.data["subjective_pending_ordinals"], [])
        legacy.refresh_from_db()
        self.assertEqual(legacy.status, ExamResult.Status.FINAL)

    def test_batch_status_remains_owner_scoped_and_bulk_loaded(self):
        self._grade_objective_only()
        batch = self._batch_for_submission(self.submission)
        with CaptureQueriesContext(connection) as single_queries:
            single = self._read_batch()
        self.assertEqual(len(single.data), 1)
        missing_result = self._new_omr_submission()
        Submission.objects.filter(pk=missing_result.pk).update(status=Submission.Status.DONE)
        second = self._batch_for_submission(missing_result)
        with CaptureQueriesContext(connection) as multi_queries:
            multiple = self._read_batch()
        self.assertEqual(multiple.status_code, 200, multiple.data)
        self.assertEqual(len(multiple.data), 2)
        self.assertEqual(len(single_queries), len(multi_queries))
        missing = next(row for row in multiple.data if row["id"] == str(second.id))
        self.assertFalse(missing["grading_complete"])
        self.assertEqual(missing["grading_counts"]["grading_pending"], 1)
        other = User.objects.create_user(
            username="other-omr-owner", tenant=self.tenant, is_staff=True,
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=other, role="admin")
        self.assertEqual(self._read_batch(user=other).data, [])
        self.assertEqual(self._read_batch(batch, user=other).status_code, 404)
        foreign = Tenant.objects.create(code="foreign-batch", name="Foreign batch")
        self.assertEqual(self._read_batch(batch, tenant=foreign).status_code, 403)
        self.assertEqual(self._read_batch(batch, user=self.student.user).status_code, 403)

    def test_batch_manual_review_and_wrong_exam_never_report_grading_complete(self):
        legacy, _canonical = self._grade_objective_only()
        self._patch_aggregate_score(20)
        batch = self._batch_for_submission(self.submission)
        Submission.objects.filter(pk=self.submission.pk).update(
            meta={"manual_review": {"required": True}},
        )
        response = self._read_batch(batch)
        self.assertFalse(response.data["grading_complete"])
        self.assertEqual(response.data["grading_counts"]["manual_review_required"], 1)
        Submission.objects.filter(pk=self.submission.pk).update(meta={})
        other_exam = Exam.objects.create(
            tenant=self.tenant, title="Unrelated legacy result exam",
            exam_type=Exam.ExamType.REGULAR,
        )
        ExamResult.objects.filter(pk=legacy.pk).update(exam=other_exam)
        response = self._read_batch(batch)
        self.assertFalse(response.data["grading_complete"])
        self.assertEqual(response.data["grading_counts"]["grading_pending"], 1)
        ExamResult.objects.filter(pk=legacy.pk).update(exam=self.exam)
        batch.exam_id = self.exam.id + 1
        batch.save(update_fields=["exam_id", "updated_at"])
        response = self._read_batch(batch)
        self.assertFalse(response.data["grading_complete"])
        self.assertEqual(response.data["grading_counts"]["grading_pending"], 0)
        self.assertEqual(response.data["counts"]["completed"], 0)
        self.assertEqual(response.data["counts"]["failed"], 1)
        self.assertEqual(response.data["items"][0]["failure_code"], "invalid_submission_scope")
        self.assertIsNone(response.data["items"][0]["submission_id"])
        self.assertIsNone(response.data["items"][0]["submission_status"])

    def test_new_omr_attempt_does_not_reuse_prior_attempt_manual_essay_item(self):
        self.exam.allow_retake = True
        self.exam.max_attempts = 2
        self.exam.save(update_fields=["allow_retake", "max_attempts", "updated_at"])
        _legacy, canonical = self._grade_objective_only()
        canonical.items.filter(question=self.choice).update(include_in_wrong_note=True)
        ResultItem.objects.create(
            result=canonical,
            question=self.essay,
            answer="",
            is_correct=True,
            include_in_wrong_note=False,
            score=20,
            max_score=20,
            source="manual",
        )
        canonical.total_score = 100
        canonical.save(update_fields=["total_score", "updated_at"])
        prior_attempt_id = int(canonical.attempt_id)
        second_submission = self._new_omr_submission()

        second_legacy = grade_submission(second_submission.id)

        canonical.refresh_from_db()
        self.assertNotEqual(int(canonical.attempt_id), prior_attempt_id)
        self.assertEqual(second_legacy.status, ExamResult.Status.DRAFT)
        self.assertEqual(float(canonical.total_score), 80.0)
        self.assertFalse(canonical.items.get(question=self.choice).include_in_wrong_note)
        self.assertFalse(
            ResultItem.objects.filter(
                result=canonical,
                question=self.essay,
                source="manual",
            ).exists()
        )

    def test_each_required_essay_item_must_be_scored_before_finalization(self):
        self.choice.score = 60
        self.choice.save(update_fields=["score", "updated_at"])
        second_essay = ExamQuestion.objects.create(
            sheet=self.sheet,
            number=3,
            score=20,
            question_kind=ExamQuestion.QuestionKind.ESSAY,
        )
        self.sheet.total_questions = 3
        self.sheet.essay_count = 2
        self.sheet.save(update_fields=["total_questions", "essay_count", "updated_at"])
        answer_key = AnswerKey.objects.get(exam=self.exam)
        answer_key.answers = {
            str(self.choice.id): "1",
            str(self.essay.id): "해설참조",
            str(second_essay.id): "해설참조",
        }
        answer_key.save(update_fields=["answers", "updated_at"])
        legacy, _canonical = self._grade_objective_only()
        ScoreEditDraft.objects.create(
            tenant=self.tenant,
            session=self.session,
            editor_user=self.staff,
            client_id="mixed-omr-browser",
            payload={"client_id": "mixed-omr-browser", "changes": []},
        )

        with patch(
            "apps.domains.results.views.admin_exam_item_score_view.dispatch_progress_pipeline"
        ) as dispatch:
            first = self._patch_item_score(question=self.essay, score=20)
            legacy.refresh_from_db()
            self.assertEqual(first.status_code, 200, first.data)
            self.assertFalse(first.data["ok"])
            self.assertTrue(first.data["saved"])
            self.assertFalse(first.data["projection_ready"])
            self.assertEqual(first.data["grading_status"], "subjective_pending")
            self.assertEqual(legacy.status, ExamResult.Status.DRAFT)
            dispatch.assert_not_called()

            second = self._patch_item_score(question=second_essay, score=20)

        legacy.refresh_from_db()
        self.assertEqual(second.status_code, 200, second.data)
        self.assertTrue(second.data["ok"])
        self.assertTrue(second.data["saved"])
        self.assertTrue(second.data["projection_ready"])
        self.assertIsNone(second.data["grading_status"])
        self.assertEqual(legacy.status, ExamResult.Status.FINAL)
        self.assertEqual(float(legacy.total_score), 100.0)
        dispatch.assert_called_once_with(submission_id=self.submission.id)

    def test_mismatched_omr_tenant_scope_fails_closed(self):
        legacy, canonical = self._grade_objective_only()
        other_tenant = Tenant.objects.create(
            code="mixed-omr-other",
            name="Mixed OMR other tenant",
            is_active=True,
        )
        Submission.objects.filter(id=self.submission.id).update(tenant=other_tenant)
        ResultFact.objects.create(
            target_type="exam",
            target_id=self.exam.id,
            enrollment=self.enrollment,
            submission_id=self.submission.id,
            attempt_id=canonical.attempt_id,
            question_id=0,
            answer="",
            is_correct=True,
            score=20,
            max_score=20,
            source="manual_subjective",
        )

        from apps.domains.results.services.omr_subjective_completion import (
            finalize_omr_result_if_ready,
        )

        decision = finalize_omr_result_if_ready(result_id=canonical.id)

        legacy.refresh_from_db()
        self.assertFalse(decision.projection_ready)
        self.assertFalse(decision.transitioned)
        self.assertEqual(decision.pending_reason, "invalid_omr_scope")
        self.assertEqual(legacy.status, ExamResult.Status.DRAFT)

    def test_shared_exam_finalizes_each_lecture_enrollment_independently(self):
        second_lecture = Lecture.objects.create(
            tenant=self.tenant,
            title="Mixed OMR second lecture",
            name="Mixed OMR second lecture",
            subject="MATH",
        )
        second_session = Session.objects.create(
            lecture=second_lecture,
            order=1,
            title="Mixed OMR second session",
        )
        second_user = User.objects.create_user(
            username="mixed-omr-second-student",
            password="pw1234",
            tenant=self.tenant,
        )
        second_student = Student.objects.create(
            tenant=self.tenant,
            user=second_user,
            name="Mixed OMR second student",
            ps_number="MIXED-OMR-2",
            omr_code="87654322",
        )
        second_enrollment = Enrollment.objects.create(
            tenant=self.tenant,
            student=second_student,
            lecture=second_lecture,
            status="ACTIVE",
        )
        SessionEnrollment.objects.create(
            tenant=self.tenant,
            session=second_session,
            enrollment=second_enrollment,
        )
        self.exam.sessions.add(second_session)
        ExamEnrollment.objects.create(
            exam=self.exam,
            enrollment=second_enrollment,
        )
        second_submission = Submission.objects.create(
            tenant=self.tenant,
            user=self.staff,
            enrollment=second_enrollment,
            target_type=Submission.TargetType.EXAM,
            target_id=self.exam.id,
            source=Submission.Source.OMR_SCAN,
            status=Submission.Status.ANSWERS_READY,
            meta={"manual_review": {"required": False}},
        )
        SubmissionAnswer.objects.create(
            tenant=self.tenant,
            submission=second_submission,
            exam_question_id=self.choice.id,
            answer="1",
        )
        _first_legacy, first_result = self._grade_objective_only()
        second_legacy = grade_submission(second_submission.id)
        second_result = Result.objects.get(
            target_type="exam",
            target_id=self.exam.id,
            enrollment=second_enrollment,
        )
        ResultFact.objects.create(
            target_type="exam",
            target_id=self.exam.id,
            enrollment=self.enrollment,
            submission_id=self.submission.id,
            attempt_id=first_result.attempt_id,
            question_id=0,
            answer="",
            is_correct=True,
            score=20,
            max_score=20,
            source="manual_subjective",
        )
        first_result.total_score = 100
        first_result.save(update_fields=["total_score", "updated_at"])

        from apps.domains.results.services.omr_subjective_completion import (
            finalize_omr_result_if_ready,
        )

        finalize_omr_result_if_ready(result_id=first_result.id)
        rankings = compute_exam_rankings(
            exam_id=self.exam.id,
            tenant=self.tenant,
            lecture_ids={self.lecture.id, second_lecture.id},
        )

        second_legacy.refresh_from_db()
        self.assertEqual(second_legacy.status, ExamResult.Status.DRAFT)
        self.assertIn(self.enrollment.id, rankings)
        self.assertNotIn(second_enrollment.id, rankings)
        self.assertEqual(float(second_result.objective_score), 80.0)

    def test_pure_objective_omr_keeps_immediate_finalization(self):
        exam = Exam.objects.create(
            tenant=self.tenant,
            title="Pure objective OMR",
            exam_type=Exam.ExamType.REGULAR,
            pass_score=50,
            max_score=100,
            student_results_published=True,
        )
        exam.sessions.add(self.session)
        ExamEnrollment.objects.create(exam=exam, enrollment=self.enrollment)
        sheet = Sheet.objects.create(
            exam=exam,
            name="OBJECTIVE",
            total_questions=1,
            choice_count=1,
            essay_count=0,
        )
        question = ExamQuestion.objects.create(
            sheet=sheet,
            number=1,
            score=100,
            question_kind=ExamQuestion.QuestionKind.CHOICE,
        )
        AnswerKey.objects.create(exam=exam, answers={str(question.id): "1"})
        submission = Submission.objects.create(
            tenant=self.tenant,
            user=self.staff,
            enrollment=self.enrollment,
            target_type=Submission.TargetType.EXAM,
            target_id=exam.id,
            source=Submission.Source.OMR_SCAN,
            status=Submission.Status.ANSWERS_READY,
            meta={"manual_review": {"required": False}},
        )
        SubmissionAnswer.objects.create(
            tenant=self.tenant,
            submission=submission,
            exam_question_id=question.id,
            answer="1",
        )

        with patch(
            "apps.domains.results.services.grading_service.dispatch_progress_pipeline"
        ) as dispatch:
            legacy = grade_submission(submission.id)

        self.assertEqual(legacy.status, ExamResult.Status.FINAL)
        self.assertIsNotNone(legacy.finalized_at)
        self.assertEqual(float(legacy.total_score), 100.0)
        dispatch.assert_called_once_with(submission_id=submission.id)
