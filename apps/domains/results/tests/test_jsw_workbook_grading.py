"""Ordered workbook answers through the same entry points as ordinary exams."""
from unittest.mock import patch

from django.apps import apps
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import resolve
from rest_framework.test import force_authenticate

from apps.core.models import Program
from apps.domains.results.guards.grading_contract import GradingContractGuard
from apps.domains.results.models import ExamAttempt, Result, ResultFact, ResultItem, ScoreEditDraft
from apps.domains.results.services.sync_result_from_submission import sync_result_from_exam_submission
from apps.domains.results.tests import test_online_assessment_totals as fixtures


GRAMMAR = "is/are/has/have/was/had/were/do/did"
TOPICS = "water/earth/light"
KEYS = (
    "[순서] C-D-B",
    f"[어법·주제] {GRAMMAR}/{TOPICS}",
    "[빈칸] in time/colour|color/again",
    "4",
    "1|5",
)
ANSWERS = ("c → D → b", f"{GRAMMAR}/{TOPICS}", "IN   TIME / Color / again", "4", "5")
FORMATS = ["workbook:order:3", "workbook:grammar:12", "workbook:blank:3"]


@patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
class WorkbookGradingTests(TestCase):
    _submit_online = fixtures.OnlineAssessmentTotalsTests._submit_online

    def setUp(self):
        fixtures.OnlineAssessmentTotalsTests.setUp(self)
        self.tenant.code = "qa-jsw-workbook"
        self.tenant.save(update_fields=["code"])
        Program.objects.filter(tenant=self.tenant).update(feature_flags={"jsw_academy": True})
        self.answer_key.answers = self._by_question(KEYS)
        self.answer_key.save(update_fields=["answers"])
        self.student_path = f"/api/v1/student/exams/{self.exam.pk}/"
        self.exam_path = f"/api/v1/results/admin/exams/{self.exam.pk}/"
        self.entry_path = f"{self.exam_path}enrollments/{self.enrollment.pk}/"
        self.manual_path = f"{self.entry_path}manual-answers/"
        self.key_path = f"/api/v1/exams/answer-keys/{self.answer_key.pk}/"

    def _by_question(self, values):
        return {str(q.pk): value for q, value in zip(self.questions, values, strict=True)}

    def _request(self, path, *, user=None, data=None, method="post", status=200, **headers):
        request = (self.factory.get(path) if data is None else
                   getattr(self.factory, method)(path, data, format="json", **headers))
        request.tenant = self.tenant
        force_authenticate(request, user=user or self.staff)
        route = resolve(path)
        with (
            patch("apps.domains.results.services.grading_service.dispatch_progress_pipeline"),
            patch("apps.domains.results.services.manual_exam_answers.dispatch_progress_pipeline"),
            patch("apps.domains.results.views.admin_exam_item_score_view.dispatch_progress_pipeline"),
        ):
            response = route.func(request, **route.kwargs)
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def _assert_grade(self, result, answers, correct):
        result.refresh_from_db()
        score = sum(correct) * 20
        self.assertEqual((result.total_score, result.objective_score, result.max_score), (score, score, 100))
        items = ResultItem.objects.filter(result=result).order_by("question__number")
        self.assertEqual(
            list(items.values_list("answer", "is_correct", "score")),
            [(answer, right, 20 if right else 0) for answer, right in zip(answers, correct, strict=True)],
        )

    def test_online_and_resync_keep_slot_order_and_per_slot_aliases(self):
        questions = self._request(self.student_path + "questions/", user=self.user)
        self.assertEqual([q["answer_format"] for q in questions], [*FORMATS, "text", "text"])
        self.assertNotIn("colour", str(questions))
        self.assertNotIn(GRAMMAR, str(questions))
        self._submit_online(answers=ANSWERS, expected_score=100)
        self.assertEqual(self.legacy.total_score, 100)
        self._assert_grade(self.result, ANSWERS, [True] * 5)
        synced = sync_result_from_exam_submission(self.submission.pk)
        self.assertEqual(synced.pk, self.result.pk)
        self._assert_grade(synced, ANSWERS, [True] * 5)
        self.assertEqual(ExamAttempt.objects.filter(exam=self.exam).count(), 1)

    def test_swapping_slots_is_wrong_and_teacher_key_correction_regrades_original_submission(self):
        answers = ("BDC", f"{GRAMMAR}/earth/water/light", "color/in time/again", "4", "1")
        self._submit_online(answers=answers, expected_score=40)
        self._assert_grade(self.result, answers, [False, False, False, True, True])
        corrected = {**self.answer_key.answers, str(self.questions[0].pk): "[순서] B-D-C"}
        saved = self._request(self.key_path, data={"answers": corrected}, method="patch")
        self.assertEqual(saved["regrade"][0]["graded"], 1)
        self._assert_grade(self.result, answers, [True, False, False, True, True])
        self.legacy.refresh_from_db()
        self.assertEqual(self.legacy.total_score, 60)

    def test_edit_rejects_workbook_key_for_essay_and_unknown_question(self):
        self.exam.grading_mode, self.exam.choice_question_count = "mixed", 4
        self.exam.save(update_fields=["grading_mode", "choice_question_count"])
        self.sheet.choice_count, self.sheet.essay_count = 4, 1
        self.sheet.save(update_fields=["choice_count", "essay_count"])
        self.questions[-1].question_kind = "essay"
        self.questions[-1].save(update_fields=["question_kind"])
        previous = self.answer_key.answers
        for qid in (str(self.questions[-1].pk), "missing"):
            with self.subTest(qid=qid):
                response = self._request(self.key_path, method="patch", status=400, data={
                    "answers": {**previous, qid: "[순서] D-C-B"},
                })
                self.assertIn("선택형", str(response))
                self.answer_key.refresh_from_db()
                self.assertEqual(self.answer_key.answers, previous)

    def test_manual_preview_apply_and_regrade_keep_answers_and_history(self):
        sheet = self._request(self.exam_path + "manual-grading/")
        self.assertEqual([q["answer_type"] for q in sheet["questions"]], [*FORMATS, "choice", "choice"])
        payload = {"answers": self._by_question(ANSWERS), "expected_version": None, "note": "주간지 입력"}
        preview = self._request(self.manual_path, data={**payload, "apply": False})
        self.assertEqual((preview["total_score"], preview["applied"]), (100, False))
        self.assertFalse(Result.objects.filter(target_id=self.exam.pk).exists())
        saved = self._request(self.manual_path, data={
            **payload, "apply": True, "preview_token": preview["preview_token"],
        })
        self.assertTrue(saved["applied"])
        result = Result.objects.get(target_id=self.exam.pk, enrollment=self.enrollment)
        self._assert_grade(result, ANSWERS, [True] * 5)
        self.assertEqual(self._request(self.manual_path)["answers"], payload["answers"])
        corrected = {**self.answer_key.answers, str(self.questions[2].pk): "[빈칸] in time/blue/again"}
        response = self._request(self.key_path, data={"answers": corrected}, method="patch")
        self.assertEqual(response["regrade"][0]["manual_graded"], 1)
        self._assert_grade(result, ANSWERS, [True, True, False, True, True])
        self.assertEqual(list(ResultFact.objects.filter(
            attempt=result.attempt, question_id=self.questions[2].pk, source="manual",
        ).order_by("pk").values_list("score", flat=True)), [20, 0])

    def test_invalid_answers_rejected_before_saving_and_valid_retry_can_submit(self):
        for index, invalid in ((0, "CCB"), (1, f"{GRAMMAR}/earth/light"), (2, "in time/color|blue/again")):
            with self.subTest(index=index):
                answers = {**self._by_question(ANSWERS), str(self.questions[index].pk): invalid}
                self._request(self.student_path + "submit/", user=self.user, data={"answers": answers}, status=400)
                self._request(self.manual_path, data={
                    "answers": answers, "note": "입력 확인", "expected_version": None, "apply": False,
                }, status=400)
        submission = apps.get_model("submissions", "Submission")
        self.assertFalse(submission.objects.filter(target_id=self.exam.pk).exists())
        self.assertFalse(ExamAttempt.objects.filter(exam=self.exam).exists())
        self.assertFalse(Result.objects.filter(target_id=self.exam.pk).exists())
        self._submit_online(answers=ANSWERS, expected_score=100)

    def test_invalid_key_or_changed_format_cannot_reassign_existing_answers(self):
        self._submit_online(answers=ANSWERS, expected_score=100)
        for index, value in ((1, f"[어법·주제] {GRAMMAR}/earth/light"), (2, "[빈칸] in time/color"), (0, "1")):
            with self.subTest(index=index):
                changed = {**self.answer_key.answers, str(self.questions[index].pk): value}
                error = self._request(self.key_path, method="patch", data={"answers": changed}, status=400)
                self.assertIn("answers", error)
                self.answer_key.refresh_from_db()
                self.assertEqual(self.answer_key.answers, self._by_question(KEYS))
                self._assert_grade(self.result, ANSWERS, [True] * 5)

    def test_initial_key_creation_rejects_incomplete_grammar_then_accepts_all_twelve_slots(self):
        self.answer_key.delete()
        path = "/api/v1/exams/answer-keys/"
        incomplete = {**self._by_question(KEYS), str(self.questions[1].pk): f"[어법·주제] {GRAMMAR}"}
        error = self._request(path, data={"exam": self.exam.pk, "answers": incomplete}, status=400)
        self.assertIn("answers", error)
        saved = self._request(path, data={"exam": self.exam.pk, "answers": self._by_question(KEYS)}, status=201)
        self.assertEqual(saved["answers"], self._by_question(KEYS))
        self._submit_online(answers=ANSWERS, expected_score=100)

    def test_teacher_item_correction_scores_the_answer_on_server(self):
        self._submit_online(answers=ANSWERS, expected_score=100)
        ScoreEditDraft.objects.create(
            tenant=self.tenant, session=self.session, editor_user=self.staff,
            client_id="workbook", payload={"client_id": "workbook", "changes": []},
        )
        path = f"{self.entry_path}items/{self.questions[0].pk}/"
        for value, status in (("DCC", 400), ("D-C-B", 200)):
            self._request(
                path, method="patch", data={"answer": value, "score": 20}, status=status,
                HTTP_X_SCORE_EDITOR_CLIENT="workbook", HTTP_X_SCORE_SESSION_ID=str(self.session.pk),
            )
        self._assert_grade(self.result, ("D-C-B", *ANSWERS[1:]), [False, True, True, True, True])

    def test_workbook_contract_rejects_omr(self):
        with self.assertRaises(ValidationError) as error:
            GradingContractGuard.validate_exam_for_grading(self.exam, require_omr_answers=True)
        self.assertEqual(error.exception.code, "answer_key")
        self.assertIn("온라인", str(error.exception))

    def test_other_academy_keeps_ordinary_grading_despite_feature_flag(self):
        self.tenant.code = "other-academy"
        self.tenant.save(update_fields=["code"])
        questions = self._request(self.student_path + "questions/", user=self.user)
        self.assertEqual([q["answer_format"] for q in questions], ["text"] * 5)
        GradingContractGuard.validate_exam_for_grading(self.exam, require_omr_answers=True)
        self._submit_online(answers=ANSWERS, expected_score=40)
        self._assert_grade(self.result, ANSWERS, [False, False, False, True, True])
