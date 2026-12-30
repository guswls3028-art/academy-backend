"""Full student grades reads stay bounded as published OMR/ONLINE history grows."""
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.renderers import JSONRenderer

from apps.domains.student_app.tests import test_grades_summary_homework as fixtures
from apps.support.omr.score_shape import get_exam_score_shape
from apps.support.omr.score_shape_batch import ExamScoringDetails, load_exam_scoring_details
from apps.support.results.admin_exam_result_detail_dependencies import get_answer_key_answers


AnswerKey = apps.get_model("exams", "AnswerKey")
ResultFact = apps.get_model("results", "ResultFact")


def _single_exam_details(exams):
    details = {}
    for exam in exams:
        shape = get_exam_score_shape(exam)
        details[exam.id] = ExamScoringDetails(
            shape=shape, answers=get_answer_key_answers(template_exam_id=shape.template_exam_id),
        )
    return details


class GradesSummaryQueryBudgetTests(TestCase):
    setUp = fixtures.MyGradesSummaryHomeworkTests.setUp
    _call = fixtures.MyGradesSummaryHomeworkTests._call
    _call_analytics = fixtures.MyGradesSummaryHomeworkTests._call_analytics
    _score_exam = fixtures.MyGradesSummaryHomeworkTests._score_exam

    def _add_exam(self, order, source):
        result = self._score_exam(title=f"History {order}", order=order, score=80, max_score=100)
        exam = self.Exam.objects.get(pk=result.target_id)
        exam.student_results_published = True
        exam.student_rank_published = True
        exam.save(update_fields=["student_results_published", "student_rank_published"])
        sheet = self.Sheet.objects.create(exam=exam, total_questions=5, choice_count=4, essay_count=1)
        questions = [self.ExamQuestion.objects.create(
            sheet=sheet, number=i, score=20, question_kind="choice" if i <= 4 else "essay",
        ) for i in range(1, 6)]
        AnswerKey.objects.create(exam=exam, answers={
            str(q.id): "1" if q.number <= 4 else "explanation" for q in questions
        })
        if source != "manual":
            submission = fixtures.Submission.objects.create(
                tenant=self.tenant, user=self.user, enrollment=self.enrollment,
                target_type="exam", target_id=exam.id, source=source, status="done",
            )
            result.attempt = self.ExamAttempt.objects.create(
                exam=exam, enrollment=self.enrollment, submission_id=submission.id,
                attempt_index=1, meta={"subjective_score": 20},
            )
            result.save(update_fields=["attempt"])
        for question in questions:
            self.ResultItem.objects.create(
                result=result, question=question, answer="1", is_correct=True,
                score=20, max_score=20, source="manual",
            )
        return exam, sheet, questions, result

    def _assert_history_budget(self, source):
        counts = []
        for order in range(1, 25):
            self._add_exam(order, source)
            if order not in (1, 12, 24):
                continue
            with CaptureQueriesContext(connection) as queries:
                response = self._call()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.data["exams"]), order)
            self.assertTrue(all(row["total_score"] == 80 for row in response.data["exams"]))
            counts.append(len(queries))
            with (
                patch(
                    "apps.support.student_app.results_summary.request_exam_scoring_details_loader",
                    return_value=_single_exam_details,
                ),
                patch(
                    "apps.domains.results.services.omr_subjective_completion.load_exam_scoring_details",
                    side_effect=_single_exam_details,
                ),
            ):
                original = self._call()
            self.assertEqual(response.data, original.data)
        self.assertLessEqual(max(counts), 69, counts)
        self.assertLessEqual(max(counts) - min(counts), 1, counts)

    def test_omr_history_query_budget_and_response_parity(self):
        self._assert_history_budget("omr_scan")

    def test_online_history_query_budget_and_response_parity(self):
        self._assert_history_budget("online")

    def test_manual_history_query_budget_and_response_parity(self):
        self._assert_history_budget("manual")

    def test_unpublished_omr_results_stay_out_of_scoring_work(self):
        published, _, _, published_result = self._add_exam(1, "omr_scan")
        hidden, _, _, hidden_result = self._add_exam(2, "omr_scan")
        self.Exam.objects.filter(pk=hidden.pk).update(student_results_published=False)

        from apps.support.results import student_grade_history

        original_pending = student_grade_history.pending_omr_result_ids_for_ids
        inspected_result_ids = []

        def record_pending_scope(result_ids, **kwargs):
            result_ids = tuple(result_ids)
            inspected_result_ids.extend(result_ids)
            return original_pending(result_ids, **kwargs)

        with patch.object(
            student_grade_history,
            "pending_omr_result_ids_for_ids",
            side_effect=record_pending_scope,
        ):
            response = self._call()
            self.assertEqual(response.status_code, 200)
            self.assertEqual([row["exam_id"] for row in response.data["exams"]], [published.pk])
            self.assertEqual(inspected_result_ids, [published_result.pk])

            inspected_result_ids.clear()
            self.Exam.objects.filter(pk=hidden.pk).update(student_results_published=True)
            refreshed = self._call()
            self.assertEqual(refreshed.status_code, 200)
            self.assertCountEqual(
                [row["exam_id"] for row in refreshed.data["exams"]], [published.pk, hidden.pk],
            )
            self.assertCountEqual(inspected_result_ids, [published_result.pk, hidden_result.pk])

    def test_analytics_skips_grade_board_queries_with_identical_response(self):
        from apps.support.results import enterprise_analytics
        from apps.support.student_app.results_summary import build_student_grades_summary

        self._add_exam(1, "manual")
        self._add_exam(2, "omr_scan")

        with patch.object(timezone, "now", return_value=timezone.now()):
            with (
                patch("apps.support.student_app.results_summary.student_exam_session_pairs",
                      side_effect=AssertionError("board roster")),
                CaptureQueriesContext(connection) as actual_queries,
            ):
                actual = self._call_analytics()
            with (
                patch.object(
                    enterprise_analytics,
                    "build_student_grades_summary",
                    side_effect=lambda **options: build_student_grades_summary(
                        **{**options, "include_grade_board_details": True},
                    ),
                ),
                CaptureQueriesContext(connection) as full_grade_board_queries,
            ):
                full_grade_board = self._call_analytics()

        self.assertEqual(actual.status_code, 200, actual.data)
        self.assertEqual(actual.data["summary"]["scored_exam_count"], 2)
        self.assertEqual(actual.data, full_grade_board.data)
        self.assertLessEqual(len(actual_queries) + 2, len(full_grade_board_queries))

    def test_home_rows_match_full_board_for_student_and_selected_parent(self):
        self._add_exam(1, "manual")
        homework = fixtures.Homework.objects.create(tenant=self.tenant, session=self.session, title="Home task")
        fixtures.HomeworkAssignment.objects.create(
            tenant=self.tenant, session=self.session, homework=homework, enrollment=self.enrollment,
        )
        fixtures.HomeworkScore.objects.create(
            homework=homework, session=self.session, enrollment=self.enrollment,
            score=0, max_score=100, passed=False,
        )
        parent_user = fixtures.User.objects.create_user(
            username="rows-parent", password="test", tenant=self.tenant,
        )
        fixtures.TenantMembership.ensure_active(tenant=self.tenant, user=parent_user, role="parent")
        parent = apps.get_model("parents", "Parent").objects.create(
            tenant=self.tenant, user=parent_user, name="Parent", phone="01099998888",
        )
        self.student.parent = parent
        self.student.save(update_fields=["parent", "updated_at"])

        def call(user, scope):
            request = self.factory.get("/api/v1/student/grades/", {"scope": scope},
                                       HTTP_X_STUDENT_ID=str(self.student.id))
            request.tenant = self.tenant
            fixtures.force_authenticate(request, user=user)
            return fixtures.MyGradesSummaryView.as_view()(request)

        from apps.support.student_app import results_summary
        for user in (self.user, parent_user):
            with self.subTest(role="student" if user == self.user else "parent"):
                with CaptureQueriesContext(connection) as full_queries:
                    full = call(user, "")
                self.assertEqual(full.status_code, 200)
                with (
                    patch.object(results_summary, "student_exam_session_pairs", side_effect=AssertionError("board roster")),
                    patch.object(results_summary, "student_session_totals", side_effect=AssertionError("board totals")),
                    patch.object(results_summary, "get_student_grade_report_layout", side_effect=AssertionError("board layout")),
                ):
                    with CaptureQueriesContext(connection) as rows_queries:
                        rows = call(user, "rows")
                self.assertEqual(rows.status_code, 200)
                self.assertEqual(rows.data, {key: full.data[key] for key in ("exams", "homeworks")})
                self.assertIn("learning_todo_eligible", rows.data["exams"][0])
                self.assertIn("learning_todo_eligible", rows.data["homeworks"][0])
                self.assertLess(len(rows_queries), len(full_queries))
                self.assertEqual(call(user, "unknown").data, full.data)
        analytics_rows = results_summary.build_student_grades_summary(
            tenant=self.tenant, student=self.student, include_grade_board_details=False,
        )
        self.assertNotIn("learning_todo_eligible", analytics_rows["exams"][0])

    def test_file_acceptance_and_lock_share_one_read_and_refresh_after_revocation(self):
        from apps.support.student_app.results_summary import build_student_grades_summary
        from apps.support.submissions.dependencies import homework_submission_is_teacher_reviewed

        homework = fixtures.Homework.objects.create(tenant=self.tenant, session=self.session, title="Files")
        scope = dict(tenant=self.tenant, session=self.session, homework=homework, enrollment=self.enrollment)
        fixtures.HomeworkAssignment.objects.create(**scope)
        Acceptance = apps.get_model("progress", "HomeworkFileAcceptance")
        decision = Acceptance.objects.create(**scope, fingerprint="a" * 64)
        table = connection.ops.quote_name(Acceptance._meta.db_table)
        for accepted in (True, False):
            if not accepted:
                decision.fingerprint = None
                decision.save(update_fields=["fingerprint"])
            with CaptureQueriesContext(connection) as queries:
                result = build_student_grades_summary(tenant=self.tenant, student=self.student)
            row, = result["homeworks"]
            self.assertIs(row["teacher_accepted"], accepted)
            self.assertIs(row["submission_media_locked"], accepted)
            self.assertIs(homework_submission_is_teacher_reviewed(
                tenant=self.tenant, enrollment_id=self.enrollment.pk, homework_id=homework.pk,
            ), accepted)
            self.assertEqual(sum(f"FROM {table}" in query["sql"] for query in queries), 1)

    def test_item_analysis_prefetch_preserves_response_and_avoids_deferred_queries(self):
        from apps.support.student_app import results_summary

        parent_user = fixtures.User.objects.create_user(username="item-parent", tenant=self.tenant)
        fixtures.TenantMembership.ensure_active(tenant=self.tenant, user=parent_user, role="parent")
        parent = apps.get_model("parents", "Parent").objects.create(
            tenant=self.tenant, user=parent_user, name="Parent", phone="01099998888",
        )
        self.student.parent = parent
        self.student.save(update_fields=["parent"])
        empty = self._score_exam(title="Legacy without items", order=99, score=65, max_score=100)
        counts = {}
        for order in range(1, 13):
            exam, sheet, questions, result = self._add_exam(order, "manual")
            if order == 1:
                result.total_score = 0
                result.save(update_fields=["total_score"])
                self.ResultItem.objects.filter(result=result).update(score=0, is_correct=False)
                zero_id = exam.pk
            elif order == 2:
                self.ResultItem.objects.filter(result=result, question=questions[-1]).update(
                    score=0, is_correct=False, include_in_wrong_note=True,
                )
                apps.get_model("progress", "AssessmentCorrection").objects.create(
                    tenant=self.tenant, session=exam.sessions.get(), enrollment=self.enrollment,
                    source_type="exam", source_id=exam.pk, completed=True,
                    source_fingerprint=fixtures._exam_correction_fingerprint(result),
                )
                completed_id = exam.pk
            elif order == 3:
                template = self.Exam.objects.create(tenant=self.tenant, title="Legacy template", exam_type="template")
                sheet.exam = template
                sheet.save(update_fields=["exam"])
                AnswerKey.objects.filter(exam=exam).update(exam=template)
                exam.template_exam = template
                exam.save(update_fields=["template_exam"])
                legacy_id = exam.pk
            if order not in (3, 12):
                continue
            for role, user in (("student", self.user), ("parent", parent_user)):
                for scope in ("", "rows"):
                    with self.subTest(history=order, role=role, scope=scope):
                        def call():
                            request = self.factory.get("/api/v1/student/grades/", {"scope": scope},
                                HTTP_X_STUDENT_ID=str(self.student.pk))
                            request.tenant = self.tenant
                            fixtures.force_authenticate(request, user=user)
                            return fixtures.MyGradesSummaryView.as_view()(request)

                        # Restore the original three-level prefetch for the control read.
                        with patch.object(results_summary, "Prefetch", create=True,
                                          return_value="items__question__sheet"), CaptureQueriesContext(connection) as before:
                            control = call()
                        with CaptureQueriesContext(connection) as after:
                            actual = call()
                        self.assertEqual(actual.status_code, 200)
                        self.assertEqual(JSONRenderer().render(actual.data), JSONRenderer().render(control.data))
                        self.assertEqual(len(before) - len(after), 2)
                        rows = {row["exam_id"]: row for row in actual.data["exams"]}
                        self.assertEqual(rows[zero_id]["total_score"], 0)
                        self.assertEqual(rows[zero_id]["wrong_question_numbers"], [1, 2, 3, 4, 5])
                        self.assertEqual(rows[completed_id]["correction_status"], "COMPLETED")
                        self.assertEqual(rows[legacy_id]["total_questions"], 5)
                        self.assertEqual(rows[empty.target_id]["total_questions"], 0)
                        if order == 3:
                            counts[(role, scope)] = len(after)
                        else:
                            self.assertEqual(len(after), counts[(role, scope)])

    def test_summary_limits_ranking_to_exams_with_published_comparison_fields(self):
        from apps.support.student_app import results_summary

        exam_ids = []
        for order, (rank, cohort_size) in enumerate(((False, False), (True, False), (False, True)), 1):
            exam, _, _, _ = self._add_exam(order, "manual")
            exam.student_rank_published = rank
            exam.student_cohort_size_published = cohort_size
            exam.save(update_fields=["student_rank_published", "student_cohort_size_published"])
            exam_ids.append(exam.id)

        original_ranking = results_summary.compute_exam_rankings_batch
        with patch.object(results_summary, "compute_exam_rankings_batch", wraps=original_ranking) as ranking:
            actual = self._call()
        self.assertEqual(actual.status_code, 200, actual.data)
        self.assertEqual(set(ranking.call_args.kwargs["exam_ids"]), set(exam_ids[1:]))

        with patch.object(
            results_summary,
            "compute_exam_rankings_batch",
            side_effect=lambda **kwargs: original_ranking(**{**kwargs, "exam_ids": exam_ids}),
        ):
            unfiltered = self._call()
        self.assertEqual(actual.data, unfiltered.data)

    def test_batch_matches_legacy_template_inference_adjustment_and_missing_sheet(self):
        exams = []
        for order in range(1, 6):
            exam, sheet, questions, result = self._add_exam(order, "manual")
            exams.append(exam)
            if order == 1:
                # A legacy template owns the sheet and key; an owned snapshot
                # below must still take precedence when both are present.
                template = self.Exam.objects.create(
                    tenant=self.tenant, title="Legacy", exam_type="template", max_score=100,
                )
                sheet.exam = template
                sheet.save(update_fields=["exam"])
                AnswerKey.objects.filter(exam=exam).update(exam=template)
                exam.template_exam = template
                exam.save(update_fields=["template_exam"])
            elif order == 2:
                exam.template_exam = exams[0].template_exam
                exam.save(update_fields=["template_exam"])
                AnswerKey.objects.filter(exam=exam).update(answers={
                    **{str(q.id): "1" if q.number <= 4 else "explanation" for q in questions},
                    "__score_adjustment__": {"objective": 2, "subjective": 3},
                })
            elif order == 3:
                sheet.choice_count = sheet.essay_count = 0
                sheet.save(update_fields=["choice_count", "essay_count"])
                self.ExamQuestion.objects.filter(sheet=sheet).update(question_kind=None)
            elif order == 4:
                sheet.delete()
            elif order == 5:
                AnswerKey.objects.filter(exam=exam).delete()
        self.assertEqual(load_exam_scoring_details(exams), _single_exam_details(exams))

    def test_zero_weight_evidence_is_batched_and_keeps_exam_question_pairs(self):
        exams = []
        counts = []
        for order in range(1, 25):
            exam, sheet, questions, result = self._add_exam(order, "manual")
            exams.append(exam)
            self.ExamQuestion.objects.filter(sheet=sheet).update(score=0)
            AnswerKey.objects.filter(exam=exam).update(answers={})
            self.ResultItem.objects.filter(result=result).update(score=0, max_score=0)
            result.total_score = result.objective_score = 0
            result.save(update_fields=["total_score", "objective_score"])
            if order % 5 == 1:
                self.ResultItem.objects.filter(result=result, question=questions[-1]).update(max_score=20)
            elif order % 5 in (2, 3):
                ResultFact.objects.create(
                    target_type="exam", target_id=exam.id, enrollment=self.enrollment,
                    submission_id=0, question_id=questions[-1].id if order % 5 == 2 else 0,
                    source="manual" if order % 5 == 2 else "manual_subjective", max_score=20,
                )
            elif order % 5 == 4:
                result.total_score = 20
                result.save(update_fields=["total_score"])
            if order in (1, 12, 24):
                with CaptureQueriesContext(connection) as queries:
                    actual = load_exam_scoring_details(exams)
                counts.append(len(queries))
                self.assertEqual(actual, _single_exam_details(exams))
                for index, details in enumerate(actual.values(), 1):
                    self.assertEqual(details.shape.subjective_max_score, 20 if index % 5 else 0)
        self.assertLessEqual(max(counts), 9, counts)
        self.assertLessEqual(max(counts) - min(counts), 1, counts)

    def test_foreign_question_evidence_does_not_complete_another_exam(self):
        exams = []
        for order in (1, 2):
            exam, sheet, questions, result = self._add_exam(order, "manual")
            exams.append(exam)
            self.ExamQuestion.objects.filter(sheet=sheet).update(score=0)
            AnswerKey.objects.filter(exam=exam).update(answers={})
            self.ResultItem.objects.filter(result=result).update(score=0, max_score=0)
            result.total_score = result.objective_score = 0
            result.save(update_fields=["total_score", "objective_score"])
        ResultFact.objects.create(
            target_type="exam", target_id=exams[0].id, enrollment=self.enrollment,
            submission_id=0, question_id=questions[-1].id, source="manual", max_score=20,
        )
        actual = load_exam_scoring_details(exams)
        self.assertEqual(actual, _single_exam_details(exams))
        self.assertTrue(all(details.shape.subjective_max_score == 0 for details in actual.values()))
