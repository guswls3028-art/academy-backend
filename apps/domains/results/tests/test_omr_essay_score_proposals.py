"""Beta OMR teacher score strip: exam setting and grading-grid proposals.

The strip is read by the AI worker into ``meta.ai_result.result.essay_scores``.
The grading grid only proposes those scores; saving stays the teacher's action.
"""
from __future__ import annotations

import pymupdf
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.core.models import Tenant, TenantMembership
from apps.domains.results.models import Result, ResultItem
from apps.domains.results.services.grading_service import grade_submission
from apps.domains.results.services.manual_exam_grading import (
    apply_manual_grading,
    build_manual_grading_sheet,
    plan_manual_grading,
)
from apps.support.omr.contract_builder import build_omr_sheet_contract
from apps.support.omr.payload_builder import build_omr_payload
from apps.support.results.tests.omr_subjective_completion_fixtures import (
    AnswerKey,
    Enrollment,
    Exam,
    ExamEnrollment,
    ExamQuestion,
    Lecture,
    OMRRecognitionRun,
    OMRStudentMatch,
    Session,
    SessionEnrollment,
    Sheet,
    Student,
    Submission,
    SubmissionAnswer,
)

User = get_user_model()


class OmrEssayScoreProposalTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(code="essay-strip", name="Essay strip", is_active=True)
        self.staff = User.objects.create_user(
            username="essay-strip-staff", password="pw1234", tenant=self.tenant, is_staff=True,
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=self.staff, role="admin")
        self.lecture = Lecture.objects.create(
            tenant=self.tenant, title="Strip lecture", name="Strip lecture", subject="MATH",
        )
        self.session = Session.objects.create(lecture=self.lecture, order=1, title="1주차")
        self.exam = Exam.objects.create(
            tenant=self.tenant, title="주간 테스트", exam_type=Exam.ExamType.REGULAR,
            grading_mode=Exam.GradingMode.MIXED, manual_grading_method="score",
            pass_score=60, max_score=100, student_results_published=True,
        )
        self.exam.sessions.add(self.session)
        self.sheet = Sheet.objects.create(
            exam=self.exam, name="MAIN", total_questions=2, choice_count=1, essay_count=1,
            essay_score_marks=False,  # An existing sheet created before the new default.
        )
        self.choice = ExamQuestion.objects.create(
            sheet=self.sheet, number=1, score=80, question_kind=ExamQuestion.QuestionKind.CHOICE,
        )
        self.essay = ExamQuestion.objects.create(
            sheet=self.sheet, number=2, score=20, question_kind=ExamQuestion.QuestionKind.ESSAY,
        )
        AnswerKey.objects.create(
            exam=self.exam, answers={str(self.choice.id): "1", str(self.essay.id): "해설참조"},
        )
        self.enrollment = self._student("A", "11112222")
        self.client = APIClient()
        self.client.force_authenticate(user=self.staff)

    # -- helpers -----------------------------------------------------------

    def _student(self, suffix: str, omr_code: str) -> Enrollment:
        user = User.objects.create_user(
            username=f"essay-strip-student-{suffix}", password="pw1234", tenant=self.tenant,
        )
        student = Student.objects.create(
            tenant=self.tenant, user=user, name=f"Strip {suffix}",
            ps_number=f"STRIP-{suffix}", omr_code=omr_code,
        )
        enrollment = Enrollment.objects.create(
            tenant=self.tenant, student=student, lecture=self.lecture, status="ACTIVE",
        )
        SessionEnrollment.objects.create(tenant=self.tenant, session=self.session, enrollment=enrollment)
        ExamEnrollment.objects.create(exam=self.exam, enrollment=enrollment)
        return enrollment

    def _api(self, method: str, path: str, data=None, *, exam=None):
        return getattr(self.client, method)(
            f"/api/v1/exams/{(exam or self.exam).id}/omr/{path}",
            data, format="json", HTTP_HOST="api.hakwonplus.com",
            HTTP_X_TENANT_CODE=self.tenant.code,
        )

    def _graded_scan(self, enrollment, essay_scores, *, verified=False, stale=False) -> Submission:
        submission = Submission.objects.create(
            tenant=self.tenant, user=self.staff, enrollment=enrollment,
            target_type=Submission.TargetType.EXAM, target_id=self.exam.id,
            source=Submission.Source.OMR_SCAN, status=Submission.Status.ANSWERS_READY,
            meta={
                "manual_review": {"required": False},
                "ai_result": {"status": "DONE", "result": {"essay_scores": essay_scores}},
            },
        )
        SubmissionAnswer.objects.create(
            tenant=self.tenant, submission=submission,
            exam_question_id=self.choice.id, answer="1",
        )
        if verified:
            snapshot = build_omr_sheet_contract(sheet=self.sheet, exam=self.exam).to_dict()
            if stale:
                snapshot["questions"][-1]["exam_question_id"] += 1
            job = f"scan-{submission.id}"
            OMRRecognitionRun.objects.create(
                tenant=self.tenant, submission=submission, status="DONE", aligned=True,
                job_id=job, contract_snapshot=snapshot, raw_result={
                    "job_id": job, "omr_contract_fingerprint": snapshot["fingerprint"],
                    "essay_scores": essay_scores,
                },
            )
            OMRStudentMatch.objects.create(
                tenant=self.tenant, submission=submission, enrollment=enrollment, status="confirmed",
            )
        grade_submission(submission.id)
        return submission

    def _row(self, enrollment, sheet=None):
        sheet = sheet or build_manual_grading_sheet(exam=self.exam, tenant=self.tenant)
        return next(row for row in sheet["rows"] if row["enrollment_id"] == enrollment.id)

    # -- setting -------------------------------------------------------------

    def test_new_essay_exam_prints_without_configuring_marks_and_respects_opt_out(self):
        exam = Exam.objects.create(
            tenant=self.tenant, title="자동 채점란", exam_type=Exam.ExamType.REGULAR,
            grading_mode=Exam.GradingMode.MIXED, manual_grading_method="score",
        )
        init = self.client.post(
            f"/api/v1/exams/{exam.id}/questions/init/",
            {"choice_count": 1, "essay_count": 2, "choice_score": 1, "essay_score": 8},
            format="json", HTTP_HOST="api.hakwonplus.com", HTTP_X_TENANT_CODE=self.tenant.code,
        )
        self.assertEqual(init.status_code, 200, init.content)
        options = {"essay_score_grid": "auto"}
        preview = self._api("post", "preview/", options, exam=exam)
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertEqual(preview.content.count(b'class="bu essay-score-bubble"'), 18)
        self.assertIn(b'class="es-a"', preview.content)
        self.assertEqual(self._api("post", "pdf/", options, exam=exam).status_code, 200)
        exam.manual_grading_method = Exam.ManualGradingMethod.CORRECTNESS
        exam.save(update_fields=["manual_grading_method"])
        paper = self._api("post", "preview/", options, exam=exam)
        self.assertEqual(paper.content.count(b'class="bu essay-score-bubble"'), 18)
        self.assertIn(b'class="es-a"', paper.content)
        saved = self._api("patch", "essay-score-marks/", {"enabled": False}, exam=exam)
        self.assertFalse(saved.data["enabled"])
        hidden = self._api("post", "preview/", options, exam=exam)
        self.assertNotIn(b'class="bu essay-score-bubble"', hidden.content)
        exam.sessions.add(self.session)
        copied = self.client.post(
            f"/api/v1/exams/{exam.id}/save-as-template/", {"title": "끄기 설정을 복사한 시험"},
            format="json", HTTP_HOST="api.hakwonplus.com", HTTP_X_TENANT_CODE=self.tenant.code,
        )
        self.assertEqual(copied.status_code, 200, copied.content)
        exam.refresh_from_db()
        self.assertFalse(self._api("get", "defaults/", exam=exam.template_exam).data["print_by_default"])
        self.assertEqual(Sheet.objects.get(exam=exam.template_exam).essay_score_marks_scan_shape, "")
        choice_only = self._api("post", "preview/", {**options, "mc_count": 3, "essay_count": 0})
        self.assertEqual(choice_only.status_code, 200)
        self.assertNotIn(b'class="bu essay-score-bubble"', choice_only.content)

    def test_existing_off_without_scan_history_stays_off_on_save_and_reopen(self):
        # Both an untouched legacy sheet and an explicit off can have this pair.
        self.assertFalse(self.sheet.essay_score_marks)
        self.assertEqual(self.sheet.essay_score_marks_scan_shape, "")
        for stage in ("existing", "reopened"):
            with self.subTest(stage=stage):
                if stage == "reopened":
                    saved = self._api("patch", "essay-score-marks/", {"enabled": False})
                    self.assertEqual(saved.status_code, 200)
                    self.client = APIClient()
                    self.client.force_authenticate(user=self.staff)
                self.assertFalse(self._api("get", "defaults/").data["print_by_default"])
                for options in ({}, {"essay_score_grid": "auto"}):
                    preview = self._api("post", "preview/", options)
                    self.assertEqual(preview.status_code, 200)
                    self.assertNotIn(b'data-essay-score-question=', preview.content)
                    pdf = self._api("post", "pdf/", options)
                    self.assertEqual(pdf.status_code, 200)
                    with pymupdf.open(stream=pdf.content, filetype="pdf") as document:
                        page = document[0]
                        width, height = page.rect.width, page.rect.height
                        column = pymupdf.Rect(width * .91, height * .40, width, height * .62)
                        self.assertFalse(any(w[4].isdigit() for w in page.get_text("words", clip=column)))
        self.sheet.refresh_from_db()
        self.assertFalse(self.sheet.essay_score_marks)
        self.assertEqual(self.sheet.essay_score_marks_scan_shape, "")

    def test_teacher_prints_paper_score_bubbles_from_both_entries_without_changing_grading(self):
        teacher = User.objects.create_user(username="paper-teacher", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=teacher, role="teacher")
        self.client.force_authenticate(user=teacher)
        self.exam.sessions.clear()
        self.exam.manual_grading_method = Exam.ManualGradingMethod.CORRECTNESS
        self.exam.save(update_fields=["manual_grading_method"])
        state = self._api("get", "essay-score-marks/")
        self.assertEqual(state.status_code, 200, state.content)
        self.assertTrue(state.data["available"])
        params = {"mc_count": 1, "essay_count": 1, "essay_score_grid": "paper"}
        for base in (f"/api/v1/exams/{self.exam.id}/omr/", "/api/v1/tools/omr/"):
            with self.subTest(base=base):
                def post(path, data):
                    return self.client.post(base + path, data, format="json",
                                            HTTP_HOST="api.hakwonplus.com", HTTP_X_TENANT_CODE=self.tenant.code)

                preview = post("preview/", params)
                self.assertEqual(preview.status_code, 200, preview.content)
                self.assertEqual(preview.content.count(b'class="bu essay-score-bubble"'), 9)
                self.assertNotIn(b'class="es-a"', preview.content)
                pdf = post("pdf/", params)
                self.assertEqual(pdf.status_code, 200)
                with pymupdf.open(stream=pdf.content, filetype="pdf") as document:
                    # The single essay's score column is on the right, midway down the A4.
                    page = document[0]
                    width, height = page.rect.width, page.rect.height
                    score_column = pymupdf.Rect(width * .91, height * .40, width, height * .62)
                    digits = [word[4] for word in page.get_text("words", clip=score_column, sort=True)]
                    self.assertEqual(digits, list("012345678"))
                plain = post("preview/", {"mc_count": 1, "essay_count": 1})
                self.assertNotIn(b'data-essay-score-question=', plain.content)
                for invalid in ({"essay_count": 0, "essay_score_grid": "paper"}, {"essay_score_grid": "exam"}, {"essay_score_grid": "typo"}):
                    self.assertEqual(post("pdf/", {**params, **invalid}).status_code, 400)
        self.sheet.refresh_from_db()
        self.exam.refresh_from_db()
        self.assertFalse(self.sheet.essay_score_marks)
        self.assertEqual(self.sheet.essay_score_marks_scan_shape, "")
        self.assertEqual(self.exam.manual_grading_method, Exam.ManualGradingMethod.CORRECTNESS)

    def test_setting_toggles_printed_strip_and_worker_payload(self):
        response = self._api("get", "essay-score-marks/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            {key: response.data[key] for key in ("enabled", "available", "printed", "beta")},
            {"enabled": False, "available": True, "printed": False, "beta": True},
        )
        before = build_omr_sheet_contract(sheet=self.sheet).fingerprint()
        scan = Submission.objects.create(
            tenant=self.tenant, user=self.staff, target_type=Submission.TargetType.EXAM,
            target_id=self.exam.id, source=Submission.Source.OMR_SCAN,
            payload={"sheet_id": self.sheet.id},
        )
        self.assertNotIn("essay_score_marks", build_omr_payload(scan)["template_meta"])
        self.assertNotIn("essay_score_questions", build_omr_payload(scan)["template_meta"])

        response = self._api("patch", "essay-score-marks/", {"enabled": True})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.data["enabled"])
        self.assertTrue(response.data["printed"])
        self.assertEqual(response.data["max_score"], 36)
        self.sheet.refresh_from_db()
        self.assertTrue(self.sheet.essay_score_marks)
        self.assertTrue(build_omr_payload(scan)["template_meta"]["allow_unsigned_essay_score_grid"])

        contract = build_omr_sheet_contract(sheet=self.sheet)
        self.assertNotEqual(contract.fingerprint(), before)
        self.assertEqual([mark["question_number"] for mark in contract.essay_score_marks], [2])
        defaults = self._api("get", "defaults/")
        self.assertEqual(defaults.status_code, 200, defaults.content)
        self.assertTrue(defaults.data["essay_score_marks"])
        # The print screen echoes the exam shape: the strip is printed. A changed
        # shape would not match the scanning contract, so it prints without strips.
        same = self._api("post", "preview/", {"mc_count": 1, "essay_count": 1})
        self.assertEqual(same.status_code, 200)
        self.assertIn('data-essay-score-question="2"', same.content.decode("utf-8"))
        self.assertEqual(same.content.count(b'class="bu essay-score-bubble"'), 9)
        changed = self._api("post", "preview/", {"mc_count": 1, "essay_count": 2})
        self.assertEqual(changed.status_code, 200)
        self.assertNotIn('class="es-a"', changed.content.decode("utf-8"))
        pdf = self._api("post", "pdf/", {"mc_count": 1, "essay_count": 1})
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.content.startswith(b"%PDF"))

        payload = build_omr_payload(scan)
        printed_marks = payload["template_meta"]["essay_score_marks"]
        self.assertEqual([mark["question_number"] for mark in printed_marks], [2])
        grid = payload["template_meta"]["essay_score_questions"]
        self.assertEqual(grid, contract.essay_score_marks)
        self.assertEqual([bubble["label"] for bubble in grid[0]["choices"]], list("012345678"))
        self.assertEqual(payload["omr_contract"]["auto_detect_count"], 1)

        response = self._api("patch", "essay-score-marks/", {"enabled": False})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.data["printed"])
        self.sheet.refresh_from_db()
        self.assertEqual(build_omr_sheet_contract(sheet=self.sheet).fingerprint(), before)
        preview = self._api("post", "preview/", {"mc_count": 1, "essay_count": 1})
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertNotIn('class="es-a"', preview.content.decode("utf-8"))

        off_payload = build_omr_payload(scan)
        self.assertEqual(off_payload["omr"]["contract_fingerprint"], before)
        self.assertEqual(off_payload["template_meta"]["essay_score_marks"], printed_marks)
        self.assertEqual(off_payload["template_meta"]["essay_score_questions"], grid)
        self.assertEqual(
            off_payload["template_meta"]["essay_score_layout_marks"],
            payload["template_meta"]["essay_score_layout_marks"],
        )

        self.essay.score = 8
        self.essay.save(update_fields=["score"])
        self.assertEqual(build_omr_payload(scan)["template_meta"]["essay_score_marks"], printed_marks)

        self.exam.manual_grading_method = Exam.ManualGradingMethod.CORRECTNESS
        self.exam.save(update_fields=["manual_grading_method"])
        self.assertEqual(build_omr_payload(scan)["template_meta"]["essay_score_marks"], printed_marks)
        self.assertEqual(build_omr_payload(scan)["template_meta"]["essay_score_questions"], grid)
        self.exam.manual_grading_method = Exam.ManualGradingMethod.SCORE
        self.exam.save(update_fields=["manual_grading_method"])
        self.assertEqual(build_omr_payload(scan)["template_meta"]["essay_score_marks"], printed_marks)

        # Changed row geometry cannot reuse coordinates of earlier prints.
        self.sheet.total_questions = 3
        self.sheet.essay_count = 2
        self.sheet.save(update_fields=["total_questions", "essay_count"])
        ExamQuestion.objects.create(
            sheet=self.sheet, number=3, score=8, question_kind=ExamQuestion.QuestionKind.ESSAY,
        )
        self.assertNotIn("essay_score_marks", build_omr_payload(scan)["template_meta"])

    def test_old_scored_paper_is_ignored_after_removing_the_essay_allocation(self):
        for enabled in (True, False):
            self.assertEqual(self._api("patch", "essay-score-marks/", {"enabled": enabled}).status_code, 200)
        submission = self._graded_scan(self.enrollment, [{"question_number": 2, "status": "ok", "score": 0}])
        self.essay.score = 0
        self.essay.save(update_fields=["score"])

        meta = build_omr_payload(submission)["template_meta"]
        self.assertNotIn("essay_score_questions", meta)
        self.assertNotIn("essay_score_marks", meta)
        self.assertEqual(self._row(self.enrollment)["omr_essay_scores"], {})
        result = Result.objects.get(target_type="exam", target_id=self.exam.id, enrollment=self.enrollment)
        self.assertEqual((result.objective_score, result.total_score), (80, 80))

    def test_saved_scan_only_proposes_still_allocated_essay_questions(self):
        self.sheet.essay_count = 2
        self.sheet.total_questions = 3
        self.sheet.save(update_fields=["essay_count", "total_questions"])
        other = ExamQuestion.objects.create(
            sheet=self.sheet, number=3, score=8, question_kind=ExamQuestion.QuestionKind.ESSAY,
        )
        self._graded_scan(self.enrollment, [
            {"question_number": 2, "status": "ok", "score": 3},
            {"question_number": 3, "status": "ok", "score": 4},
        ])
        self.essay.score = 0
        self.essay.save(update_fields=["score"])

        proposals = self._row(self.enrollment)["omr_essay_scores"]
        self.assertEqual(set(proposals), {str(other.id)})
        self.assertEqual(proposals[str(other.id)]["score"], 4)

    def test_linked_exam_uses_its_own_grading_method_for_printing_and_enable(self):
        self.exam.exam_type = Exam.ExamType.TEMPLATE
        self.exam.save(update_fields=["exam_type"])
        self.sheet.essay_score_marks = True
        self.sheet.save(update_fields=["essay_score_marks"])
        linked = Exam.objects.create(
            tenant=self.tenant, title="연결 시험", exam_type=Exam.ExamType.REGULAR,
            template_exam=self.exam, grading_mode=Exam.GradingMode.MIXED,
            manual_grading_method=Exam.ManualGradingMethod.CORRECTNESS,
        )
        linked.sessions.add(self.session)
        state = self._api("get", "essay-score-marks/", exam=linked)
        self.assertEqual(state.status_code, 200, state.content)
        self.assertTrue(state.data["enabled"])
        self.assertTrue(state.data["available"])
        self.assertTrue(state.data["printed"])
        preview = self._api("post", "preview/", {"mc_count": 1, "essay_count": 1}, exam=linked)
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertIn('class="es-a"', preview.content.decode("utf-8"))
        scan = Submission.objects.create(
            tenant=self.tenant, user=self.staff, target_type=Submission.TargetType.EXAM,
            target_id=linked.id, source=Submission.Source.OMR_SCAN,
            payload={"sheet_id": self.sheet.id},
        )
        self.assertIn("essay_score_marks", build_omr_payload(scan)["template_meta"])

        # A score-based regular exam can use the strip even when its template
        # uses correctness: the requesting exam controls the grading journey.
        self.exam.manual_grading_method = Exam.ManualGradingMethod.CORRECTNESS
        self.exam.save(update_fields=["manual_grading_method"])
        linked.manual_grading_method = Exam.ManualGradingMethod.SCORE
        linked.save(update_fields=["manual_grading_method"])
        state = self._api("get", "essay-score-marks/", exam=linked)
        self.assertEqual(state.status_code, 200, state.content)
        self.assertTrue(state.data["available"])
        self.assertTrue(state.data["printed"])
        preview = self._api("post", "preview/", {"mc_count": 1, "essay_count": 1}, exam=linked)
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertIn('class="es-a"', preview.content.decode("utf-8"))
        self.assertIn("essay_score_marks", build_omr_payload(scan)["template_meta"])

    def test_enabling_an_unfit_sheet_is_rejected_with_reason(self):
        self.essay.score = 0
        self.essay.save(update_fields=["score"])
        response = self._api("patch", "essay-score-marks/", {"enabled": True})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("배점이 없는", str(response.data["enabled"]))
        self.sheet.refresh_from_db()
        self.assertFalse(self.sheet.essay_score_marks)
        missing = self._api("patch", "essay-score-marks/", {})
        self.assertEqual(missing.status_code, 400)

    def test_other_tenant_cannot_read_or_change_the_setting(self):
        other = Tenant.objects.create(code="essay-strip-other", name="Other", is_active=True)
        other_staff = User.objects.create_user(
            username="essay-strip-other-staff", password="pw1234", tenant=other, is_staff=True,
        )
        TenantMembership.ensure_active(tenant=other, user=other_staff, role="admin")
        client = APIClient()
        client.force_authenticate(user=other_staff)
        for method, data in (("get", None), ("patch", {"enabled": True})):
            response = getattr(client, method)(
                f"/api/v1/exams/{self.exam.id}/omr/essay-score-marks/", data, format="json",
                HTTP_HOST="api.hakwonplus.com", HTTP_X_TENANT_CODE=other.code,
            )
            self.assertEqual(response.status_code, 404, (method, response.content))
        self.sheet.refresh_from_db()
        self.assertFalse(self.sheet.essay_score_marks)

    # -- grading grid proposals ---------------------------------------------

    def test_grid_proposes_read_scores_and_teacher_save_finalizes(self):
        self.sheet.essay_score_marks = True
        self.sheet.save(update_fields=["essay_score_marks"])
        other = self._student("B", "33334444")
        third = self._student("C", "55556666")
        absent = self._student("D", "77778888")
        scan = self._graded_scan(self.enrollment, [{"question_number": 2, "status": "ok", "score": 12.3}])
        self._graded_scan(other, [{"question_number": 2, "status": "ok", "score": 25.0}])
        self._graded_scan(third, [{"question_number": 2, "status": "ambiguous", "score": None}])

        sheet = build_manual_grading_sheet(exam=self.exam, tenant=self.tenant)
        essay_key = str(self.essay.id)
        self.assertEqual(
            self._row(self.enrollment, sheet)["omr_essay_scores"],
            {essay_key: {"status": "ok", "score": 12.3, "submission_id": scan.id}},
        )
        self.assertEqual(self._row(other, sheet)["omr_essay_scores"][essay_key]["status"], "out_of_range")
        self.assertEqual(self._row(third, sheet)["omr_essay_scores"][essay_key]["status"], "needs_check")
        self.assertEqual(self._row(absent, sheet)["omr_essay_scores"], {})
        self.assertEqual(
            sheet["omr_essay_score_marks"],
            {"enabled": True, "beta": True, "auto_apply_supported": True, "proposal_count": 1, "needs_check_count": 2},
        )
        # A proposal is not a score: the essay cell stays ungraded until saved.
        self.assertIsNone(self._row(self.enrollment, sheet)["cells"][essay_key]["score"])
        self.assertFalse(
            ResultItem.objects.filter(result__enrollment=self.enrollment, question=self.essay).exists()
        )

        row = self._row(self.enrollment, sheet)
        plan = plan_manual_grading(
            exam=self.exam, tenant=self.tenant,
            payload={"rows": [{
                "enrollment_id": self.enrollment.id,
                "expected_version": row["expected_version"],
                "attendance": "present",
                "cells": {essay_key: {"score": 12.3}},
            }]},
        )
        self.assertTrue(plan.can_apply, plan.errors)
        apply_manual_grading(plan=plan, user_id=self.staff.id)
        result = Result.objects.get(target_type="exam", target_id=self.exam.id, enrollment=self.enrollment)
        self.assertAlmostEqual(float(result.total_score), 92.3)
        self.exam.manual_grading_method = Exam.ManualGradingMethod.CORRECTNESS
        self.exam.save(update_fields=["manual_grading_method"])
        sheet = build_manual_grading_sheet(exam=self.exam, tenant=self.tenant)
        self.assertEqual(self._row(self.enrollment, sheet)["omr_essay_scores"], {})
        self.assertEqual(sheet["omr_essay_score_marks"], {
            "enabled": True, "beta": True, "auto_apply_supported": True, "proposal_count": 0, "needs_check_count": 0,
        })
        result.refresh_from_db()
        self.assertAlmostEqual(float(result.total_score), 92.3)

    def test_clean_paper_finalizes_despite_choice_setting_and_preserves_teacher_edits(self):
        from apps.domains.results.models import ExamResult, ResultFact

        self.exam.grading_mode = "choice"
        self.exam.manual_grading_method = "correctness"
        self.exam.student_results_published = False
        self.exam.save()
        self.sheet.essay_score_marks = True
        self.sheet.save()
        marks = [{"version": "essay_score_marks.paper.v1", "question_number": 2, "status": "ok", "score": 3}]
        scan = self._graded_scan(self.enrollment, marks, verified=True)
        result = Result.objects.get(enrollment=self.enrollment)
        self.assertEqual(result.total_score, 83)
        self.assertEqual(ExamResult.objects.get(submission=scan).status, "FINAL")
        self.assertEqual(result.attempt.meta["initial_snapshot"]["total_score"], 83)
        row = self._row(self.enrollment)
        plan = plan_manual_grading(exam=self.exam, tenant=self.tenant, payload={"rows": [{
            "enrollment_id": self.enrollment.id, "expected_version": row["expected_version"],
            "attendance": "present", "cells": {str(self.essay.pk): {"score": 9}},
        }]})
        self.assertTrue(plan.can_apply, plan.errors)
        apply_manual_grading(plan=plan, user_id=self.staff.pk)
        from apps.support.submissions.dependencies import regrade_exam_submissions
        summary = regrade_exam_submissions(tenant=self.tenant, exam_id=self.exam.pk, actor="test")
        self.assertFalse(summary["failed"])
        result.refresh_from_db()
        self.exam.refresh_from_db()
        self.assertEqual(result.total_score, 89)
        self.assertEqual(self.exam.grading_mode, "choice")
        self.assertFalse(self.exam.student_results_published)
        self.assertEqual(ResultFact.objects.filter(meta__via="omr_teacher_marks").count(), 1)

    def test_partial_mark_recovery_from_batch_preserves_saved_score_and_rejects_stale_writes(self):
        from apps.domains.results.models import ExamResult, ResultFact
        from apps.support.results.tests.omr_subjective_completion_fixtures import (
            OmrUploadBatch, OmrUploadBatchItem, OmrUploadBatchDetailView,
        )
        from rest_framework.test import APIRequestFactory, force_authenticate

        self.exam.grading_mode = "choice"
        self.exam.manual_grading_method = "correctness"
        self.exam.save()
        self.sheet.essay_score_marks = True
        self.sheet.essay_count = 2
        self.sheet.total_questions = 3
        self.sheet.save()
        self.essay.score = 10
        self.essay.save()
        last = ExamQuestion.objects.create(sheet=self.sheet, number=3, score=10, question_kind="essay")
        scan = self._graded_scan(self.enrollment, [
            {"version": "essay_score_marks.v2", "question_number": 2, "status": "ok", "score": 3},
            {"version": "essay_score_marks.v2", "question_number": 3, "status": "blank", "score": None},
        ], verified=True)
        batch = OmrUploadBatch.objects.create(tenant=self.tenant, created_by=self.staff,
            exam_id=self.exam.pk, session_id=self.session.pk, total_count=1)
        OmrUploadBatchItem.objects.create(tenant=self.tenant, exam_id=self.exam.pk, batch=batch,
            ordinal=1, submission=scan, admission_status="received")
        def read(accept="application/json; view=omr-results"):
            req = APIRequestFactory().get("/", HTTP_ACCEPT=accept)
            req.tenant = self.tenant
            force_authenticate(req, user=self.staff)
            return OmrUploadBatchDetailView.as_view()(req, batch_id=batch.pk).data["items"][0]["result"]

        self.assertIsNone(read("application/json"))
        current = read()
        self.assertEqual(current["student_name"], self.enrollment.student.name)
        self.assertEqual(current["objective_score"], 80)
        self.assertEqual(current["subjective_score"], 3)
        self.assertIsNone(current["total_score"])
        self.assertEqual(current["pending_numbers"], [3])
        self.assertEqual(current["missing_scores"][0]["reason"], "blank")
        self.assertEqual(ExamResult.objects.get(submission=scan).status, "DRAFT")
        saved = ResultItem.objects.get(result__enrollment=self.enrollment, question=self.essay)
        updated_at = saved.updated_at
        endpoint = f"/api/v1/results/admin/exams/{self.exam.pk}/manual-grading/"
        def save(scores, version=current["expected_version"], submission_id=scan.pk):
            return self.client.patch(endpoint, {"submission_id": submission_id,
                "expected_version": version, "scores": scores}, format="json",
                HTTP_HOST="api.hakwonplus.com", HTTP_X_TENANT_CODE=self.tenant.code)
        key = str(last.pk)
        for scores in [{key: 11}, {key: True}, {key: ""}, {key: -1}, {key: 5, str(self.essay.pk): 0}]:
            self.assertEqual(save(scores).status_code, 400)
        self.assertEqual(save({key: 5}, version="old").status_code, 409)
        self.assertEqual(save({key: 5}, submission_id=scan.pk + 100).status_code, 404)
        self.assertEqual(read(), current)
        response = save({key: 0})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(read()["total_score"], 83)
        self.assertEqual(ExamResult.objects.get(submission=scan).status, "FINAL")
        self.assertEqual(save({key: 10}).status_code, 409)
        saved.refresh_from_db()
        self.assertEqual(saved.updated_at, updated_at)
        self.assertEqual(ResultFact.objects.filter(meta__via="omr_teacher_marks").count(), 1)
        self.assertEqual(read()["total_score"], 83)

        self.exam.grading_mode = "mixed"
        self.exam.choice_question_count = 1
        self.exam.save()
        ox = plan_manual_grading(exam=self.exam, tenant=self.tenant, payload={"rows": [{
            "enrollment_id": self.enrollment.id, "attendance": "present",
            "expected_version": self._row(self.enrollment)["expected_version"],
            "cells": {str(self.essay.id): {"state": "incorrect"}, key: {"state": "correct"}},
        }]})
        self.assertTrue(ox.can_apply, ox.errors)
        self.assertEqual(ox.rows[0].marks[self.essay.id].earned_score, 3)

        digest = "d" * 64
        OmrUploadBatchItem.objects.filter(batch=batch).update(content_sha256=digest)
        batch = OmrUploadBatch.objects.create(tenant=self.tenant, created_by=self.staff,
            exam_id=self.exam.pk, session_id=self.session.pk, total_count=1)
        duplicate = OmrUploadBatchItem.objects.create(tenant=self.tenant, exam_id=self.exam.pk,
            batch=batch, ordinal=1, duplicate_of_submission=scan, admission_status="duplicate",
            content_sha256=digest)
        self.assertEqual(read()["total_score"], 83)
        self.assertIsNone(read("application/json"))
        duplicate.content_sha256 = "c" * 64
        duplicate.save()
        self.assertIsNone(read())

    def test_batch_missing_key_is_actionable_without_polling_or_reupload(self):
        from apps.support.results.tests.omr_subjective_completion_fixtures import (
            OmrUploadBatch, OmrUploadBatchItem, OmrUploadBatchDetailView,
        )
        from rest_framework.test import APIRequestFactory, force_authenticate

        AnswerKey.objects.filter(exam=self.exam).delete()
        batch = OmrUploadBatch.objects.create(tenant=self.tenant, created_by=self.staff,
            exam_id=self.exam.pk, session_id=self.session.pk, total_count=1)
        scan = Submission.objects.create(tenant=self.tenant, user=self.staff,
            enrollment=self.enrollment, target_type="exam", target_id=self.exam.id,
            source="omr_scan", status=Submission.Status.ANSWERS_READY)
        OmrUploadBatchItem.objects.create(tenant=self.tenant, exam_id=self.exam.pk, batch=batch,
            ordinal=1, submission=scan, admission_status="received")
        req = APIRequestFactory().get("/", HTTP_ACCEPT="application/json; view=omr-results")
        req.tenant = self.tenant
        force_authenticate(req, user=self.staff)
        summary = OmrUploadBatchDetailView.as_view()(req, batch_id=batch.pk).data
        self.assertTrue(summary["terminal"])
        self.assertFalse(summary["grading_complete"])
        self.assertEqual(summary["items"][0]["review_reason"], "answer_key")
        self.assertIsNone(summary["items"][0]["result"])

    def test_only_complete_unambiguous_current_scores_finalize(self):
        from apps.domains.results.models import ExamResult

        self.sheet.essay_score_marks = True
        self.sheet.save()
        mark = {"question_number": 2, "version": "essay_score_marks.v2", "score": 0, "status": "ok"}
        for i, (reads, stale, final) in enumerate([
            ([mark], False, True), ([mark], True, False), ([], False, False),
            ([dict(mark, status="blank")], False, False),
            ([dict(mark, status="ambiguous")], False, False),
            ([dict(mark, score=21)], False, False),
            ([mark, mark], False, False), ([dict(mark, score=True)], False, False),
        ]):
            with self.subTest(i=i):
                student = self._student(f"T{i}", f"9090900{i}")
                scan = self._graded_scan(student, reads, verified=True, stale=stale)
                self.assertEqual(ExamResult.objects.get(submission=scan).status, "FINAL" if final else "DRAFT")
                self.assertEqual(ResultItem.objects.filter(result__enrollment=student, question=self.essay).exists(), final)

    def test_blank_or_unprinted_strip_and_absent_rows_propose_nothing(self):
        self._graded_scan(self.enrollment, [{"question_number": 2, "status": "blank", "score": None}])
        other = self._student("B", "33334444")
        self._graded_scan(other, [{"question_number": 2, "status": "no_score_area", "score": None}])
        sheet = build_manual_grading_sheet(exam=self.exam, tenant=self.tenant)
        self.assertEqual(self._row(self.enrollment, sheet)["omr_essay_scores"], {})
        self.assertEqual(self._row(other, sheet)["omr_essay_scores"], {})
        self.assertFalse(sheet["omr_essay_score_marks"]["enabled"])

        absent = self._student("C", "55556666")
        self._graded_scan(absent, [{"question_number": 2, "status": "ok", "score": 7.0}])
        self.assertEqual(self._row(absent)["omr_essay_scores"][str(self.essay.id)]["score"], 7.0)
        row = self._row(absent)
        plan = plan_manual_grading(
            exam=self.exam, tenant=self.tenant,
            payload={"rows": [{
                "enrollment_id": absent.id,
                "expected_version": row["expected_version"],
                "attendance": "absent",
                "cells": {},
            }]},
        )
        self.assertTrue(plan.can_apply, plan.errors)
        apply_manual_grading(plan=plan, user_id=self.staff.id)
        self.assertEqual(self._row(absent)["omr_essay_scores"], {})
