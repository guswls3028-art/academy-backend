from __future__ import annotations

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.core.models import Tenant
from apps.domains.ai.models import AIJobModel
from apps.domains.assets.omr.services.omr_document_service import OMRDocumentService
from apps.domains.exams.models import AnswerKey, Exam, ExamQuestion, Sheet
from apps.domains.submissions.models import OMRDetectedAnswer, Submission, SubmissionAnswer
from apps.domains.submissions.omr_pipeline.services.answer_persister import persist_answers
from apps.domains.submissions.omr_pipeline.services.facts import record_recognition_fact
from apps.domains.submissions.services import dispatcher
from apps.support.omr.exam_structure import load_submission_exam_structure
from apps.support.omr.sheet_shape import resolve_omr_sheet_shape


User = get_user_model()


class OMRDispatcherSheetResolutionTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(code="omr-audit", name="OMR Audit")
        self.other_tenant = Tenant.objects.create(code="omr-other", name="OMR Other")
        self.user = User.objects.create_user(
            username="omr-audit-user",
            password="pass1234!",
            tenant=self.tenant,
        )

        self.template_exam = Exam.objects.create(
            tenant=self.tenant,
            title="Template Exam",
            exam_type=Exam.ExamType.TEMPLATE,
        )
        self.regular_exam = Exam.objects.create(
            tenant=self.tenant,
            title="Regular Exam",
            exam_type=Exam.ExamType.REGULAR,
            template_exam=self.template_exam,
        )
        self.sheet = Sheet.objects.create(
            exam=self.template_exam,
            name="MAIN",
            total_questions=7,
        )
        ExamQuestion.objects.create(
            sheet=self.sheet,
            number=1,
            score=1,
            region_meta={"x": 1, "y": 2, "w": 3, "h": 4},
        )
        ExamQuestion.objects.create(
            sheet=self.sheet,
            number=2,
            score=1,
            region_meta={"x": 5, "y": 6, "w": 7, "h": 8},
        )

        self.other_exam = Exam.objects.create(
            tenant=self.other_tenant,
            title="Other Template",
            exam_type=Exam.ExamType.TEMPLATE,
        )
        self.other_sheet = Sheet.objects.create(
            exam=self.other_exam,
            name="MAIN",
            total_questions=3,
        )

    def _reset_sheet_shape(
        self,
        *,
        total_questions: int,
        choice_count: int = 0,
        essay_count: int = 0,
        score: float = 1.0,
    ) -> list[ExamQuestion]:
        self.sheet.total_questions = total_questions
        self.sheet.choice_count = choice_count
        self.sheet.essay_count = essay_count
        self.sheet.save(update_fields=[
            "total_questions",
            "choice_count",
            "essay_count",
            "updated_at",
        ])
        ExamQuestion.objects.filter(sheet=self.sheet).delete()
        return [
            ExamQuestion.objects.create(sheet=self.sheet, number=number, score=score)
            for number in range(1, total_questions + 1)
        ]

    def _submission(self) -> Submission:
        return Submission.objects.create(
            tenant=self.tenant,
            user=self.user,
            target_type=Submission.TargetType.EXAM,
            target_id=self.regular_exam.id,
            source=Submission.Source.OMR_SCAN,
            payload={},
        )

    def test_regular_exam_resolves_template_sheet(self):
        sheet = dispatcher.resolve_omr_sheet_for_exam(
            tenant=self.tenant,
            exam_id=self.regular_exam.id,
            requested_sheet_id=None,
        )

        self.assertEqual(sheet.id, self.sheet.id)

    def test_requested_sheet_must_belong_to_exam_and_tenant(self):
        with self.assertRaisesMessage(ValueError, "sheet_id does not belong"):
            dispatcher.resolve_omr_sheet_for_exam(
                tenant=self.tenant,
                exam_id=self.regular_exam.id,
                requested_sheet_id=self.other_sheet.id,
            )

    def test_ai_payload_uses_resolved_sheet_and_question_count(self):
        submission = Submission.objects.create(
            tenant=self.tenant,
            user=self.user,
            target_type=Submission.TargetType.EXAM,
            target_id=self.regular_exam.id,
            source=Submission.Source.OMR_SCAN,
            payload={},
        )

        payload = dispatcher._build_ai_payload(submission)

        self.assertEqual(payload["omr"]["sheet_id"], self.sheet.id)
        self.assertEqual(payload["question_count"], 7)
        self.assertEqual([q["number"] for q in payload["questions"]], [1, 2])

    def test_handwriting_review_is_derived_from_resolved_tenant_only(self):
        from unittest.mock import patch

        submission = self._submission()
        submission.payload = {"omr": {"review_faint_marks": True}}
        self.assertFalse(dispatcher._build_ai_payload(submission)["omr"]["review_faint_marks"])
        with patch("apps.support.omr.payload_builder.jsw_enabled", return_value=True) as enabled:
            submission.payload = {}
            self.assertTrue(dispatcher._build_ai_payload(submission)["omr"]["review_faint_marks"])
            enabled.assert_called_once_with(self.tenant)

    def test_omr_document_defaults_use_template_sheet_for_regular_exam(self):
        doc = OMRDocumentService.from_exam(
            exam=self.regular_exam,
            tenant=self.tenant,
        )

        self.assertEqual(doc.mc_count, 7)

    def test_ai_payload_uses_choice_count_not_total_questions(self):
        self._reset_sheet_shape(total_questions=25, choice_count=20, essay_count=5)
        submission = self._submission()

        payload = dispatcher._build_ai_payload(submission)

        self.assertEqual(payload["question_count"], 20)
        self.assertEqual(payload["mc_count"], 20)
        self.assertEqual(payload["essay_count"], 5)
        self.assertEqual(payload["total_question_count"], 25)
        self.assertEqual(payload["omr_contract"]["choice_count"], 20)
        self.assertEqual(payload["omr_contract"]["essay_count"], 5)
        self.assertEqual(payload["omr_contract"]["schema_version"], "omr_sheet_contract.v2")
        self.assertEqual([q["number"] for q in payload["questions"]], list(range(1, 21)))
        self.assertEqual(payload["template_meta"]["mc_count"], 20)
        self.assertEqual(payload["template_meta"]["essay_count"], 0)
        self.assertEqual(payload["template_meta"]["layout"]["n_cols"], 1)

    def test_numeric_short_answer_is_excluded_from_paper_omr_detection_contract(self):
        self.template_exam.subject = "수학"
        self.template_exam.save(update_fields=["subject", "updated_at"])
        questions = self._reset_sheet_shape(
            total_questions=22,
            choice_count=20,
            essay_count=2,
        )
        AnswerKey.objects.create(
            exam=self.template_exam,
            answers={str(questions[20].id): "007", str(questions[21].id): "해설참조"},
        )
        submission = self._submission()

        payload = dispatcher._build_ai_payload(submission)
        exam_structure = load_submission_exam_structure(submission)

        self.assertEqual([q["number"] for q in payload["questions"]], list(range(1, 21)))
        self.assertEqual(payload["omr_contract"]["auto_detect_count"], 20)
        self.assertEqual(payload["template_meta"]["numeric_short_answer_count"], 0)
        self.assertEqual(payload["template_meta"]["numeric_short_answers"], [])
        self.assertEqual(exam_structure.expected_objective_count, 20)
        self.assertEqual(max(exam_structure.qnum_to_pk), 20)
        self.assertEqual(exam_structure.contract_snapshot["auto_detect_count"], 20)

    def test_mixed_sheet_contract_rejects_essay_numbers_as_objective_answers(self):
        self._reset_sheet_shape(total_questions=25, choice_count=20, essay_count=5)
        submission = self._submission()
        exam_structure = load_submission_exam_structure(submission)
        answers = [
            {
                "question_id": number,
                "detected": ["1"],
                "status": "ok",
                "marking": "single",
                "confidence": 0.99,
            }
            for number in range(1, 22)
        ]

        result = persist_answers(
            submission=submission,
            answers_payload=answers,
            worker_result_meta={"version": "v15", "aligned": True},
            exam_structure=exam_structure,
        )
        run = record_recognition_fact(
            submission=submission,
            job_id="mixed-extra-q21",
            status="DONE",
            error=None,
            worker_result={"version": "v15", "aligned": True, "answers": answers},
            exam_structure=exam_structure,
        )

        self.assertEqual(exam_structure.expected_objective_count, 20)
        self.assertEqual(max(exam_structure.qnum_to_pk), 20)
        self.assertEqual(SubmissionAnswer.objects.filter(submission=submission).count(), 20)
        self.assertTrue(result.manual_required)
        self.assertIn("ANSWER_QNUM_NOT_IN_SHEET", result.manual_review_reasons)
        self.assertIn("ANSWER_COUNT_MISMATCH", result.manual_review_reasons)
        self.assertEqual(result.answer_stats["expected_total"], 20)
        self.assertEqual(result.answer_stats["raw_total"], 21)
        self.assertEqual(result.answer_stats["unique_total"], 20)
        self.assertEqual(run.contract_snapshot["choice_count"], 20)
        self.assertEqual(run.contract_snapshot["essay_count"], 5)
        self.assertEqual(
            OMRDetectedAnswer.objects.filter(submission=submission, recognition_run=run).count(),
            21,
        )
        q21_fact = OMRDetectedAnswer.objects.get(
            submission=submission,
            recognition_run=run,
            question_number=21,
        )
        self.assertIsNone(q21_fact.exam_question_id)

    def test_contract_flags_duplicate_answer_number_even_when_raw_count_matches(self):
        self._reset_sheet_shape(total_questions=20, choice_count=20, essay_count=0)
        submission = self._submission()
        exam_structure = load_submission_exam_structure(submission)
        answers = [
            {
                "question_id": number,
                "detected": ["1"],
                "status": "ok",
                "marking": "single",
                "confidence": 0.99,
            }
            for number in list(range(1, 20)) + [19]
        ]

        result = persist_answers(
            submission=submission,
            answers_payload=answers,
            worker_result_meta={"version": "v15", "aligned": True},
            exam_structure=exam_structure,
        )

        self.assertTrue(result.manual_required)
        self.assertIn("ANSWER_COUNT_MISMATCH", result.manual_review_reasons)
        self.assertEqual(result.answer_stats["expected_total"], 20)
        self.assertEqual(result.answer_stats["raw_total"], 20)
        self.assertEqual(result.answer_stats["unique_total"], 19)
        self.assertEqual(SubmissionAnswer.objects.filter(submission=submission).count(), 19)

    def test_single_answer_question_flags_strong_multi_mark_even_when_worker_status_is_ok(self):
        questions = self._reset_sheet_shape(total_questions=1, choice_count=1)
        AnswerKey.objects.create(
            exam=self.template_exam,
            answers={str(questions[0].id): "1"},
        )
        submission = self._submission()
        exam_structure = load_submission_exam_structure(submission)

        result = persist_answers(
            submission=submission,
            answers_payload=[{
                "question_id": 1,
                "detected": ["1", "2"],
                "status": "ok",
                "marking": "multi",
                "confidence": 0.99,
            }],
            worker_result_meta={"version": "v15", "aligned": True},
            exam_structure=exam_structure,
        )

        self.assertTrue(result.manual_required)
        self.assertIn("ANSWER_SCORE_AMBIGUOUS", result.manual_review_reasons)

    def test_crossed_answer_is_reviewed_even_when_all_marks_match_or_miss_the_key(self):
        questions = self._reset_sheet_shape(total_questions=2, choice_count=2)
        AnswerKey.objects.create(exam=self.template_exam, answers={
            str(questions[0].id): "1,2", str(questions[1].id): "3",
        })
        for number in (1, 2):
            submission = self._submission()
            result = persist_answers(
                submission=submission,
                answers_payload=[{
                    "question_id": q, "detected": ["1", "2"] if q == number else ["3"],
                    "status": "ambiguous" if q == number else "ok",
                    "marking": "multi" if q == number else "single",
                    "raw": {"stroke_marks": {"1": "cross", "2": "check", "5": "invalid"}} if q == number else {},
                } for q in (1, 2)],
                worker_result_meta={"version": "v15", "aligned": True},
                exam_structure=load_submission_exam_structure(submission),
            )
            self.assertTrue(result.manual_required)
            self.assertIn("ANSWER_SCORE_AMBIGUOUS", result.manual_review_reasons)
            answer = SubmissionAnswer.objects.get(submission=submission, exam_question_id=questions[number - 1].pk)
            self.assertEqual(answer.answer, "1,2")
            self.assertEqual(answer.meta["omr"]["stroke_marks"], {"1": "cross", "2": "check"})
            self.assertNotIn("expected_multi_answer", answer.meta["omr"])

    def test_expected_multi_answer_remains_auto_gradable(self):
        questions = self._reset_sheet_shape(total_questions=1, choice_count=1)
        AnswerKey.objects.create(
            exam=self.template_exam,
            answers={str(questions[0].id): "1,2"},
        )
        submission = self._submission()
        exam_structure = load_submission_exam_structure(submission)

        result = persist_answers(
            submission=submission,
            answers_payload=[{
                "question_id": 1,
                "detected": ["1", "2"],
                "status": "ok",
                "marking": "multi",
                "confidence": 0.99,
            }],
            worker_result_meta={"version": "v15", "aligned": True},
            exam_structure=exam_structure,
        )

        self.assertFalse(result.manual_required)
        self.assertNotIn("ANSWER_SCORE_AMBIGUOUS", result.manual_review_reasons)

    def test_uncertain_equal_multi_and_empty_are_reviewed_even_when_key_matches(self):
        questions = self._reset_sheet_shape(total_questions=2, choice_count=2)
        AnswerKey.objects.create(exam=self.template_exam, answers={
            str(questions[0].pk): "1,2", str(questions[1].pk): "2",
        })
        for values in (["1", "2"], []):
            submission = self._submission()
            result = persist_answers(
                submission=submission,
                answers_payload=[
                    {"question_id": 1, "exam_question_id": 2, "detected": values,
                     "marking": "multi" if values else "blank", "status": "ambiguous"},
                    {"question_id": 2, "detected": ["2"], "status": "ok", "marking": "single"},
                ],
                worker_result_meta={"version": "v15", "aligned": True},
                exam_structure=load_submission_exam_structure(submission),
            )
            self.assertTrue(result.manual_required)
            self.assertEqual(result.manual_review_reasons, ["ANSWER_SCORE_AMBIGUOUS"])
            first = submission.answers.get(exam_question_id=questions[0].pk)
            self.assertEqual(first.answer, ",".join(values))
            self.assertNotIn("expected_multi_answer", first.meta["omr"])

    def test_custom_sheet_type_matrix_resolves_payload_and_document_defaults(self):
        cases = [
            {
                "name": "objective_only",
                "total": 12,
                "choice": 12,
                "essay": 0,
                "expected_cols": 1,
            },
            {
                "name": "mixed_objective_essay",
                "total": 25,
                "choice": 20,
                "essay": 5,
                "expected_cols": 1,
            },
            {
                "name": "essay_only",
                "total": 20,
                "choice": 0,
                "essay": 20,
                "expected_cols": 0,
            },
            {
                "name": "max_objective_custom",
                "total": 60,
                "choice": 60,
                "essay": 0,
                "expected_cols": 3,
            },
        ]

        for case in cases:
            with self.subTest(case=case["name"]):
                self._reset_sheet_shape(
                    total_questions=case["total"],
                    choice_count=case["choice"],
                    essay_count=case["essay"],
                )
                submission = self._submission()

                payload = dispatcher._build_ai_payload(submission)
                doc = OMRDocumentService.from_exam(
                    exam=self.regular_exam,
                    tenant=self.tenant,
                )

                self.assertEqual(payload["question_count"], case["choice"])
                self.assertEqual(payload["mc_count"], case["choice"])
                self.assertEqual(payload["essay_count"], case["essay"])
                self.assertEqual(payload["total_question_count"], case["total"])
                self.assertEqual(payload["omr"]["shape_source"], "sheet")
                self.assertEqual(payload["omr_contract"]["choice_count"], case["choice"])
                self.assertEqual(payload["omr_contract"]["essay_count"], case["essay"])
                self.assertNotIn("render_essay_count", payload)
                self.assertNotIn("include_optional_essay_area", payload)
                self.assertNotIn("render_essay_count", payload["template_meta"])
                self.assertNotIn("include_optional_essay_area", payload["template_meta"])
                self.assertNotIn("render_essay_count", payload["omr_contract"])
                self.assertNotIn("include_optional_essay_area", payload["omr_contract"])
                self.assertEqual(payload["template_meta"]["mc_count"], case["choice"])
                self.assertEqual(payload["template_meta"]["essay_count"], 0)
                self.assertEqual(
                    payload["template_meta"]["layout"]["n_cols"],
                    case["expected_cols"],
                )
                self.assertEqual(doc.mc_count, case["choice"])
                self.assertEqual(doc.essay_count, case["essay"])
                expected_render_essay = case["essay"] or (
                    5 if 0 < case["choice"] <= 40 else 0
                )
                self.assertEqual(doc.render_essay_count, expected_render_essay)

    def test_legacy_sheet_shape_infers_choice_count_from_answer_key(self):
        questions = self._reset_sheet_shape(total_questions=25)
        AnswerKey.objects.create(
            exam=self.template_exam,
            answers={
                str(q.id): ("1" if q.number <= 20 else "서술형")
                for q in questions
            },
        )
        submission = Submission.objects.create(
            tenant=self.tenant,
            user=self.user,
            target_type=Submission.TargetType.EXAM,
            target_id=self.regular_exam.id,
            source=Submission.Source.OMR_SCAN,
            payload={},
        )

        payload = dispatcher._build_ai_payload(submission)
        doc = OMRDocumentService.from_exam(
            exam=self.regular_exam,
            tenant=self.tenant,
        )

        self.assertEqual(payload["question_count"], 20)
        self.assertEqual(payload["omr"]["shape_source"], "answer_key")
        self.assertEqual(doc.mc_count, 20)
        self.assertEqual(doc.essay_count, 5)

    def test_legacy_sheet_shape_infers_choice_count_with_choice_answer_variants(self):
        questions = self._reset_sheet_shape(total_questions=5)
        AnswerKey.objects.create(
            exam=self.template_exam,
            answers={
                str(questions[0].id): "①",
                str(questions[1].id): "2,3",
                str(questions[2].id): "2|4",
                str(questions[3].id): "서술형",
                str(questions[4].id): "풀이",
            },
        )
        submission = self._submission()

        shape = resolve_omr_sheet_shape(sheet=self.sheet, exam=self.regular_exam)
        payload = dispatcher._build_ai_payload(submission)
        doc = OMRDocumentService.from_exam(
            exam=self.regular_exam,
            tenant=self.tenant,
        )

        self.assertEqual(shape.source, "answer_key")
        self.assertEqual(shape.choice_count, 3)
        self.assertEqual(shape.essay_count, 2)
        self.assertEqual(payload["question_count"], 3)
        self.assertEqual(payload["essay_count"], 2)
        self.assertEqual(doc.mc_count, 3)
        self.assertEqual(doc.essay_count, 2)

    def test_legacy_sheet_shape_supports_essay_only_from_answer_key(self):
        questions = self._reset_sheet_shape(total_questions=3)
        AnswerKey.objects.create(
            exam=self.template_exam,
            answers={
                str(questions[0].id): "서술형 1",
                str(questions[1].id): "서술형 2",
                str(questions[2].id): "서술형 3",
            },
        )
        submission = self._submission()

        shape = resolve_omr_sheet_shape(sheet=self.sheet, exam=self.regular_exam)
        payload = dispatcher._build_ai_payload(submission)
        doc = OMRDocumentService.from_exam(
            exam=self.regular_exam,
            tenant=self.tenant,
        )

        self.assertEqual(shape.source, "answer_key")
        self.assertEqual(shape.choice_count, 0)
        self.assertEqual(shape.essay_count, 3)
        self.assertEqual(payload["question_count"], 0)
        self.assertEqual(payload["mc_count"], 0)
        self.assertEqual(payload["essay_count"], 3)
        self.assertEqual(payload["template_meta"]["mc_count"], 0)
        self.assertEqual(payload["template_meta"]["layout"]["n_cols"], 0)
        self.assertEqual(doc.mc_count, 0)
        self.assertEqual(doc.essay_count, 3)

    def test_omr_document_rejects_cross_tenant_template_sheet(self):
        self.regular_exam.template_exam = self.other_exam
        self.regular_exam.save(update_fields=["template_exam"])

        with self.assertRaisesMessage(ValueError, "template exam belongs to another tenant"):
            OMRDocumentService.from_exam(
                exam=self.regular_exam,
                tenant=self.tenant,
            )

    def test_dispatch_failure_marks_submission_failed(self):
        submission = Submission.objects.create(
            tenant=self.tenant,
            user=self.user,
            target_type=Submission.TargetType.EXAM,
            target_id=self.regular_exam.id,
            source=Submission.Source.OMR_SCAN,
            file_key="submissions/omr/dispatch-rejected.png",
            payload={},
        )

        with (
            patch.object(
                dispatcher,
                "dispatch_job",
                return_value={
                    "ok": False,
                    "job_id": None,
                    "type": "omr_grading",
                    "error": "Validation failed",
                    "rejection_code": "basic_photo_not_allowed",
                },
            ) as dispatch_job,
        ):
            dispatcher.dispatch_submission(submission)

        dispatch_job.assert_called_once()
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.FAILED)
        self.assertEqual(submission.error_message, "Validation failed")
        self.assertEqual(
            (submission.meta or {}).get("ai_dispatch", {}).get("rejection_code"),
            "basic_photo_not_allowed",
        )

    def test_publish_failure_marks_submission_failed_after_commit(self):
        submission = Submission.objects.create(
            tenant=self.tenant,
            user=self.user,
            target_type=Submission.TargetType.EXAM,
            target_id=self.regular_exam.id,
            source=Submission.Source.OMR_SCAN,
            file_key="submissions/omr/publish-failed.png",
            payload={},
        )

        with (
            patch("apps.domains.ai.gateway.publish_job", side_effect=RuntimeError("SQS down")),
            patch("academy.adapters.compute.ec2_control._aws_client") as aws_client,
            self.captureOnCommitCallbacks(execute=True),
        ):
            dispatcher.dispatch_submission(submission)

        aws_client.assert_not_called()
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.FAILED)
        self.assertIn("SQS down", submission.error_message)
        self.assertEqual(
            (submission.meta or {}).get("ai_dispatch", {}).get("rejection_code"),
            "publish_failed",
        )
        self.assertEqual(
            AIJobModel.objects.get(source_domain="submissions", source_id=str(submission.id)).status,
            "FAILED",
        )

    def test_dispatch_fails_closed_for_foreign_sheet_id(self):
        submission = Submission.objects.create(
            tenant=self.tenant,
            user=self.user,
            target_type=Submission.TargetType.EXAM,
            target_id=self.regular_exam.id,
            source=Submission.Source.OMR_SCAN,
            file_key="submissions/omr/foreign-sheet.png",
            payload={"sheet_id": self.other_sheet.id},
        )

        with patch.object(dispatcher, "dispatch_job") as dispatch_job:
            dispatcher.dispatch_submission(submission)

        dispatch_job.assert_not_called()
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.FAILED)
        self.assertIn("sheet_id does not belong", submission.error_message)
