from __future__ import annotations

from unittest.mock import patch

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.enrollment.models import Enrollment
from apps.domains.exams.models import (
    AnswerKey,
    Exam,
    ExamEnrollment,
    ExamQuestion,
    Sheet,
)
from apps.domains.lectures.models import Lecture, Session
from apps.domains.results.models import ExamAttempt, Result, ResultFact, ResultItem
from apps.domains.results.services.manual_exam_grading import (
    ManualExamGradingError,
    apply_manual_grading,
    build_manual_grading_sheet,
    plan_manual_grading,
)
from apps.domains.results.utils.ranking import compute_exam_rankings
from apps.domains.results.utils.initial_exam_score import load_initial_exam_scores
from apps.domains.results.views.admin_exam_manual_grading_view import (
    AdminExamManualGradingView,
)
from apps.domains.students.models import Student


User = get_user_model()


class ManualExamGradingTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name="Manual Grading",
            code="manual-grading",
            is_active=True,
        )
        self.admin = User.objects.create_user(
            username="manual-grading-admin",
            password="pw1234",
            tenant=self.tenant,
            is_staff=True,
        )
        TenantMembership.ensure_active(
            tenant=self.tenant,
            user=self.admin,
            role="admin",
        )
        self.lecture = Lecture.objects.create(
            tenant=self.tenant,
            title="대수",
            name="대수",
            subject="MATH",
        )
        self.session = Session.objects.create(
            lecture=self.lecture,
            order=1,
            title="1차시",
        )
        student_user = User.objects.create_user(
            username="manual-grading-student",
            password="pw1234",
            tenant=self.tenant,
        )
        student = Student.objects.create(
            tenant=self.tenant,
            user=student_user,
            name="김학생",
            ps_number="MG-001",
            omr_code="00000001",
        )
        self.enrollment = Enrollment.objects.create(
            tenant=self.tenant,
            lecture=self.lecture,
            student=student,
            status="ACTIVE",
        )

    def _exam(
        self,
        *,
        grading_mode: str,
        manual_method: str,
    ) -> tuple[Exam, ExamQuestion, ExamQuestion]:
        exam = Exam.objects.create(
            tenant=self.tenant,
            title="직접 채점 시험",
            exam_type=Exam.ExamType.REGULAR,
            grading_mode=grading_mode,
            manual_grading_method=manual_method,
            max_score=100,
        )
        exam.sessions.add(self.session)
        ExamEnrollment.objects.create(
            exam=exam,
            enrollment=self.enrollment,
        )
        sheet = Sheet.objects.create(
            exam=exam,
            total_questions=2,
            choice_count=(
                2
                if grading_mode == Exam.GradingMode.CHOICE
                else 1
                if grading_mode == Exam.GradingMode.MIXED
                else 0
            ),
            essay_count=(
                0
                if grading_mode == Exam.GradingMode.CHOICE
                else 1
                if grading_mode == Exam.GradingMode.MIXED
                else 2
            ),
        )
        first = ExamQuestion.objects.create(
            sheet=sheet,
            number=1,
            score=40,
            question_kind=(
                ExamQuestion.QuestionKind.CHOICE
                if grading_mode
                in {
                    Exam.GradingMode.CHOICE,
                    Exam.GradingMode.MIXED,
                }
                else ExamQuestion.QuestionKind.ESSAY
            ),
        )
        second = ExamQuestion.objects.create(
            sheet=sheet,
            number=2,
            score=60,
            question_kind=(
                ExamQuestion.QuestionKind.CHOICE
                if grading_mode == Exam.GradingMode.CHOICE
                else ExamQuestion.QuestionKind.ESSAY
            ),
        )
        return exam, first, second

    def test_exam_without_questions_returns_quick_start_sheet(self):
        exam = Exam.objects.create(
            tenant=self.tenant,
            title="문항 없는 시험",
            exam_type=Exam.ExamType.REGULAR,
            grading_mode=Exam.GradingMode.CHOICE,
            manual_grading_method=Exam.ManualGradingMethod.CORRECTNESS,
            max_score=100,
        )
        exam.sessions.add(self.session)
        ExamEnrollment.objects.create(
            exam=exam,
            enrollment=self.enrollment,
        )

        sheet = build_manual_grading_sheet(exam=exam, tenant=self.tenant)

        self.assertFalse(sheet["has_manual_questions"])
        self.assertEqual(sheet["questions"], [])
        self.assertEqual(sheet["exam_max_score"], 100.0)
        self.assertEqual(sheet["question_score_total"], 0)
        self.assertEqual(len(sheet["rows"]), 1)

    def test_sheet_exposes_unordered_choice_and_numeric_answer_types(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.MIXED,
            manual_method=Exam.ManualGradingMethod.SCORE,
        )
        third = ExamQuestion.objects.create(
            sheet=second.sheet,
            number=3,
            score=0,
            question_kind=ExamQuestion.QuestionKind.CHOICE,
        )
        second.sheet.total_questions = 3
        second.sheet.choice_count = 2
        second.sheet.save(
            update_fields=[
                "total_questions",
                "choice_count",
                "updated_at",
            ]
        )
        AnswerKey.objects.create(
            exam=exam,
            answers={
                str(first.id): "2",
                str(second.id): "007",
                str(third.id): "4",
            },
        )

        sheet = build_manual_grading_sheet(exam=exam, tenant=self.tenant)

        self.assertEqual(
            [
                question["answer_type"]
                for question in sheet["questions"]
            ],
            ["choice", "numeric_short_answer", "choice"],
        )

    def test_correctness_preview_does_not_write_and_publish_keeps_review_semantics(
        self,
    ):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN,
            manual_method=Exam.ManualGradingMethod.CORRECTNESS,
        )
        sheet = build_manual_grading_sheet(exam=exam, tenant=self.tenant)
        row = sheet["rows"][0]
        payload = {
            "rows": [
                {
                    "enrollment_id": self.enrollment.id,
                    "expected_version": row["expected_version"],
                    "attendance": "present",
                    "cells": {
                        str(first.id): {"state": "review"},
                        str(second.id): {"state": "incorrect"},
                    },
                }
            ]
        }

        plan = plan_manual_grading(
            exam=exam,
            tenant=self.tenant,
            payload=payload,
        )

        self.assertTrue(plan.can_apply, plan.errors)
        self.assertEqual(plan.rows[0].review_question_numbers, (1,))
        self.assertEqual(plan.rows[0].wrong_question_numbers, (2,))
        self.assertEqual(plan.rows[0].total_score, 40.0)
        self.assertFalse(Result.objects.filter(target_id=exam.id).exists())

        apply_manual_grading(plan=plan)

        result = Result.objects.get(
            target_type="exam",
            target_id=exam.id,
            enrollment=self.enrollment,
        )
        self.assertEqual(float(result.total_score), 40.0)
        review_item = ResultItem.objects.get(result=result, question=first)
        wrong_item = ResultItem.objects.get(result=result, question=second)
        self.assertTrue(review_item.is_correct)
        self.assertTrue(review_item.include_in_wrong_note)
        self.assertFalse(wrong_item.is_correct)
        self.assertTrue(wrong_item.include_in_wrong_note)

    def test_score_mode_accepts_partial_score(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN,
            manual_method=Exam.ManualGradingMethod.SCORE,
        )
        sheet = build_manual_grading_sheet(exam=exam, tenant=self.tenant)
        plan = plan_manual_grading(
            exam=exam,
            tenant=self.tenant,
            payload={
                "rows": [
                    {
                        "enrollment_id": self.enrollment.id,
                        "expected_version": sheet["rows"][0][
                            "expected_version"
                        ],
                        "attendance": "present",
                        "cells": {
                            str(first.id): {"score": 30},
                            str(second.id): {"score": 60},
                        },
                    }
                ]
            },
        )

        self.assertTrue(plan.can_apply, plan.errors)
        self.assertEqual(plan.rows[0].total_score, 90.0)
        self.assertEqual(plan.rows[0].wrong_question_numbers, (1,))

    def test_corrected_first_score_survives_a_representative_retake(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN,
            manual_method=Exam.ManualGradingMethod.SCORE,
        )
        for first_score in (10, 30):
            sheet = build_manual_grading_sheet(exam=exam, tenant=self.tenant)
            plan = plan_manual_grading(exam=exam, tenant=self.tenant, payload={"rows": [{
                "enrollment_id": self.enrollment.id,
                "expected_version": sheet["rows"][0]["expected_version"],
                "attendance": "present",
                "cells": {str(first.id): {"score": first_score}, str(second.id): {"score": 60}},
            }]})
            self.assertTrue(plan.can_apply, plan.errors)
            apply_manual_grading(plan=plan)
            if first_score == 10:
                initial = ExamAttempt.objects.get(exam=exam, attempt_index=1).meta["initial_snapshot"]

        first_attempt = ExamAttempt.objects.get(exam=exam, attempt_index=1)
        self.assertEqual(first_attempt.meta["initial_snapshot"]["submitted_at"], initial["submitted_at"])
        self.assertEqual(first_attempt.meta["initial_snapshot"]["source"], initial["source"])
        first_attempt.is_representative = False
        first_attempt.save(update_fields=["is_representative"])
        retake = ExamAttempt.objects.create(
            exam=exam, enrollment=self.enrollment, attempt_index=2,
            is_retake=True, is_representative=True, status="done",
            meta={"total_score": 100, "max_score": 100},
        )
        Result.objects.filter(target_type="exam", target_id=exam.id, enrollment=self.enrollment).update(
            attempt=retake, total_score=100, max_score=100,
        )
        scores = load_initial_exam_scores(exam_ids=[exam.id], enrollment_ids=[self.enrollment.id])
        self.assertEqual(scores[(exam.id, self.enrollment.id)].total_score, 90)
        self.assertEqual(compute_exam_rankings(exam_id=exam.id, tenant=self.tenant)[self.enrollment.id]["cohort_avg"], 90)

    def _score_rows(self, exam, first, second):
        enrollments = [self.enrollment]
        for index in range(2, 16):
            user = User.objects.create_user(username=f"manual-preview-{index}", tenant=self.tenant)
            student = Student.objects.create(
                tenant=self.tenant, user=user, name=f"Preview {index}",
                ps_number=f"MG-{index:03d}", omr_code=f"{index:08d}",
            )
            enrollment = Enrollment.objects.create(
                tenant=self.tenant, lecture=self.lecture, student=student, status="ACTIVE",
            )
            ExamEnrollment.objects.create(exam=exam, enrollment=enrollment)
            enrollments.append(enrollment)
        return [
            {
                "enrollment_id": enrollment.id,
                "expected_version": None,
                "attendance": "present",
                "cells": {str(first.id): {"score": index + 10}, str(second.id): {"score": 50}},
            }
            for index, enrollment in enumerate(enrollments)
        ]

    def test_single_correction_does_not_rewrite_other_students_progress(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN, manual_method=Exam.ManualGradingMethod.SCORE,
        )
        rows = self._score_rows(exam, first, second)
        progress = django_apps.get_model("progress", "SessionProgress").objects.filter(session=self.session)

        def submit(changes, **options):
            payload = {"rows": changes, "apply": True, **options}
            req = APIRequestFactory().post(
                f"/api/v1/results/admin/exams/{exam.pk}/manual-grading/", payload, format="json",
            )
            req.tenant = self.tenant
            force_authenticate(req, user=self.admin)
            with CaptureQueriesContext(connection) as queries, self.captureOnCommitCallbacks(execute=True):
                response = AdminExamManualGradingView.as_view()(req, exam_id=exam.pk)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertTrue(response.data["applied"])
            return len(queries)

        def correct(points, **options):
            result = Result.objects.get(enrollment=self.enrollment, target_id=exam.pk, target_type="exam")
            rows[0]["expected_version"] = result.updated_at.isoformat()
            rows[0]["cells"][str(first.pk)]["score"] = points
            return submit(rows[:1], **options)

        submit(rows[:1])
        single = correct(15)
        submit(rows[1:])
        peers = progress.exclude(enrollment=self.enrollment).order_by("pk")
        snapshot = list(peers.values_list("pk", "updated_at"))
        self.assertEqual(len(snapshot), len(rows) - 1)
        populated = correct(35)
        self.assertLessEqual(populated, single + 2)
        self.assertEqual(list(peers.values_list("pk", "updated_at")), snapshot)
        self.assertEqual(progress.get(enrollment=self.enrollment).exam_aggregate_score, 85)
        correct(30, question_scores={str(first.pk): 35, str(second.pk): 65},
                expected_question_scores={str(first.pk): 40, str(second.pk): 60})
        self.assertNotEqual(list(peers.values_list("pk", "updated_at")), snapshot)

    def test_filtering_to_an_unassigned_row_does_not_enable_session_fallback(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN, manual_method=Exam.ManualGradingMethod.SCORE,
        )
        rows = self._score_rows(exam, first, second)
        django_apps.get_model("enrollment", "SessionEnrollment").objects.create(
            tenant=self.tenant, session=self.session, enrollment=self.enrollment,
        )
        ExamEnrollment.objects.filter(exam=exam, enrollment=self.enrollment).delete()
        rows[0]["enrollment_id"] = str(self.enrollment.pk)
        plan = plan_manual_grading(exam=exam, tenant=self.tenant, payload={"rows": rows[:1]})
        self.assertFalse(plan.can_apply)
        self.assertFalse(plan.rows)
        self.assertEqual(len(build_manual_grading_sheet(exam=exam, tenant=self.tenant)["rows"]), 14)
        # With no explicit roster the existing session fallback still applies.
        ExamEnrollment.objects.filter(exam=exam).delete()
        fallback = plan_manual_grading(exam=exam, tenant=self.tenant, payload={"rows": rows[:1]})
        self.assertTrue(fallback.can_apply, fallback.errors)
        with patch("apps.domains.results.services.manual_exam_grading.dispatch_progress_pipeline") as dispatch:
            with self.captureOnCommitCallbacks(execute=True):
                apply_manual_grading(plan=fallback, user_id=self.admin.pk)
            dispatch.assert_called_once_with(exam_id=exam.pk, enrollment_id=None)

    def test_invalid_student_or_score_cannot_be_coerced_into_a_real_grade(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN, manual_method=Exam.ManualGradingMethod.SCORE,
        )
        for identifier, score in (
            (self.enrollment.pk + 0.5, 20), (True, 20), (self.enrollment.pk, True),
            (self.enrollment.pk, False), (str(2**63), 20), (self.enrollment.pk, 10**400),
        ):
            with self.subTest(enrollment_id=identifier, score=score):
                row = {"enrollment_id": identifier, "cells": {
                    str(first.pk): {"score": score}, str(second.pk): {"score": 50},
                }}
                plan = plan_manual_grading(exam=exam, tenant=self.tenant, payload={"rows": [row]})
                self.assertFalse(plan.can_apply)
                self.assertTrue(plan.errors)

    def test_score_preview_reuses_exam_maximum_and_adjustment_across_rows(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN,
            manual_method=Exam.ManualGradingMethod.SCORE,
        )
        AnswerKey.objects.create(exam=exam, answers={
            "__score_adjustment__": {"subjective": 5},
        })
        rows = self._score_rows(exam, first, second)

        with CaptureQueriesContext(connection) as single_queries:
            single = plan_manual_grading(exam=exam, tenant=self.tenant, payload={"rows": rows[:1]})
        with CaptureQueriesContext(connection) as batch_queries:
            batch = plan_manual_grading(exam=exam, tenant=self.tenant, payload={"rows": rows})

        self.assertTrue(single.can_apply, single.errors)
        self.assertTrue(batch.can_apply, batch.errors)
        self.assertEqual(single.as_payload()["rows"], batch.as_payload()["rows"][:1])
        self.assertEqual([(row.total_score, row.max_score) for row in batch.rows], [
            (65 + index, 105) for index in range(15)
        ])
        self.assertEqual(len(single_queries), len(batch_queries))
        self.assertFalse(Result.objects.filter(target_id=exam.id).exists())

    def test_staff_score_preview_publish_reload_and_invalid_score_recovery(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN,
            manual_method=Exam.ManualGradingMethod.SCORE,
        )
        staff = User.objects.create_user(
            username="manual-grading-assistant",
            password="pw1234",
            tenant=self.tenant,
        )
        TenantMembership.ensure_active(
            tenant=self.tenant, user=staff, role="staff",
        )
        factory = APIRequestFactory()
        view = AdminExamManualGradingView.as_view()

        def request(method, payload=None):
            make_request = getattr(factory, method)
            raw = make_request(
                f"/api/v1/results/admin/exams/{exam.id}/manual-grading/",
                data=payload,
                format="json",
            )
            raw.tenant = self.tenant
            force_authenticate(raw, user=staff)
            return view(raw, exam_id=exam.id)

        sheet = request("get")
        self.assertEqual(sheet.status_code, 200)
        row = {
            "enrollment_id": self.enrollment.id,
            "expected_version": sheet.data["rows"][0]["expected_version"],
            "attendance": "present",
            "cells": {
                str(first.id): {"score": 30.5},
                str(second.id): {"score": 60},
            },
        }
        preview = request("post", {"rows": [row], "apply": False})
        self.assertEqual(preview.status_code, 200)
        self.assertTrue(preview.data["ok"], preview.data)
        self.assertEqual(preview.data["rows"][0]["total_score"], 90.5)
        self.assertFalse(Result.objects.filter(target_id=exam.id).exists())

        applied = request("post", {"rows": [row], "apply": True})
        self.assertEqual(applied.status_code, 200, applied.data)
        self.assertTrue(applied.data["applied"])
        result = Result.objects.get(target_type="exam", target_id=exam.id)
        self.assertEqual(result.total_score, 90.5)
        self.assertEqual(result.attempt.status, "done")
        reloaded = request("get")
        saved_row = reloaded.data["rows"][0]
        self.assertEqual(saved_row["cells"][str(first.id)]["score"], 30.5)
        self.assertEqual(saved_row["cells"][str(second.id)]["score"], 60)

        row["expected_version"] = saved_row["expected_version"]
        row["cells"][str(second.id)]["score"] = 61
        rejected = request("post", {"rows": [row], "apply": True})
        self.assertEqual(rejected.status_code, 400)
        self.assertFalse(rejected.data["ok"])
        result.refresh_from_db()
        self.assertEqual(result.total_score, 90.5)
        self.assertEqual(result.updated_at.isoformat(), row["expected_version"])

        row["cells"][str(first.id)]["score"] = 0
        row["cells"][str(second.id)]["score"] = 60
        recovered = request("post", {"rows": [row], "apply": True})
        self.assertEqual(recovered.status_code, 200, recovered.data)
        result.refresh_from_db()
        self.assertEqual(result.total_score, 60)
        reloaded = request("get")
        self.assertEqual(reloaded.data["rows"][0]["cells"][str(first.id)]["score"], 0)

    def test_publish_batches_questions_and_only_appends_changed_facts(self):
        exam, first, _ = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN,
            manual_method=Exam.ManualGradingMethod.SCORE,
        )
        sheet = first.sheet
        sheet.total_questions = sheet.essay_count = 25
        sheet.save()
        sheet.questions.all().update(score=4)
        ExamQuestion.objects.bulk_create([
            ExamQuestion(sheet=sheet, number=n, score=4, question_kind=ExamQuestion.QuestionKind.ESSAY)
            for n in range(3, 26)
        ])
        cells = {str(q.pk): {"score": 4} for q in sheet.questions.all()}
        row = {"enrollment_id": self.enrollment.pk, "expected_version": None, "cells": cells}
        counts = []
        for stage in ("initial", "correction", "repeat"):
            plan = plan_manual_grading(exam=exam, tenant=self.tenant, payload={"rows": [row]})
            self.assertTrue(plan.can_apply, plan.errors)
            with CaptureQueriesContext(connection) as queries:
                apply_manual_grading(plan=plan, user_id=self.admin.pk)
            counts.append(len(queries))
            result = Result.objects.get(target_type="exam", target_id=exam.pk)
            self.assertEqual(result.items.count(), 25)
            self.assertEqual(result.total_score, 100 if stage == "initial" else 98)
            facts = ResultFact.objects.filter(attempt_id=result.attempt_id, source="manual_grid")
            self.assertEqual(facts.count(), 25 if stage == "initial" else 26)
            row["expected_version"] = result.updated_at.isoformat()
            if stage == "initial":
                result.items.filter(question_id=first.pk).update(answer="original")
                cells[str(first.pk)] = {"score": 2}
                original = result.items.get(question_id=first.pk)
            else:
                saved = result.items.get(question_id=first.pk)
                self.assertEqual((saved.pk, saved.answer, saved.score), (original.pk, "original", 2))
                self.assertGreater(saved.updated_at, original.updated_at)
                self.assertEqual(facts.latest("pk").answer, "original")
        self.assertLess(max(counts), 60, counts)

    def test_score_publish_preserves_repeating_decimal_question_maximum(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN,
            manual_method=Exam.ManualGradingMethod.SCORE,
        )
        first.score = 100 / 6
        second.score = 100 - first.score
        first.save(update_fields=["score"])
        second.save(update_fields=["score"])
        sheet = build_manual_grading_sheet(exam=exam, tenant=self.tenant)
        payload = {
            "rows": [{
                "enrollment_id": self.enrollment.id,
                "expected_version": sheet["rows"][0]["expected_version"],
                "attendance": "present",
                "cells": {
                    str(question["question_id"]): {"score": round(question["max_score"], 4)}
                    for question in sheet["questions"]
                },
            }],
        }
        rounded = plan_manual_grading(exam=exam, tenant=self.tenant, payload=payload)
        self.assertFalse(rounded.can_apply)
        self.assertEqual(rounded.errors[0]["field"], "question_1")
        self.assertFalse(Result.objects.filter(target_id=exam.id).exists())

        payload["rows"][0]["cells"] = {
            str(question["question_id"]): {"score": question["max_score"]}
            for question in sheet["questions"]
        }
        exact = plan_manual_grading(exam=exam, tenant=self.tenant, payload=payload)
        self.assertTrue(exact.can_apply, exact.errors)
        apply_manual_grading(plan=exact, user_id=self.admin.id)
        result = Result.objects.get(target_type="exam", target_id=exam.id)
        self.assertEqual(result.total_score, 100)
        reloaded = build_manual_grading_sheet(exam=exam, tenant=self.tenant)
        self.assertEqual(reloaded["rows"][0]["cells"][str(first.id)]["score"], first.score)
        first.refresh_from_db()
        self.assertEqual(first.score, 100 / 6)

    def test_explicit_fractional_weight_edit_persists_and_rejects_stale_snapshot(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN,
            manual_method=Exam.ManualGradingMethod.SCORE,
        )
        first.score = 100 / 6
        second.score = 100 - first.score
        first.save(update_fields=["score"])
        second.save(update_fields=["score"])
        original = first.score
        payload = {
            "question_scores": {str(first.id): 16.6667},
            "expected_question_scores": {str(first.id): original},
            "rows": [{
                "enrollment_id": self.enrollment.id,
                "expected_version": None,
                "attendance": "present",
                "cells": {
                    str(first.id): {"score": 16.6667},
                    str(second.id): {"score": second.score},
                },
            }],
        }
        plan = plan_manual_grading(exam=exam, tenant=self.tenant, payload=payload)
        self.assertTrue(plan.can_apply, plan.errors)
        self.assertEqual(plan.question_score_updates, {first.id: 16.6667})
        # A concurrent sub-millipoint edit must not be silently overwritten.
        first.score = original + 0.00001
        first.save(update_fields=["score"])
        stale = plan_manual_grading(exam=exam, tenant=self.tenant, payload=payload)
        self.assertFalse(stale.can_apply)
        self.assertIn("다른 화면에서 변경", str(stale.errors))
        with self.assertRaisesMessage(ManualExamGradingError, "다른 화면에서 변경"):
            apply_manual_grading(plan=plan, user_id=self.admin.id)
        self.assertFalse(Result.objects.filter(target_id=exam.id).exists())
        first.score = original
        first.save(update_fields=["score"])
        fresh = plan_manual_grading(exam=exam, tenant=self.tenant, payload=payload)
        apply_manual_grading(plan=fresh, user_id=self.admin.id)
        first.refresh_from_db()
        self.assertEqual(first.score, 16.6667)
        reloaded = build_manual_grading_sheet(exam=exam, tenant=self.tenant)
        self.assertEqual(reloaded["questions"][0]["max_score"], 16.6667)
        self.assertEqual(reloaded["rows"][0]["cells"][str(first.id)]["score"], 16.6667)
        self.assertEqual(Result.objects.get(target_id=exam.id).total_score, 100)

    def test_mixed_exam_preserves_omr_choice_item(self):
        exam, choice, essay = self._exam(
            grading_mode=Exam.GradingMode.MIXED,
            manual_method=Exam.ManualGradingMethod.SCORE,
        )
        result = Result.objects.create(
            target_type="exam",
            target_id=exam.id,
            enrollment=self.enrollment,
            total_score=40,
            max_score=100,
            objective_score=40,
        )
        ResultItem.objects.create(
            result=result,
            question=choice,
            answer="2",
            is_correct=True,
            score=40,
            max_score=40,
            source="omr",
        )
        sheet = build_manual_grading_sheet(exam=exam, tenant=self.tenant)
        plan = plan_manual_grading(
            exam=exam,
            tenant=self.tenant,
            payload={
                "rows": [
                    {
                        "enrollment_id": self.enrollment.id,
                        "expected_version": sheet["rows"][0][
                            "expected_version"
                        ],
                        "attendance": "present",
                        "cells": {str(essay.id): {"score": 50}},
                    }
                ]
            },
        )

        self.assertTrue(plan.can_apply, plan.errors)
        apply_manual_grading(plan=plan)

        result.refresh_from_db()
        self.assertEqual(float(result.objective_score), 40.0)
        self.assertEqual(float(result.total_score), 90.0)
        self.assertEqual(
            ResultItem.objects.get(result=result, question=choice).source,
            "omr",
        )

    def test_choice_exam_is_read_only_and_keeps_omr_as_correction_source(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.CHOICE,
            manual_method=Exam.ManualGradingMethod.CORRECTNESS,
        )
        result = Result.objects.create(
            target_type="exam",
            target_id=exam.id,
            enrollment=self.enrollment,
            total_score=0,
            max_score=100,
            objective_score=0,
        )
        ResultItem.objects.create(
            result=result,
            question=first,
            answer="3",
            is_correct=False,
            score=0,
            max_score=40,
            source="omr",
        )
        ResultItem.objects.create(
            result=result,
            question=second,
            answer="4",
            is_correct=False,
            score=0,
            max_score=60,
            source="omr",
        )

        sheet = build_manual_grading_sheet(exam=exam, tenant=self.tenant)

        self.assertFalse(sheet["has_manual_questions"])
        self.assertTrue(
            all(not question["editable"] for question in sheet["questions"])
        )
        self.assertEqual(
            sheet["rows"][0]["cells"][str(first.id)]["state"],
            "incorrect",
        )

        payload = {
            "question_scores": {
                str(first.id): 30,
                str(second.id): 70,
            },
            "expected_question_scores": {
                str(first.id): 40,
                str(second.id): 60,
            },
            "rows": [
                {
                    "enrollment_id": self.enrollment.id,
                    "expected_version": sheet["rows"][0]["expected_version"],
                    "attendance": "present",
                    "cells": {
                        str(first.id): {"state": "correct"},
                        str(second.id): {"state": "incorrect"},
                    },
                }
            ],
        }
        plan = plan_manual_grading(
            exam=exam,
            tenant=self.tenant,
            payload=payload,
        )

        self.assertFalse(plan.can_apply)
        self.assertIn("OMR 채점 대상", str(plan.errors))
        first_item = ResultItem.objects.get(result=result, question=first)
        second_item = ResultItem.objects.get(result=result, question=second)
        self.assertEqual(first_item.answer, "3")
        self.assertEqual(second_item.answer, "4")
        self.assertFalse(first_item.is_correct)
        self.assertFalse(second_item.is_correct)
        self.assertEqual(first_item.source, "omr")
        self.assertEqual(second_item.source, "omr")
        self.assertEqual((float(first.score), float(second.score)), (40.0, 60.0))
        self.assertEqual(float(result.total_score), 0.0)

    def test_question_score_changes_must_keep_exam_total(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN,
            manual_method=Exam.ManualGradingMethod.CORRECTNESS,
        )
        sheet = build_manual_grading_sheet(exam=exam, tenant=self.tenant)

        plan = plan_manual_grading(
            exam=exam,
            tenant=self.tenant,
            payload={
                "question_scores": {
                    str(first.id): 20,
                    str(second.id): 60,
                },
                "expected_question_scores": {
                    str(first.id): 40,
                    str(second.id): 60,
                },
                "rows": [
                    {
                        "enrollment_id": self.enrollment.id,
                        "expected_version": sheet["rows"][0][
                            "expected_version"
                        ],
                        "attendance": "present",
                        "cells": {
                            str(first.id): {"state": "correct"},
                            str(second.id): {"state": "correct"},
                        },
                    }
                ],
            },
        )

        self.assertFalse(plan.can_apply)
        self.assertIn("시험 만점 100점", str(plan.errors))

    def test_publish_rejects_stale_question_score(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN,
            manual_method=Exam.ManualGradingMethod.CORRECTNESS,
        )
        sheet = build_manual_grading_sheet(exam=exam, tenant=self.tenant)
        plan = plan_manual_grading(
            exam=exam,
            tenant=self.tenant,
            payload={
                "question_scores": {
                    str(first.id): 30,
                    str(second.id): 70,
                },
                "expected_question_scores": {
                    str(first.id): 40,
                    str(second.id): 60,
                },
                "rows": [
                    {
                        "enrollment_id": self.enrollment.id,
                        "expected_version": sheet["rows"][0][
                            "expected_version"
                        ],
                        "attendance": "present",
                        "cells": {
                            str(first.id): {"state": "correct"},
                            str(second.id): {"state": "incorrect"},
                        },
                    }
                ],
            },
        )
        self.assertTrue(plan.can_apply, plan.errors)
        first.score = 35
        first.save(update_fields=["score", "updated_at"])

        with self.assertRaisesRegex(
            ManualExamGradingError,
            "다른 화면에서 변경",
        ):
            apply_manual_grading(plan=plan)

        second.refresh_from_db()
        self.assertEqual(float(second.score), 60.0)

    def test_publish_rejects_stale_result_version(self):
        exam, first, second = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN,
            manual_method=Exam.ManualGradingMethod.CORRECTNESS,
        )
        sheet = build_manual_grading_sheet(exam=exam, tenant=self.tenant)
        plan = plan_manual_grading(
            exam=exam,
            tenant=self.tenant,
            payload={
                "rows": [
                    {
                        "enrollment_id": self.enrollment.id,
                        "expected_version": sheet["rows"][0][
                            "expected_version"
                        ],
                        "attendance": "present",
                        "cells": {
                            str(first.id): {"state": "correct"},
                            str(second.id): {"state": "correct"},
                        },
                    }
                ]
            },
        )
        Result.objects.create(
            target_type="exam",
            target_id=exam.id,
            enrollment=self.enrollment,
            total_score=0,
            max_score=100,
        )

        with self.assertRaises(ManualExamGradingError):
            apply_manual_grading(plan=plan)

    def test_absent_row_round_trips_without_cells_or_ranking(self):
        exam, _, _ = self._exam(
            grading_mode=Exam.GradingMode.WRITTEN,
            manual_method=Exam.ManualGradingMethod.CORRECTNESS,
        )
        sheet = build_manual_grading_sheet(exam=exam, tenant=self.tenant)
        ClinicLink = django_apps.get_model("progress", "ClinicLink")
        clinic_link = ClinicLink.objects.create(
            tenant=self.tenant,
            enrollment=self.enrollment,
            session=self.session,
            source_type="exam",
            source_id=exam.id,
            reason=ClinicLink.Reason.AUTO_FAILED,
            is_auto=True,
        )

        plan = plan_manual_grading(
            exam=exam,
            tenant=self.tenant,
            payload={
                "rows": [
                    {
                        "enrollment_id": self.enrollment.id,
                        "expected_version": sheet["rows"][0]["expected_version"],
                        "attendance": "absent",
                    }
                ]
            },
        )

        self.assertTrue(plan.can_apply, plan.errors)
        self.assertEqual(plan.as_payload()["not_submitted_count"], 1)
        apply_manual_grading(plan=plan, user_id=self.admin.id)

        result = Result.objects.get(
            target_type="exam",
            target_id=exam.id,
            enrollment=self.enrollment,
        )
        attempt = ExamAttempt.objects.get(id=result.attempt_id)
        self.assertEqual((attempt.meta or {}).get("status"), "NOT_SUBMITTED")
        self.assertFalse(ResultItem.objects.filter(result=result).exists())
        clinic_link.refresh_from_db()
        self.assertEqual(
            clinic_link.resolution_type,
            ClinicLink.ResolutionType.NOT_SUBMITTED,
        )
        self.assertEqual(
            (clinic_link.resolution_evidence or {}).get("user_id"),
            self.admin.id,
        )
        self.assertNotIn(
            self.enrollment.id,
            compute_exam_rankings(exam_id=exam.id, tenant=self.tenant),
        )
        refreshed = build_manual_grading_sheet(exam=exam, tenant=self.tenant)
        self.assertTrue(refreshed["rows"][0]["is_not_submitted"])
