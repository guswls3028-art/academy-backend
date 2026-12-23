from __future__ import annotations

import numpy as np
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import TenantMembership
from apps.core.models.tenant import Tenant
from apps.domains.assets.omr.services.meta_generator import build_omr_meta
from apps.domains.enrollment.models import Enrollment, SessionEnrollment
from apps.domains.exams.models import (
    AnswerKey,
    Exam,
    ExamEnrollment,
    ExamQuestion,
    Sheet,
)
from apps.domains.lectures.models import Lecture, Session
from apps.domains.results.models import (
    ExamAttempt,
    ExamResult,
    Result,
    ResultFact,
    ResultItem,
)
from apps.domains.results.services.answer_matching import answer_matches
from apps.domains.results.services.grading_service import grade_submission
from apps.domains.students.services.creation import create_student_account
from apps.domains.submissions.models import (
    OMRDetectedAnswer,
    OMRRecognitionRun,
    OMRStudentMatch,
    Submission,
    SubmissionAnswer,
)
from apps.domains.submissions.services.ai_omr_result_mapper import apply_omr_ai_result
from apps.domains.submissions.views.submission_view import SubmissionViewSet
from academy.adapters.ai.omr.engine import AnswerDetectConfig, detect_omr_answers_v7
from academy.adapters.ai.omr.identifier import IdentifierConfigV1, detect_identifier_v1
from academy.adapters.ai.omr.warp import (
    _try_contour_warp,
    align_to_a4_landscape,
    rotate_cardinal_cw,
)
from tests.omr.test_omr_full_pipeline import distort
from tests.omr.test_omr_realuse import render_marked_pdf


User = get_user_model()


class OMRTenantRealUseFlowTests(TestCase):
    def test_explicit_cardinal_rotation_changes_input_pixels_clockwise(self):
        image = np.arange(2 * 3 * 3, dtype=np.uint8).reshape((2, 3, 3))

        for degrees, quarter_turns in ((90, -1), (180, -2), (270, -3)):
            with self.subTest(degrees=degrees):
                np.testing.assert_array_equal(
                    rotate_cardinal_cw(image, degrees),
                    np.rot90(image, k=quarter_turns),
                )

    def test_contour_fallback_rejects_narrow_internal_panel(self):
        image = np.ones((3507, 2480, 3), dtype=np.uint8) * 255
        image[2697:2700, 80:2381] = 0
        image[3439:3442, 80:2381] = 0
        image[2697:3442, 80:83] = 0
        image[2697:3442, 2378:2381] = 0

        result = _try_contour_warp(image, 3508, 2480)

        self.assertIsNone(result)

    def test_tenant_one_omr_scan_maps_student_and_grades(self):
        tag = "[E2E-OMR-REALUSE]"

        tenant = Tenant.objects.create(
            account_password_policy={"parent_mode": "phone_last4"},
            name=f"{tag} Tenant",
            code="e2e_omr_realuse_t1",
            is_active=True,
        )
        self.assertGreater(tenant.id, 0)

        staff = User.objects.create_user(
            username="e2e_omr_staff",
            password="test1234",
            tenant=tenant,
            is_staff=True,
            name=f"{tag} Staff",
        )
        TenantMembership.ensure_active(tenant=tenant, user=staff, role="teacher")

        student_result = create_student_account(
            tenant=tenant,
            student_data={
                "ps_number": "E2EOMR001",
                "name": f"{tag} Student",
                "phone": "01012345678",
                "parent_phone": "01087654321",
                "omr_code": "12345678",
                "school_type": "HIGH",
            },
            password="test1234",
        )
        student = student_result.student

        lecture = Lecture.objects.create(
            tenant=tenant,
            title=f"{tag} Lecture",
            name=f"{tag} Lecture",
            subject="MATH",
        )
        session = Session.objects.create(
            lecture=lecture,
            order=1,
            title=f"{tag} Session",
        )
        enrollment = Enrollment.objects.create(
            tenant=tenant,
            student=student,
            lecture=lecture,
            status="ACTIVE",
        )
        SessionEnrollment.objects.create(
            tenant=tenant,
            session=session,
            enrollment=enrollment,
        )

        exam = Exam.objects.create(
            tenant=tenant,
            title=f"{tag} Exam",
            subject="MATH",
            exam_type=Exam.ExamType.REGULAR,
            pass_score=0,
            max_score=100,
            max_attempts=1,
        )
        exam.sessions.add(session)
        ExamEnrollment.objects.create(exam=exam, enrollment=enrollment)

        sheet = Sheet.objects.create(exam=exam, name="MAIN", total_questions=20)
        questions = [
            ExamQuestion.objects.create(sheet=sheet, number=i, score=5)
            for i in range(1, 21)
        ]

        meta = build_omr_meta(question_count=20, n_choices=5)
        marks = {str(i): str(((i - 1) % 5) + 1) for i in range(1, 21)}
        marks["1"] = ["1", "3"]
        id_digits = {i: int(d) for i, d in enumerate("12345678")}

        image = render_marked_pdf(
            meta,
            marks,
            id_digits,
            dpi=200,
            jpeg_quality=70,
        )
        scanned = distort(
            image,
            dpi=200,
            rotation_deg=1.0,
            noise_sigma=5.0,
            rng=np.random.default_rng(20260822),
        )
        align = align_to_a4_landscape(image_bgr=scanned, meta=meta)
        answers = detect_omr_answers_v7(
            image_bgr=align.image,
            meta=meta,
            config=AnswerDetectConfig(),
        )
        identifier = detect_identifier_v1(
            image_bgr=align.image,
            meta=meta,
            cfg=IdentifierConfigV1(),
        )

        self.assertEqual(align.method, "marker_homography")
        self.assertEqual(identifier["status"], "ok")
        self.assertEqual(identifier["identifier"], "12345678")
        q1_answer = next(a for a in answers if a.question_id == 1)
        self.assertEqual(set(q1_answer.detected), {"1", "3"})
        self.assertEqual(q1_answer.marking, "multi")
        self.assertEqual(q1_answer.status, "ok")
        self.assertTrue(all(a.status == "ok" for a in answers if a.question_id != 1))
        for a in answers:
            self.assertTrue(answer_matches(a.detected, marks[str(a.question_id)]))

        answer_key_payload = {str(q.id): marks[str(q.number)] for q in questions}
        answer_key_payload[str(questions[1].id)] = "1|2"
        AnswerKey.objects.create(exam=exam, answers=answer_key_payload)

        submission = Submission.objects.create(
            tenant=tenant,
            user=staff,
            target_type=Submission.TargetType.EXAM,
            target_id=exam.id,
            source=Submission.Source.OMR_SCAN,
            status=Submission.Status.DISPATCHED,
            file_key=f"tenants/{tenant.id}/e2e/omr-realuse.jpg",
        )

        answer_payload = [a.to_dict() for a in answers]
        for item in answer_payload:
            if int(item["question_id"]) == 3:
                item["confidence"] = 0.2
                break

        apply_omr_ai_result(
            {
                "submission_id": submission.id,
                "tenant_id": tenant.id,
                "status": "DONE",
                "version": "v15",
                "aligned": True,
                "alignment_method": align.method,
                "identifier": identifier,
                "answers": answer_payload,
            }
        )

        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.ANSWERS_READY)
        self.assertEqual(submission.enrollment_id, enrollment.id)
        self.assertFalse(submission.meta["manual_review"]["required"])
        self.assertEqual(submission.meta["answer_stats"]["ok"], 20)
        self.assertEqual(submission.meta["answer_stats"]["ambiguous"], 0)

        exam_result = grade_submission(submission.id)
        submission.refresh_from_db()

        self.assertEqual(submission.status, Submission.Status.DONE)
        self.assertEqual(exam_result.total_score, 100)
        self.assertEqual(exam_result.max_score, 100)
        self.assertTrue(exam_result.breakdown["1"]["correct"])
        self.assertEqual(exam_result.breakdown["1"]["correct_answer"], "1,3")
        self.assertTrue(exam_result.breakdown["2"]["correct"])
        self.assertTrue(
            Result.objects.filter(
                target_type="exam",
                target_id=exam.id,
                enrollment_id=enrollment.id,
                total_score=100,
                max_score=100,
            ).exists()
        )
        self.assertEqual(
            ResultFact.objects.filter(
                target_type="exam",
                target_id=exam.id,
                enrollment_id=enrollment.id,
                submission_id=submission.id,
            ).count(),
            20,
        )
        legacy_result = ExamResult.objects.get(submission=submission)
        self.assertEqual(legacy_result.status, ExamResult.Status.FINAL)
        self.assertIsNotNone(legacy_result.finalized_at)

    def test_tenant_one_batch_omr_scans_map_grade_and_hold_unreadable_identifier(self):
        tag = "[E2E-OMR-BATCH]"

        tenant = Tenant.objects.create(
            name=f"{tag} Tenant",
            code="e2e_omr_batch_t1",
            is_active=True,
        )
        self.assertGreater(tenant.id, 0)

        staff = User.objects.create_user(
            username="e2e_omr_batch_staff",
            password="test1234",
            tenant=tenant,
            is_staff=True,
            name=f"{tag} Staff",
        )
        TenantMembership.ensure_active(tenant=tenant, user=staff, role="teacher")

        lecture = Lecture.objects.create(
            tenant=tenant,
            title=f"{tag} Lecture",
            name=f"{tag} Lecture",
            subject="MATH",
        )
        session = Session.objects.create(
            lecture=lecture,
            order=1,
            title=f"{tag} Session",
        )
        exam = Exam.objects.create(
            tenant=tenant,
            title=f"{tag} Exam",
            subject="MATH",
            exam_type=Exam.ExamType.REGULAR,
            pass_score=0,
            max_score=100,
            max_attempts=1,
        )
        exam.sessions.add(session)

        enrollments_by_code = {}
        for code, name in {
            "11150001": "perfect",
            "11110001": "all-wrong",
            "11139992": "unreadable-id",
        }.items():
            student_result = create_student_account(
                tenant=tenant,
                student_data={
                    "ps_number": f"E2EOMR{code}",
                    "name": f"{tag} {name}",
                    "phone": f"010{code}",
                    "parent_phone": "",
                    "omr_code": code,
                    "school_type": "HIGH",
                },
                password="test1234",
            )
            enrollment = Enrollment.objects.create(
                tenant=tenant,
                student=student_result.student,
                lecture=lecture,
                status="ACTIVE",
            )
            SessionEnrollment.objects.create(
                tenant=tenant,
                session=session,
                enrollment=enrollment,
            )
            ExamEnrollment.objects.create(exam=exam, enrollment=enrollment)
            enrollments_by_code[code] = enrollment

        sheet = Sheet.objects.create(exam=exam, name="MAIN", total_questions=20)
        questions = [
            ExamQuestion.objects.create(sheet=sheet, number=i, score=5)
            for i in range(1, 21)
        ]

        answer_key_by_number = {
            "1": ["1", "3"],
            "2": ["2", "3"],
            "3": ["3", "4"],
            **{str(i): "3" for i in range(4, 21)},
        }
        AnswerKey.objects.create(
            exam=exam,
            answers={str(q.id): answer_key_by_number[str(q.number)] for q in questions},
        )

        wrong_marks = {
            "1": ["2", "4"],
            "2": ["1", "4"],
            "3": ["1", "5"],
            **{str(i): "1" for i in range(4, 21)},
        }
        meta = build_omr_meta(question_count=20, n_choices=5)

        cases = [
            {
                "label": "perfect",
                "code": "11150001",
                "marks": answer_key_by_number,
                "id_digits": {i: int(d) for i, d in enumerate("11150001")},
                "expected_status": Submission.Status.ANSWERS_READY,
                "expected_score": 100,
            },
            {
                "label": "all-wrong",
                "code": "11110001",
                "marks": wrong_marks,
                "id_digits": {i: int(d) for i, d in enumerate("11110001")},
                "expected_status": Submission.Status.ANSWERS_READY,
                "expected_score": 0,
            },
            {
                "label": "unreadable-id",
                "code": "11139992",
                "marks": answer_key_by_number,
                "id_digits": {0: 1, 1: 1, 2: 1, 3: 3, 4: 9, 7: 2},
                "expected_status": Submission.Status.NEEDS_IDENTIFICATION,
                "expected_score": None,
            },
        ]

        distortion_rng = np.random.default_rng(20260822)
        for case in cases:
            image = render_marked_pdf(
                meta,
                case["marks"],
                case["id_digits"],
                dpi=200,
                jpeg_quality=70,
            )
            scanned = distort(
                image,
                dpi=200,
                rotation_deg=1.0,
                noise_sigma=5.0,
                rng=distortion_rng,
            )
            align = align_to_a4_landscape(image_bgr=scanned, meta=meta)
            answers = detect_omr_answers_v7(
                image_bgr=align.image,
                meta=meta,
                config=AnswerDetectConfig(),
            )
            identifier = detect_identifier_v1(
                image_bgr=align.image,
                meta=meta,
                cfg=IdentifierConfigV1(),
            )

            self.assertEqual(align.method, "marker_homography")
            self.assertEqual(len(answers), 20)
            if case["expected_status"] == Submission.Status.ANSWERS_READY:
                self.assertEqual(identifier["identifier"], case["code"])
            else:
                self.assertIn(identifier["status"], {"blank", "ambiguous"})
                self.assertTrue(
                    any(
                        digit.get("status") != "ok"
                        for digit in identifier.get("digits", [])
                    )
                )

            submission = Submission.objects.create(
                tenant=tenant,
                user=staff,
                target_type=Submission.TargetType.EXAM,
                target_id=exam.id,
                source=Submission.Source.OMR_SCAN,
                status=Submission.Status.DISPATCHED,
                file_key=f"tenants/{tenant.id}/e2e/{case['label']}.jpg",
            )

            apply_omr_ai_result({
                "submission_id": submission.id,
                "tenant_id": tenant.id,
                "status": "DONE",
                "version": "v15",
                "aligned": True,
                "alignment_method": align.method,
                "identifier": identifier,
                "answers": [a.to_dict() for a in answers],
            })

            submission.refresh_from_db()
            self.assertEqual(submission.status, case["expected_status"])
            self.assertEqual(submission.answers.count(), 20)

            if case["expected_status"] == Submission.Status.NEEDS_IDENTIFICATION:
                self.assertIsNone(submission.enrollment_id)
                self.assertTrue(submission.meta["manual_review"]["required"])
                self.assertIn(
                    "IDENTIFIER_INCOMPLETE",
                    submission.meta["manual_review"]["reasons"],
                )
                self.assertEqual(submission.meta["identifier_status"], "incomplete")
                continue

            enrollment = enrollments_by_code[case["code"]]
            self.assertEqual(submission.enrollment_id, enrollment.id)
            self.assertFalse(submission.meta["manual_review"]["required"])
            self.assertEqual(submission.meta["answer_stats"]["total"], 20)

            exam_result = grade_submission(submission.id)
            submission.refresh_from_db()

            self.assertEqual(submission.status, Submission.Status.DONE)
            self.assertEqual(exam_result.total_score, case["expected_score"])
            self.assertEqual(exam_result.max_score, 100)
            self.assertTrue(
                Result.objects.filter(
                    target_type="exam",
                    target_id=exam.id,
                    enrollment_id=enrollment.id,
                    total_score=case["expected_score"],
                    max_score=100,
                ).exists()
            )


class OMRMapperReviewPolicyTests(TestCase):
    def _make_exam(
        self,
        *,
        answer_key: dict[str, object] | None = None,
        peer_phone: str | None = None,
        phone: str = "01012345678",
        parent_phone: str = "",
        omr_code: str = "12345678",
        create_exam_enrollment: bool = True,
        question_scores: tuple[float, float] = (50, 50),
        extra_answer_key_answers: dict[str, object] | None = None,
    ):
        tenant = Tenant.objects.create(account_password_policy={"parent_mode": "phone_last4"}, name="OMR Policy", code="omr_policy", is_active=True)
        staff = User.objects.create_user(
            username="omr_policy_staff",
            password="test1234",
            tenant=tenant,
            is_staff=True,
        )
        TenantMembership.ensure_active(tenant=tenant, user=staff, role="teacher")

        student_result = create_student_account(
            tenant=tenant,
            student_data={
                "ps_number": "OMRPOL001",
                "name": "OMR 정책 학생",
                "phone": phone,
                "parent_phone": parent_phone,
                "omr_code": omr_code,
                "school_type": "HIGH",
            },
            password="test1234",
        )

        lecture = Lecture.objects.create(
            tenant=tenant,
            title="OMR 정책 강의",
            name="OMR 정책 강의",
            subject="MATH",
        )
        session = Session.objects.create(lecture=lecture, order=1, title="1차시")
        enrollment = Enrollment.objects.create(
            tenant=tenant,
            student=student_result.student,
            lecture=lecture,
            status="ACTIVE",
        )
        SessionEnrollment.objects.create(tenant=tenant, session=session, enrollment=enrollment)

        exam = Exam.objects.create(
            tenant=tenant,
            title="OMR 정책 시험",
            subject="MATH",
            exam_type=Exam.ExamType.REGULAR,
            pass_score=0,
            max_score=100,
            max_attempts=1,
        )
        exam.sessions.add(session)
        if create_exam_enrollment:
            ExamEnrollment.objects.create(exam=exam, enrollment=enrollment)

        if peer_phone:
            peer_result = create_student_account(
                tenant=tenant,
                student_data={
                    "ps_number": "OMRPOL002",
                    "name": "OMR 경쟁 학생",
                    "phone": peer_phone,
                    "parent_phone": "",
                    "omr_code": peer_phone[-8:],
                    "school_type": "HIGH",
                },
                password="test1234",
            )
            peer_enrollment = Enrollment.objects.create(
                tenant=tenant,
                student=peer_result.student,
                lecture=lecture,
                status="ACTIVE",
            )
            SessionEnrollment.objects.create(tenant=tenant, session=session, enrollment=peer_enrollment)
            ExamEnrollment.objects.create(exam=exam, enrollment=peer_enrollment)

        sheet = Sheet.objects.create(exam=exam, name="MAIN", total_questions=2)
        questions = [
            ExamQuestion.objects.create(
                sheet=sheet,
                number=i,
                score=question_scores[i - 1],
            )
            for i in range(1, 3)
        ]
        answers = answer_key or {str(questions[0].id): "1", str(questions[1].id): "2"}
        if extra_answer_key_answers:
            answers = {**answers, **extra_answer_key_answers}
        AnswerKey.objects.create(
            exam=exam,
            answers=answers,
        )
        submission = Submission.objects.create(
            tenant=tenant,
            user=staff,
            target_type=Submission.TargetType.EXAM,
            target_id=exam.id,
            source=Submission.Source.OMR_SCAN,
            status=Submission.Status.DISPATCHED,
            file_key=f"tenants/{tenant.id}/omr/policy.jpg",
        )
        return tenant, exam, enrollment, submission

    def test_terminal_rejection_or_error_does_not_persist_answers_or_match_student(self):
        tenant, exam, enrollment, submission = self._make_exam()
        for status, error in (("FAILED", "failed"), ("REJECTED_BAD_INPUT", None), ("DONE", "worker error")):
            with self.subTest(status=status, error=error):
                submission.status = Submission.Status.DISPATCHED
                submission.meta = {}
                submission.error_message = ""
                submission.save(update_fields=["status", "meta", "error_message"])
                payload = {
                    "submission_id": submission.id,
                    "tenant_id": tenant.id,
                    "version": "v15",
                    "status": status,
                    "error": error,
                    "aligned": True,
                    "identifier": {"status": "ok", "identifier": "12345678"},
                    "answers": [
                        {"question_id": 1, "detected": ["1"], "status": "ok", "confidence": 0.99},
                    ],
                }
                self.assertEqual(apply_omr_ai_result(payload), submission.id)
                submission.refresh_from_db()
                self.assertEqual(submission.status, Submission.Status.FAILED)
                self.assertEqual(submission.meta["ai_result"]["status"], status)
                self.assertEqual(submission.error_message, error or "AI worker failed")
                self.assertIsNone(submission.enrollment_id)
                self.assertFalse(submission.answers.exists())
                self.assertFalse(OMRRecognitionRun.objects.filter(submission=submission).exists())
                self.assertFalse(Result.objects.filter(target_id=exam.id, enrollment=enrollment).exists())

    def test_terminal_rejection_preserves_completed_submission_and_rejects_other_tenant(self):
        tenant, exam, enrollment, submission = self._make_exam()
        payload = {
            "submission_id": submission.id,
            "tenant_id": tenant.id + 10000,
            "version": "v15",
            "status": "REJECTED_BAD_INPUT",
            "error": "invalid input",
            "answers": [
                {"question_id": 1, "detected": ["1"], "status": "ok", "confidence": 0.99},
            ],
        }
        self.assertIsNone(apply_omr_ai_result(payload))
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.DISPATCHED)
        self.assertNotIn("ai_result", submission.meta or {})

        submission.status = Submission.Status.DONE
        submission.enrollment = enrollment
        submission.save(update_fields=["status", "enrollment"])
        result = Result.objects.create(
            target_type="exam", target_id=exam.id, enrollment=enrollment,
            total_score=45, max_score=100,
        )
        payload["tenant_id"] = tenant.id
        for status in ("FAILED", "REJECTED_BAD_INPUT", "DONE"):
            with self.subTest(late_status=status):
                payload["status"] = status
                self.assertEqual(apply_omr_ai_result(payload), submission.id)
                submission.refresh_from_db()
                result.refresh_from_db()
                self.assertEqual(submission.status, Submission.Status.DONE)
                self.assertEqual(result.total_score, 45)
                self.assertFalse(submission.answers.exists())
                self.assertNotIn("ai_result", submission.meta or {})

    def test_foreign_malformed_callback_cannot_mark_submission_for_review(self):
        tenant, _exam, _enrollment, submission = self._make_exam()
        before = Submission.objects.filter(pk=submission.pk).values().get()
        for callback_tenant in (tenant.id + 10000, None, "", 0, "invalid", True, tenant.id + 0.5):
            with self.subTest(callback_tenant=callback_tenant):
                returned = apply_omr_ai_result({
                    "submission_id": submission.id,
                    "tenant_id": callback_tenant,
                    "status": "DONE",
                    "version": "unknown-worker-version",
                    "answers": [],
                })
                self.assertIsNone(returned)
                self.assertEqual(
                    Submission.objects.filter(pk=submission.pk).values().get(), before,
                )
        self.assertFalse(OMRRecognitionRun.objects.filter(submission=submission).exists())

    def _make_two_student_legacy_exam(self):
        tenant, exam, first, submission = self._make_exam(peer_phone="01099887766")
        second = Enrollment.objects.get(tenant=tenant, lecture=first.lecture, student__phone="01099887766")
        ExamEnrollment.objects.filter(exam=exam).delete()
        other = Submission.objects.create(
            tenant=tenant, user=submission.user, target_type="exam", target_id=exam.id,
            source=Submission.Source.OMR_SCAN, status=Submission.Status.DISPATCHED,
            file_key=f"tenants/{tenant.id}/omr/second.jpg",
        )
        return tenant, exam, ((first, submission), (second, other))

    def test_two_sequential_legacy_scans_both_match_grade_and_publish(self):
        tenant, exam, pairs = self._make_two_student_legacy_exam()
        for enrollment, submission in pairs:
            apply_omr_ai_result({
                "submission_id": submission.id, "tenant_id": tenant.id,
                "status": "DONE", "version": "v15", "aligned": True,
                "identifier": {"status": "ok", "identifier": enrollment.student.omr_code},
                "answers": [
                    {"question_id": 1, "detected": ["1"], "status": "ok", "confidence": 0.99},
                    {"question_id": 2, "detected": ["2"], "status": "ok", "confidence": 0.99},
                ],
            })
            submission.refresh_from_db()
            self.assertEqual(submission.enrollment_id, enrollment.id)
            self.assertEqual(submission.status, Submission.Status.ANSWERS_READY)
            grade_submission(submission.id)
            submission.refresh_from_db()
            self.assertEqual(submission.status, Submission.Status.DONE)
            self.assertEqual(Result.objects.get(target_type="exam", target_id=exam.id, enrollment=enrollment).total_score, 100)

    def test_two_sequential_manual_matches_preserve_other_legacy_candidates(self):
        tenant, exam, pairs = self._make_two_student_legacy_exam()
        questions = list(ExamQuestion.objects.filter(sheet__exam=exam).order_by("number"))
        for enrollment, submission in pairs:
            request = APIRequestFactory().post("/submissions/manual-edit/", {
                "identifier": {"enrollment_id": enrollment.id},
                "answers": [{"question_id": question.id, "answer": str(question.number)} for question in questions],
            }, format="json")
            request.tenant = tenant
            force_authenticate(request, user=submission.user)
            response = SubmissionViewSet.as_view({"post": "manual_edit"})(request, pk=submission.id)
            self.assertEqual(response.status_code, 200, response.data)
            submission.refresh_from_db()
            self.assertEqual(submission.status, Submission.Status.DONE)
            self.assertEqual(Result.objects.get(target_type="exam", target_id=exam.id, enrollment=enrollment).total_score, 100)

    def test_invalid_manual_answers_do_not_materialize_legacy_roster(self):
        tenant, exam, enrollment, submission = self._make_exam(create_exam_enrollment=False)
        before = Submission.objects.filter(pk=submission.pk).values().get()
        for answers in ({"bad": "shape"}, {}, "", False, ["bad row"], [{}], [{"question_id": 999999, "answer": "1"}]):
            with self.subTest(answers=answers):
                request = APIRequestFactory().post("/submissions/manual-edit/", {
                    "identifier": {"enrollment_id": enrollment.id}, "answers": answers,
                }, format="json")
                request.tenant = tenant
                force_authenticate(request, user=submission.user)
                response = SubmissionViewSet.as_view({"post": "manual_edit"})(request, pk=submission.id)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertFalse(ExamEnrollment.objects.filter(exam=exam).exists())
                self.assertFalse(submission.answers.exists())
                self.assertEqual(Submission.objects.filter(pk=submission.pk).values().get(), before)

    def test_malformed_late_callback_preserves_completed_and_archived_submissions(self):
        tenant, _exam, enrollment, submission = self._make_exam()
        for state in (
            Submission.Status.DONE, Submission.Status.SUPERSEDED, Submission.Status.FAILED,
        ):
            with self.subTest(state=state):
                submission.status = state
                submission.enrollment = enrollment
                submission.meta = {"manual_edits": [{"note": "teacher confirmed"}]}
                if state == Submission.Status.FAILED:
                    submission.meta["discarded"] = {"reason": "wrong_upload"}
                submission.save(update_fields=["status", "enrollment", "meta"])
                before = Submission.objects.filter(pk=submission.pk).values().get()
                returned = apply_omr_ai_result({
                    "submission_id": submission.id,
                    "tenant_id": tenant.id,
                    "status": "DONE",
                    "version": "unknown-worker-version",
                    "answers": [],
                })
                self.assertEqual(returned, None if state == Submission.Status.FAILED else submission.id)
                self.assertEqual(
                    Submission.objects.filter(pk=submission.pk).values().get(), before,
                )

    def test_valid_late_callback_cannot_restore_a_discarded_scan(self):
        tenant, _exam, _enrollment, submission = self._make_exam()
        submission.status = Submission.Status.FAILED
        submission.error_message = "discarded:wrong_upload"
        submission.meta = {"discarded": {"reason": "wrong_upload"}}
        submission.save(update_fields=["status", "error_message", "meta"])
        before = Submission.objects.filter(pk=submission.pk).values().get()
        apply_omr_ai_result({
            "submission_id": submission.id,
            "tenant_id": tenant.id,
            "status": "DONE",
            "version": "v15",
            "aligned": True,
            "identifier": {"status": "ok", "identifier": "12345678"},
            "answers": [
                {"question_id": 1, "detected": ["1"], "status": "ok", "confidence": 0.99},
                {"question_id": 2, "detected": ["2"], "status": "ok", "confidence": 0.99},
            ],
        })
        self.assertEqual(
            Submission.objects.filter(pk=submission.pk).values().get(), before,
        )
        self.assertFalse(submission.answers.exists())
        self.assertFalse(OMRRecognitionRun.objects.filter(submission=submission).exists())

    def test_invalid_nonempty_hydration_cannot_change_completed_submission(self):
        tenant, _exam, enrollment, submission = self._make_exam()
        submission.status = Submission.Status.DONE
        submission.enrollment = enrollment
        submission.meta = {"manual_edits": [{"note": "confirmed"}]}
        submission.save(update_fields=["status", "enrollment", "meta"])
        before = Submission.objects.filter(pk=submission.pk).values().get()
        for version, answers in (
            ("unknown-worker-version", [{"question_id": 1, "detected": ["1"]}]),
            ("v15", ["invalid-answer-row"]),
        ):
            with self.subTest(version=version, answers=answers):
                self.assertIsNone(apply_omr_ai_result({
                    "submission_id": submission.id, "tenant_id": tenant.id,
                    "status": "DONE", "version": version, "answers": answers,
                }))
                self.assertEqual(Submission.objects.filter(pk=submission.pk).values().get(), before)
                self.assertFalse(submission.answers.exists())

    def test_session_candidate_without_exam_enrollment_matches_parent_tail_and_creates_exam_enrollment(self):
        tenant, exam, enrollment, submission = self._make_exam(
            phone="01011112222",
            parent_phone="01033334444",
            omr_code="55556666",
            create_exam_enrollment=False,
        )

        apply_omr_ai_result({
            "submission_id": submission.id,
            "tenant_id": tenant.id,
            "status": "DONE",
            "version": "v15",
            "aligned": True,
            "identifier": {"status": "ok", "identifier": "33334444"},
            "answers": [
                {"question_id": 1, "detected": ["1"], "status": "ok", "marking": "single", "confidence": 0.99},
                {"question_id": 2, "detected": ["2"], "status": "ok", "marking": "single", "confidence": 0.99},
            ],
        })

        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.ANSWERS_READY)
        self.assertEqual(submission.enrollment_id, enrollment.id)
        self.assertEqual(submission.meta["identifier_status"], "matched")
        self.assertFalse(submission.meta["manual_review"]["required"])
        self.assertTrue(
            OMRRecognitionRun.objects.filter(submission=submission).exists()
        )
        self.assertEqual(
            OMRDetectedAnswer.objects.filter(submission=submission).count(),
            2,
        )
        current_match = OMRStudentMatch.objects.get(
            submission=submission,
            is_current=True,
        )
        self.assertEqual(current_match.status, OMRStudentMatch.Status.CONFIRMED)
        self.assertEqual(
            current_match.method,
            OMRStudentMatch.Method.AUTO_IDENTIFIER,
        )
        self.assertTrue(
            ExamEnrollment.objects.filter(exam=exam, enrollment=enrollment).exists()
        )

    def test_session_candidate_without_exam_enrollment_matches_omr_code_and_creates_exam_enrollment(self):
        tenant, exam, enrollment, submission = self._make_exam(
            phone="01011112222",
            parent_phone="01033334444",
            omr_code="82378990",
            create_exam_enrollment=False,
        )

        apply_omr_ai_result({
            "submission_id": submission.id,
            "tenant_id": tenant.id,
            "status": "DONE",
            "version": "v15",
            "aligned": True,
            "identifier": {"status": "ok", "identifier": "82378990"},
            "answers": [
                {"question_id": 1, "detected": ["1"], "status": "ok", "marking": "single", "confidence": 0.99},
                {"question_id": 2, "detected": ["2"], "status": "ok", "marking": "single", "confidence": 0.99},
            ],
        })

        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.ANSWERS_READY)
        self.assertEqual(submission.enrollment_id, enrollment.id)
        self.assertEqual(submission.meta["identifier_status"], "matched")
        self.assertFalse(submission.meta["manual_review"]["required"])
        self.assertTrue(
            ExamEnrollment.objects.filter(exam=exam, enrollment=enrollment).exists()
        )

    def test_zero_question_scores_fallback_to_exam_max_and_blank_extra_answer_keys_are_ignored(self):
        tenant, _exam, enrollment, submission = self._make_exam(
            question_scores=(0, 0),
            extra_answer_key_answers={"999999": ""},
        )

        apply_omr_ai_result({
            "submission_id": submission.id,
            "tenant_id": tenant.id,
            "status": "DONE",
            "version": "v15",
            "aligned": True,
            "identifier": {"status": "ok", "identifier": "12345678"},
            "answers": [
                {"question_id": 1, "detected": ["1"], "status": "ok", "marking": "single", "confidence": 0.99},
                {"question_id": 2, "detected": ["2"], "status": "ok", "marking": "single", "confidence": 0.99},
            ],
        })

        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.ANSWERS_READY)
        self.assertEqual(submission.enrollment_id, enrollment.id)

        result = grade_submission(submission.id)

        self.assertEqual(result.total_score, 100)
        self.assertEqual(result.max_score, 100)

    def test_late_ai_result_hydrates_answers_after_manual_student_match(self):
        tenant, _exam, enrollment, submission = self._make_exam(
            question_scores=(0, 0),
        )
        submission.enrollment_id = enrollment.id
        submission.status = Submission.Status.DONE
        submission.meta = {
            "identifier_status": "matched",
            "manual_review": {"required": False},
            "manual_edits": [{"updated_answers_count": 0}],
        }
        submission.save(update_fields=["enrollment_id", "status", "meta", "updated_at"])

        apply_omr_ai_result({
            "submission_id": submission.id,
            "tenant_id": tenant.id,
            "status": "DONE",
            "version": "v15",
            "aligned": True,
            "identifier": {"status": "blank", "identifier": None, "raw_identifier": "????????"},
            "answers": [
                {"question_id": 1, "detected": ["1"], "status": "ok", "marking": "single", "confidence": 0.99},
                {"question_id": 2, "detected": ["2"], "status": "ok", "marking": "single", "confidence": 0.99},
            ],
        })

        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.ANSWERS_READY)
        self.assertEqual(submission.enrollment_id, enrollment.id)
        self.assertEqual(submission.answers.count(), 2)
        self.assertEqual(submission.meta["answer_stats"]["ok"], 2)
        self.assertFalse(submission.meta["manual_review"]["required"])

        result = grade_submission(submission.id)
        self.assertEqual(result.total_score, 100)
        self.assertEqual(result.max_score, 100)

    def test_manual_student_match_without_answers_does_not_grade_zero(self):
        tenant, exam, enrollment, submission = self._make_exam()
        request = APIRequestFactory().post(
            f"/submissions/submissions/{submission.id}/manual-edit/",
            {
                "identifier": {"enrollment_id": enrollment.id},
                "answers": [],
                "note": "student matched first",
            },
            format="json",
        )
        request.tenant = tenant
        force_authenticate(request, user=submission.user)
        response = SubmissionViewSet.as_view({"post": "manual_edit"})(
            request,
            pk=submission.id,
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["graded"])
        self.assertIn("answers", response.data["readiness"]["missing"])
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.DISPATCHED)
        self.assertEqual(submission.enrollment_id, enrollment.id)
        self.assertFalse(
            SubmissionAnswer.objects.filter(submission=submission).exists()
        )
        self.assertFalse(
            Result.objects.filter(
                target_type="exam",
                target_id=exam.id,
                enrollment_id=enrollment.id,
            ).exists()
        )
        current_match = OMRStudentMatch.objects.get(
            submission=submission,
            is_current=True,
        )
        self.assertEqual(current_match.status, OMRStudentMatch.Status.CONFIRMED)
        self.assertEqual(current_match.method, OMRStudentMatch.Method.MANUAL)

    def test_incomplete_identifier_manual_match_regrades_and_persists(self):
        tenant, exam, enrollment, submission = self._make_exam()
        from datetime import timedelta

        from django.utils import timezone as dj_tz

        exam.close_at = dj_tz.now() - timedelta(minutes=1)
        exam.save(update_fields=["close_at", "updated_at"])
        questions = list(
            ExamQuestion.objects.filter(sheet__exam=exam).order_by("number")
        )
        apply_omr_ai_result(
            {
                "submission_id": submission.id,
                "tenant_id": tenant.id,
                "status": "DONE",
                "version": "v15",
                "aligned": True,
                "identifier": {
                    "status": "ambiguous",
                    "identifier": "1234567?",
                    "raw_identifier": "1234567?",
                },
                "answers": [
                    {
                        "question_id": 1,
                        "detected": ["1"],
                        "status": "ok",
                        "marking": "single",
                        "confidence": 0.99,
                    },
                    {
                        "question_id": 2,
                        "detected": ["2"],
                        "status": "ok",
                        "marking": "single",
                        "confidence": 0.99,
                    },
                ],
            }
        )
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.NEEDS_IDENTIFICATION)
        self.assertIsNone(submission.enrollment_id)
        self.assertIn(
            "IDENTIFIER_INCOMPLETE",
            submission.meta["manual_review"]["reasons"],
        )

        request = APIRequestFactory().post(
            f"/submissions/submissions/{submission.id}/manual-edit/",
            {
                "identifier": {"enrollment_id": enrollment.id},
                "answers": [
                    {"exam_question_id": question.id, "answer": answer}
                    for question, answer in zip(questions, ["1", "2"], strict=True)
                ],
                "note": "omr_review_ui",
            },
            format="json",
        )
        request.tenant = tenant
        force_authenticate(request, user=submission.user)
        response = SubmissionViewSet.as_view({"post": "manual_edit"})(
            request,
            pk=submission.id,
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["graded"])
        self.assertEqual(response.data["status"], Submission.Status.DONE)
        self.assertEqual(response.data["enrollment_id"], enrollment.id)
        self.assertEqual(float(response.data["score"]), 100.0)
        submission.refresh_from_db()
        self.assertEqual(submission.enrollment_id, enrollment.id)
        self.assertEqual(submission.status, Submission.Status.DONE)
        self.assertFalse(submission.meta["manual_review"]["required"])
        self.assertEqual(
            float(
                Result.objects.get(
                    target_type="exam",
                    target_id=exam.id,
                    enrollment=enrollment,
                ).total_score
            ),
            100.0,
        )

        get_request = APIRequestFactory().get(
            f"/submissions/submissions/{submission.id}/manual-edit/"
        )
        get_request.tenant = tenant
        force_authenticate(get_request, user=submission.user)
        get_response = SubmissionViewSet.as_view({"get": "manual_edit"})(
            get_request,
            pk=submission.id,
        )
        self.assertEqual(get_response.status_code, 200, get_response.data)
        self.assertEqual(get_response.data["enrollment_id"], enrollment.id)
        self.assertEqual(get_response.data["submission_status"], Submission.Status.DONE)

    def test_manual_match_confirmation_reuses_exact_manual_objective_result(self):
        tenant, exam, enrollment, submission = self._make_exam()
        questions = list(
            ExamQuestion.objects.filter(sheet__exam=exam).order_by("number")
        )
        attempt = ExamAttempt.objects.create(
            exam=exam,
            enrollment=enrollment,
            submission_id=0,
            attempt_index=1,
            is_representative=True,
            status="done",
            meta={"source": "manual_entry"},
        )
        manual_result = Result.objects.create(
            target_type="exam",
            target_id=exam.id,
            enrollment=enrollment,
            attempt=attempt,
            total_score=100,
            max_score=100,
            objective_score=100,
        )
        for question, answer in zip(questions, ["1", "2"], strict=True):
            ResultItem.objects.create(
                result=manual_result,
                question=question,
                answer=answer,
                is_correct=True,
                score=50,
                max_score=50,
                source="manual",
            )
            ResultFact.objects.create(
                target_type="exam",
                target_id=exam.id,
                enrollment=enrollment,
                submission_id=0,
                attempt=attempt,
                question_id=question.id,
                answer=answer,
                is_correct=True,
                score=50,
                max_score=50,
                source="manual",
            )
            SubmissionAnswer.objects.create(
                tenant=tenant,
                submission=submission,
                exam_question_id=question.id,
                answer=answer,
            )

        submission.enrollment_id = enrollment.id
        submission.status = Submission.Status.DONE
        submission.meta = {
            "identifier_status": "matched_fuzzy",
            "identifier_match_kind": "fuzzy",
            "manual_review": {
                "required": True,
                "reasons": ["IDENTIFIER_FUZZY_MATCH"],
            },
        }
        submission.save(
            update_fields=["enrollment_id", "status", "meta", "updated_at"]
        )

        request = APIRequestFactory().post(
            f"/submissions/submissions/{submission.id}/manual-edit/",
            {
                "identifier": {"enrollment_id": enrollment.id},
                "answers": [
                    {"exam_question_id": question.id, "answer": answer}
                    for question, answer in zip(questions, ["1", "2"], strict=True)
                ],
                "note": "omr_review_ui_confirm_match",
            },
            format="json",
        )
        request.tenant = tenant
        force_authenticate(request, user=submission.user)

        response = SubmissionViewSet.as_view({"post": "manual_edit"})(
            request,
            pk=submission.id,
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["graded"])
        self.assertEqual(float(response.data["score"]), 100.0)
        submission.refresh_from_db()
        attempt.refresh_from_db()
        manual_result.refresh_from_db()
        self.assertFalse(submission.meta["manual_review"]["required"])
        self.assertEqual(submission.meta["identifier_match_kind"], "manual")
        self.assertEqual(attempt.submission_id, submission.id)
        self.assertEqual(manual_result.attempt_id, attempt.id)
        self.assertEqual(float(manual_result.total_score), 100.0)
        self.assertEqual(
            ResultFact.objects.filter(
                target_id=exam.id,
                enrollment=enrollment,
                source="manual",
            ).count(),
            2,
        )
        self.assertEqual(
            ResultFact.objects.filter(
                target_id=exam.id,
                enrollment=enrollment,
                submission_id=submission.id,
                source="online",
            ).count(),
            2,
        )
        self.assertEqual(
            ExamResult.objects.get(submission=submission).status,
            ExamResult.Status.FINAL,
        )

    def test_ai_answers_after_manual_match_preserve_student_and_grade(self):
        tenant, exam, enrollment, submission = self._make_exam()
        request = APIRequestFactory().post(
            f"/submissions/submissions/{submission.id}/manual-edit/",
            {"identifier": {"enrollment_id": enrollment.id}, "answers": []},
            format="json",
        )
        request.tenant = tenant
        force_authenticate(request, user=submission.user)
        response = SubmissionViewSet.as_view({"post": "manual_edit"})(
            request,
            pk=submission.id,
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["graded"])

        apply_omr_ai_result(
            {
                "job_id": "manual-match-late-ai",
                "submission_id": submission.id,
                "tenant_id": tenant.id,
                "status": "DONE",
                "version": "v15",
                "aligned": True,
                "alignment_method": "test",
                "identifier": {
                    "status": "blank",
                    "identifier": None,
                    "raw_identifier": "????????",
                },
                "answers": [
                    {
                        "question_id": 1,
                        "detected": ["1"],
                        "status": "ok",
                        "marking": "single",
                        "confidence": 0.99,
                    },
                    {
                        "question_id": 2,
                        "detected": ["2"],
                        "status": "ok",
                        "marking": "single",
                        "confidence": 0.99,
                    },
                ],
            }
        )
        from academy.application.use_cases.omr.grading_readiness import (
            grade_omr_submission_if_ready,
        )

        decision = grade_omr_submission_if_ready(
            submission.id,
            actor="test.manual_match_late_ai",
        )
        self.assertTrue(decision.graded)

        # The callback wrapper is covered separately in test_ai_callback_chain;
        # this test stays inside the submissions/use-case boundary.
        self.assertEqual(decision.status, Submission.Status.DONE)

        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.DONE)
        self.assertEqual(submission.enrollment_id, enrollment.id)
        self.assertEqual(submission.answers.count(), 2)
        result = Result.objects.get(
            target_type="exam",
            target_id=exam.id,
            enrollment_id=enrollment.id,
        )
        self.assertEqual(float(result.total_score or 0), 100.0)
        self.assertEqual(
            OMRRecognitionRun.objects.filter(submission=submission).count(),
            1,
        )
        self.assertEqual(
            OMRDetectedAnswer.objects.filter(submission=submission).count(),
            2,
        )
        current_match = OMRStudentMatch.objects.get(
            submission=submission,
            is_current=True,
        )
        self.assertEqual(current_match.status, OMRStudentMatch.Status.CONFIRMED)
        self.assertEqual(
            current_match.method,
            OMRStudentMatch.Method.PRESERVED_MANUAL,
        )
        self.assertTrue(
            OMRStudentMatch.objects.filter(
                submission=submission,
                method=OMRStudentMatch.Method.MANUAL,
                is_current=False,
            ).exists()
        )

    def _apply_uncertain_scan(self, *, identifier, detected, peer=False, manual=False):
        tenant, exam, enrollment, submission = self._make_exam(peer_phone="01087654321" if peer else None)
        if manual:
            submission.enrollment = enrollment
            submission.meta = {"identifier_status": "matched", "identifier_match_kind": "manual"}
            submission.save()
        apply_omr_ai_result({
            "submission_id": submission.id, "tenant_id": tenant.id, "status": "DONE",
            "version": "v15", "aligned": True, "identifier": identifier,
            "answers": [
                {"question_id": 1, "detected": detected, "status": "ambiguous" if detected else "blank",
                 "marking": "multi" if len(detected) > 1 else ("single" if detected else "blank"), "confidence": 0.03},
                {"question_id": 2, "detected": ["2"], "status": "ok", "marking": "single", "confidence": 0.99},
            ],
        })
        submission.refresh_from_db()
        return exam, enrollment, submission

    def _save_review(self, submission, **payload):
        request = APIRequestFactory().post("/manual-edit/", payload, format="json")
        request.tenant = submission.tenant
        force_authenticate(request, user=submission.user)
        return SubmissionViewSet.as_view({"post": "manual_edit"})(request, pk=submission.id)

    def test_tentative_correct_answer_is_not_proof_even_after_key_refresh(self):
        from apps.support.submissions.dependencies import _refresh_omr_score_review_after_key

        exam, enrollment, submission = self._apply_uncertain_scan(
            identifier={"status": "ok", "identifier": "12345678"}, detected=["1"],
        )
        self.assertTrue(submission.meta["manual_review"]["required"])
        self.assertEqual(submission.meta["manual_review"]["reasons"], ["ANSWER_SCORE_AMBIGUOUS"])
        key = AnswerKey.objects.get(exam=exam)
        ids = [int(i) for i in key.answers]
        _refresh_omr_score_review_after_key(submission=submission, answer_key=key, choice_question_ids=ids)
        grade_submission(submission.id)
        submission.refresh_from_db()
        self.assertTrue(submission.meta["manual_review"]["required"])
        self.assertFalse(Result.objects.filter(target_id=exam.pk, enrollment=enrollment).exists())
        confirmed = self._save_review(submission, answer_review_version=submission.updated_at.isoformat())
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(Result.objects.get(target_id=exam.pk, enrollment=enrollment).total_score, 100)

    def test_key_change_after_identity_only_save_reopens_only_score_review(self):
        from apps.support.submissions.dependencies import _refresh_omr_score_review_after_key

        exam, enrollment, submission = self._apply_uncertain_scan(
            identifier={"status": "blank"}, detected=["3"],
        )
        assigned = self._save_review(submission, identifier={"enrollment_id": enrollment.id}, answers=[])
        self.assertEqual(assigned.status_code, 200, assigned.data)
        submission.refresh_from_db()
        self.assertFalse(submission.meta["manual_review"]["required"])
        key = AnswerKey.objects.get(exam=exam)
        ids = [int(i) for i in key.answers]
        key.answers = {str(i): "3" for i in ids}
        _refresh_omr_score_review_after_key(submission=submission, answer_key=key, choice_question_ids=ids)
        submission.refresh_from_db()
        self.assertEqual(submission.meta["manual_review"]["reasons"], ["ANSWER_SCORE_AMBIGUOUS"])
        self.assertTrue(submission.meta["manual_review"]["required"])
        self.assertNotIn("resolved_at", submission.meta["manual_review"])

    def test_editing_another_row_does_not_confirm_uncertain_marks(self):
        exam, enrollment, submission = self._apply_uncertain_scan(
            identifier={"status": "ok", "identifier": "12345678"}, detected=["1"],
        )
        second = submission.answers.get(answer="2")
        saved = self._save_review(submission, answers=[{"exam_question_id": second.exam_question_id, "answer": "3"}])
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data["code"], "OMR_REVIEW_REQUIRED")
        submission.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(second.answer, "3")
        self.assertTrue(submission.meta["manual_review"]["required"])
        self.assertFalse(Result.objects.filter(target_id=exam.pk).exists())
        confirmed = self._save_review(submission, answer_review_version=submission.updated_at.isoformat())
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(Result.objects.get(target_id=exam.pk, enrollment=enrollment).total_score, 50)

    def test_missing_key_routes_to_setup_without_approving_a_multi_mark(self):
        from apps.support.submissions.dependencies import regrade_exam_submissions

        tenant, exam, enrollment, submission = self._make_exam()
        ids = list(AnswerKey.objects.get(exam=exam).answers)
        AnswerKey.objects.filter(exam=exam).delete()
        apply_omr_ai_result({
            "submission_id": submission.id, "tenant_id": tenant.id, "status": "DONE",
            "version": "v15", "aligned": True, "identifier": {"status": "blank"},
            "answers": [
                {"question_id": 1, "detected": ["3", "5"], "status": "ok", "marking": "multi", "confidence": 0.99},
                {"question_id": 2, "detected": ["2"], "status": "ok", "marking": "single", "confidence": 0.99},
            ],
        })
        assigned = self._save_review(submission, identifier={"enrollment_id": enrollment.pk}, answers=[])
        self.assertEqual(assigned.status_code, 200, assigned.data)
        self.assertEqual(assigned.data["code"], "OMR_GRADING_CONFIGURATION_REQUIRED")
        self.assertEqual(assigned.data["recovery"], {"action": "configure_exam", "exam_id": exam.pk})
        self.assertFalse(assigned.data["graded"])
        self.assertTrue(assigned.data["readiness"]["manual_review_required"])
        self.assertIn("answer_key", assigned.data["readiness"]["missing"])
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.ANSWERS_READY)
        self.assertEqual(submission.enrollment_id, enrollment.pk)
        self.assertTrue(submission.meta["manual_review"]["required"])
        self.assertFalse(Result.objects.filter(target_id=exam.pk).exists())

        AnswerKey.objects.create(exam=exam, answers={ids[0]: "3,5", ids[1]: "2"})
        outcome = regrade_exam_submissions(tenant=tenant, exam_id=exam.pk, actor="test.key_save")
        self.assertEqual(outcome["failed"], [])
        self.assertEqual(outcome["graded"], 1)
        submission.refresh_from_db()
        self.assertFalse(submission.meta["manual_review"]["required"])
        self.assertEqual(submission.answers.get(exam_question_id=int(ids[0])).answer, "3,5")
        self.assertEqual(Result.objects.get(target_id=exam.pk, enrollment=enrollment).total_score, 100)

    def test_picking_student_does_not_confirm_uncertain_marks(self):
        exam, enrollment, submission = self._apply_uncertain_scan(
            identifier={"status": "blank"}, detected=["1", "2"],
        )
        self.assertEqual(submission.status, Submission.Status.NEEDS_IDENTIFICATION)
        assigned = self._save_review(submission, identifier={"enrollment_id": enrollment.id}, answers=[])
        self.assertEqual(assigned.status_code, 200, assigned.data)
        self.assertEqual(assigned.data["code"], "OMR_REVIEW_REQUIRED")
        self.assertFalse(assigned.data["graded"])
        submission.refresh_from_db()
        self.assertEqual(submission.enrollment_id, enrollment.pk)
        self.assertEqual(submission.meta["manual_review"]["reasons"], ["ANSWER_SCORE_AMBIGUOUS"])
        self.assertTrue(submission.meta["manual_review"]["required"])
        self.assertFalse(Result.objects.filter(target_id=exam.pk, enrollment=enrollment).exists())
        confirmed = self._save_review(submission, answer_review_version=submission.updated_at.isoformat())
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(Result.objects.get(target_id=exam.pk, enrollment=enrollment).total_score, 50)

    def test_late_clear_different_identifier_needs_confirmation_without_reassignment(self):
        exam, enrollment, submission = self._apply_uncertain_scan(
            identifier={"status": "ok", "identifier": "87654321"}, detected=[], peer=True, manual=True,
        )
        self.assertEqual(submission.enrollment_id, enrollment.pk)
        self.assertEqual(submission.meta["manual_review"]["reasons"], ["IDENTIFIER_MANUAL_CONFLICT"])
        grade_submission(submission.id)
        self.assertFalse(Result.objects.filter(target_id=exam.pk).exists())
        saved = self._save_review(submission, answers=[])
        self.assertEqual(saved.data["code"], "OMR_REVIEW_REQUIRED")
        submission.refresh_from_db()
        self.assertEqual(submission.meta["manual_review"]["reasons"], ["IDENTIFIER_MANUAL_CONFLICT"])
        self.assertFalse(Result.objects.filter(target_id=exam.pk).exists())
        confirmed = self._save_review(submission, identifier={"enrollment_id": enrollment.id}, answers=[])
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(Result.objects.get(target_id=exam.pk, enrollment=enrollment).total_score, 50)

    def test_sparse_blank_answer_is_auto_zero_not_manual_review(self):
        tenant, _exam, enrollment, submission = self._make_exam()

        apply_omr_ai_result({
            "submission_id": submission.id,
            "tenant_id": tenant.id,
            "status": "DONE",
            "version": "v15",
            "aligned": True,
            "identifier": {"status": "ok", "identifier": "12345678"},
            "answers": [
                {"question_id": 1, "detected": ["1"], "status": "ok", "marking": "single", "confidence": 0.99},
                {"question_id": 2, "detected": [], "status": "blank", "marking": "blank", "confidence": 0.0},
            ],
        })

        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.ANSWERS_READY)
        self.assertEqual(submission.enrollment_id, enrollment.id)
        self.assertFalse(submission.meta["manual_review"]["required"])
        self.assertEqual(submission.meta["answer_stats"]["blank"], 1)

    def test_fully_blank_sheet_with_matched_identifier_grades_zero_without_manual_review(self):
        tenant, exam, enrollment, submission = self._make_exam()

        apply_omr_ai_result({
            "submission_id": submission.id,
            "tenant_id": tenant.id,
            "status": "DONE",
            "version": "v15",
            "aligned": True,
            "identifier": {"status": "ok", "identifier": "12345678"},
            "answers": [
                {"question_id": 1, "detected": [], "status": "blank", "marking": "blank", "confidence": 0.0},
                {"question_id": 2, "detected": [], "status": "blank", "marking": "blank", "confidence": 0.0},
            ],
        })

        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.ANSWERS_READY)
        self.assertEqual(submission.enrollment_id, enrollment.id)
        self.assertFalse(submission.meta["manual_review"]["required"])
        self.assertEqual(submission.meta["answer_stats"]["blank"], 2)

        result = grade_submission(submission.id)
        submission.refresh_from_db()

        self.assertEqual(submission.status, Submission.Status.DONE)
        self.assertEqual(result.total_score, 0)
        self.assertEqual(result.max_score, 100)
        self.assertTrue(
            Result.objects.filter(
                target_type="exam",
                target_id=exam.id,
                enrollment_id=enrollment.id,
                total_score=0,
                max_score=100,
            ).exists()
        )

    def test_ambiguous_multi_with_no_correct_overlap_is_auto_wrong(self):
        tenant, _exam, enrollment, submission = self._make_exam()

        apply_omr_ai_result({
            "submission_id": submission.id,
            "tenant_id": tenant.id,
            "status": "DONE",
            "version": "v15",
            "aligned": True,
            "identifier": {"status": "ok", "identifier": "12345678"},
            "answers": [
                {"question_id": 1, "detected": ["3", "4"], "status": "ambiguous", "marking": "multi", "confidence": 0.02},
                {"question_id": 2, "detected": ["2"], "status": "ok", "marking": "single", "confidence": 0.99},
            ],
        })

        submission.refresh_from_db()
        self.assertEqual(submission.enrollment_id, enrollment.id)
        self.assertFalse(submission.meta["manual_review"]["required"])
        self.assertEqual(submission.meta["answer_stats"]["ambiguous"], 1)

    def test_teacher_can_confirm_multi_and_blank_without_rewriting_recognized_answers(self):
        tenant, exam, enrollment, submission = self._make_exam()

        apply_omr_ai_result({
            "submission_id": submission.id,
            "tenant_id": tenant.id,
            "status": "DONE",
            "version": "v15",
            "aligned": True,
            "identifier": {"status": "ok", "identifier": "12345678"},
            "answers": [
                {
                    "question_id": 1,
                    "detected": ["1", "2"],
                    "status": "ok",
                    "marking": "multi",
                    "confidence": 0.8,
                },
                {
                    "question_id": 2,
                    "detected": [],
                    "status": "blank",
                    "marking": "blank",
                    "confidence": 0.0,
                },
            ],
        })

        submission.refresh_from_db()
        self.assertEqual(submission.enrollment_id, enrollment.id)
        self.assertTrue(submission.meta["manual_review"]["required"])
        self.assertIn(
            "ANSWER_SCORE_AMBIGUOUS",
            submission.meta["manual_review"]["reasons"],
        )
        self.assertEqual(submission.meta["answer_stats"]["blank"], 1)

        factory = APIRequestFactory()
        path = f"/submissions/submissions/{submission.id}/manual-edit/"

        def manual_edit(data=None):
            method = "get" if data is None else "post"
            request = factory.get(path) if data is None else factory.post(path, data, format="json")
            request.tenant = tenant
            force_authenticate(request, user=submission.user)
            return SubmissionViewSet.as_view({method: "manual_edit"})(request, pk=submission.id)

        detail = manual_edit()
        self.assertEqual(detail.status_code, 200, detail.data)
        original_answers = detail.data["answers"]
        self.assertEqual([a["answer"] for a in original_answers], ["1,2", ""])
        original_version = detail.data["answer_review_version"]
        self.assertTrue(original_version)

        original_review = submission.meta["manual_review"]
        submission.meta["manual_review"] = {
            **original_review,
            "reasons": [*original_review["reasons"], "ALIGNMENT_FAILED"],
        }
        submission.save(update_fields=["meta", "updated_at"])
        self.assertIsNone(manual_edit().data["answer_review_version"])
        rejected = manual_edit({"answer_review_version": original_version})
        self.assertEqual(rejected.status_code, 409, rejected.data)
        self.assertEqual(rejected.data["code"], "OMR_ANSWER_REVIEW_CHANGED")
        submission.refresh_from_db()
        self.assertTrue(submission.meta["manual_review"]["required"])
        self.assertNotIn("manual_edits", submission.meta)
        self.assertFalse(Result.objects.filter(target_id=exam.id, enrollment=enrollment).exists())

        submission.meta["manual_review"] = original_review
        submission.save(update_fields=["meta", "updated_at"])
        payload = {"answer_review_version": manual_edit().data["answer_review_version"]}
        confirmed = manual_edit(payload)
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertTrue(confirmed.data["graded"])
        self.assertEqual(float(confirmed.data["score"]), 0.0)
        self.assertEqual(float(confirmed.data["max_score"]), 100.0)
        reloaded = manual_edit().data
        self.assertEqual(reloaded["answers"], original_answers)
        self.assertEqual(reloaded["enrollment_id"], enrollment.id)
        self.assertEqual(reloaded["submission_status"], Submission.Status.DONE)
        self.assertFalse(reloaded["meta"]["manual_review"]["required"])
        self.assertIsNone(reloaded["answer_review_version"])
        self.assertEqual(manual_edit(payload).status_code, 409)
        submission.refresh_from_db()
        self.assertEqual(len(submission.meta["manual_edits"]), 1)
        self.assertEqual(submission.meta["manual_edits"][0]["changed_answers_count"], 0)
        result = Result.objects.get(target_type="exam", target_id=exam.id, enrollment=enrollment)
        self.assertEqual(result.total_score, 0)
        self.assertEqual(result.max_score, 100)

    def test_ambiguous_identifier_without_competing_candidate_is_resolved(self):
        tenant, _exam, enrollment, submission = self._make_exam()

        apply_omr_ai_result({
            "submission_id": submission.id,
            "tenant_id": tenant.id,
            "status": "DONE",
            "version": "v15",
            "aligned": True,
            "identifier": {
                "status": "ambiguous",
                "identifier": "12345678",
                "digits": [
                    {
                        "digit_index": 0,
                        "value": 1,
                        "status": "ambiguous",
                        "marks": [{"number": 1}, {"number": 9}],
                    }
                ],
            },
            "answers": [
                {"question_id": 1, "detected": ["1"], "status": "ok", "marking": "single", "confidence": 0.99},
                {"question_id": 2, "detected": ["2"], "status": "ok", "marking": "single", "confidence": 0.99},
            ],
        })

        submission.refresh_from_db()
        self.assertEqual(submission.enrollment_id, enrollment.id)
        self.assertEqual(submission.meta["identifier_status"], "matched_ambiguous_resolved")
        self.assertFalse(submission.meta["manual_review"]["required"])

    def test_ambiguous_identifier_with_competing_candidate_stays_manual(self):
        tenant, _exam, enrollment, submission = self._make_exam(peer_phone="01092345678")

        apply_omr_ai_result({
            "submission_id": submission.id,
            "tenant_id": tenant.id,
            "status": "DONE",
            "version": "v15",
            "aligned": True,
            "identifier": {
                "status": "ambiguous",
                "identifier": "12345678",
                "digits": [
                    {
                        "digit_index": 0,
                        "value": 1,
                        "status": "ambiguous",
                        "marks": [{"number": 1}, {"number": 9}],
                    }
                ],
            },
            "answers": [
                {"question_id": 1, "detected": ["1"], "status": "ok", "marking": "single", "confidence": 0.99},
                {"question_id": 2, "detected": ["2"], "status": "ok", "marking": "single", "confidence": 0.99},
            ],
        })

        submission.refresh_from_db()
        self.assertEqual(submission.enrollment_id, enrollment.id)
        self.assertEqual(submission.meta["identifier_status"], "matched_ambiguous")
        self.assertTrue(submission.meta["manual_review"]["required"])
        self.assertIn("IDENTIFIER_AMBIGUOUS_DIGIT", submission.meta["manual_review"]["reasons"])


class AcceptFromDuplicatesTests(TestCase):
    """
    같은 (시험, 학생) 중복 OMR 후보를 한 번에 채택+나머지 폐기하는 endpoint 시나리오.

    - manual_edit GET 응답에 duplicate_siblings가 노출돼야 한다.
    - accept-from-duplicates POST 한 번으로 본 sub은 DONE까지 진행되고,
      다른 active 형제는 DONE이면 SUPERSEDED, 그 외는 'discarded:duplicate'로 폐기된다.
    """

    def setUp(self):
        self.factory = APIRequestFactory()
        self.tenant = Tenant.objects.create(
            name="Dup", code="dup_tenant", is_active=True
        )
        self.staff = User.objects.create_user(
            username="dup_staff",
            password="test1234",
            tenant=self.tenant,
            is_staff=True,
        )
        TenantMembership.ensure_active(
            tenant=self.tenant, user=self.staff, role="teacher"
        )

        sr = create_student_account(
            tenant=self.tenant,
            student_data={
                "ps_number": "DUP001",
                "name": "중복 후보 학생",
                "phone": "01012345678",
                "parent_phone": "01099998888",
                "omr_code": "12345678",
                "school_type": "HIGH",
            },
            password="test1234",
            parent_password="test1234",
        )
        self.student = sr.student

        self.lecture = Lecture.objects.create(
            tenant=self.tenant, title="L", name="L", subject="MATH"
        )
        self.session = Session.objects.create(
            lecture=self.lecture, order=1, title="S"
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
            title="중복 시험",
            subject="MATH",
            exam_type=Exam.ExamType.REGULAR,
            pass_score=0,
            max_score=100,
            max_attempts=1,
        )
        self.exam.sessions.add(self.session)
        ExamEnrollment.objects.create(exam=self.exam, enrollment=self.enrollment)

        self.sheet = Sheet.objects.create(
            exam=self.exam, name="MAIN", total_questions=2
        )
        self.q1 = ExamQuestion.objects.create(sheet=self.sheet, number=1, score=50)
        self.q2 = ExamQuestion.objects.create(sheet=self.sheet, number=2, score=50)
        AnswerKey.objects.create(
            exam=self.exam,
            answers={str(self.q1.id): "1", str(self.q2.id): "2"},
        )

        self.kept = Submission.objects.create(
            tenant=self.tenant,
            user=self.staff,
            target_type=Submission.TargetType.EXAM,
            target_id=self.exam.id,
            enrollment_id=self.enrollment.id,
            source=Submission.Source.OMR_SCAN,
            status=Submission.Status.NEEDS_IDENTIFICATION,
            file_key=f"tenants/{self.tenant.id}/omr/kept.jpg",
            meta={
                "manual_review": {"required": True, "reasons": ["DUPLICATE_ENROLLMENT"]},
                "identifier_status": "matched_duplicate",
            },
        )
        SubmissionAnswer.objects.create(
            submission=self.kept,
            tenant=self.tenant,
            exam_question_id=self.q1.id,
            answer="1",
        )
        SubmissionAnswer.objects.create(
            submission=self.kept,
            tenant=self.tenant,
            exam_question_id=self.q2.id,
            answer="3",  # 오답
        )

        self.other = Submission.objects.create(
            tenant=self.tenant,
            user=self.staff,
            target_type=Submission.TargetType.EXAM,
            target_id=self.exam.id,
            enrollment_id=self.enrollment.id,
            source=Submission.Source.OMR_SCAN,
            status=Submission.Status.DONE,
            file_key=f"tenants/{self.tenant.id}/omr/other.jpg",
        )

    def _post_accept(self, sub_id: int, *, tenant=None, user=None, payload=None):
        path = f"/submissions/submissions/{sub_id}/accept-from-duplicates/"
        request = self.factory.post(path, payload or {}, format="json")
        request.tenant = tenant or self.tenant
        force_authenticate(request, user=user or self.staff)
        view = SubmissionViewSet.as_view({"post": "accept_from_duplicates"})
        return view(request, pk=sub_id)

    def _get_manual_edit(self, sub_id: int):
        path = f"/submissions/submissions/{sub_id}/manual-edit/"
        request = self.factory.get(path)
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)
        view = SubmissionViewSet.as_view({"get": "manual_edit"})
        return view(request, pk=sub_id)

    def _post_manual_edit(self, sub_id, payload, *, overwrite=False):
        path = "/submissions/manual-edit/" + ("?allow_duplicate=1" if overwrite else "")
        request = self.factory.post(path, payload, format="json")
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)
        return SubmissionViewSet.as_view({"post": "manual_edit"})(request, pk=sub_id)

    def test_late_editor_cannot_change_replaced_scan_with_or_without_revision(self):
        old_revision = self._get_manual_edit(self.other.id).data["edit_revision"]
        self.assertEqual(self._post_accept(self.kept.id).status_code, 200)
        retained = Submission.objects.values().get(pk=self.other.id)
        result = Result.objects.values().get(target_id=self.exam.id, enrollment=self.enrollment)
        for revision in ({}, {"expected_edit_revision": old_revision}):
            response = self._post_manual_edit(self.other.id, {
                **revision, "answers": [{"exam_question_id": self.q2.id, "answer": "2"}],
            })
            self.assertEqual(response.status_code, 409, response.data)
            self.assertEqual(response.data["code"], "OMR_EDIT_RETIRED")
            self.assertEqual(response.data["recovery"]["submission_id"], self.kept.id)
        self.assertEqual(Submission.objects.values().get(pk=self.other.id), retained)
        self.assertFalse(SubmissionAnswer.objects.filter(submission=self.other).exists())
        self.assertEqual(Result.objects.values().get(pk=result["id"]), result)
        self.assertIsNone(self._get_manual_edit(self.other.id).data["edit_revision"])
        Submission.objects.filter(pk=self.other.id).update(
            status=Submission.Status.FAILED, error_message="discarded:duplicate", meta={},
        )
        legacy = self._post_manual_edit(self.other.id, {})
        self.assertEqual(legacy.status_code, 409)
        self.assertEqual(legacy.data["code"], "OMR_EDIT_RETIRED")

    def test_stale_answer_and_student_edits_leave_grade_until_fresh_reapply(self):
        self.exam.student_results_published = True
        self.exam.save(update_fields=["student_results_published"])
        parent_user = self.student.parent.user

        def visible_scores():
            path = f"/api/v1/student/results/me/exams/{self.exam.id}/"
            route = resolve(path)
            scores = []
            for user in (self.student.user, parent_user):
                request = self.factory.get(path, HTTP_X_STUDENT_ID=str(self.student.id))
                request.tenant = self.tenant
                force_authenticate(request, user=user)
                response = route.func(request, **route.kwargs)
                self.assertEqual(response.status_code, 200, response.data)
                scores.append(response.data["total_score"])
            return scores

        self.assertEqual(self._post_accept(self.kept.id).status_code, 200)
        initial = self._get_manual_edit(self.kept.id).data["edit_revision"]
        changed = self._post_manual_edit(self.kept.id, {
            "expected_edit_revision": initial,
            "answers": [{"exam_question_id": self.q2.id, "answer": "2"}],
        })
        self.assertEqual(changed.status_code, 200, changed.data)
        current = self._get_manual_edit(self.kept.id).data["edit_revision"]
        self.assertEqual(changed.data["edit_revision"], current)
        self.assertNotEqual(initial, current)
        for payload in (
            {"answers": [{"exam_question_id": self.q2.id, "answer": "3"}]},
            {"identifier": {"enrollment_id": self.enrollment.id}, "answers": []},
        ):
            response = self._post_manual_edit(self.kept.id, {"expected_edit_revision": initial, **payload})
            self.assertEqual(response.status_code, 409, response.data)
            self.assertEqual(response.data["code"], "OMR_EDIT_CHANGED")
        self.assertEqual(Result.objects.get(target_id=self.exam.id, enrollment=self.enrollment).total_score, 100)
        self.assertEqual(visible_scores(), [100, 100])
        self.assertEqual(self._get_manual_edit(self.kept.id).data["edit_revision"], current)
        reapplied = self._post_manual_edit(self.kept.id, {
            "expected_edit_revision": current,
            "answers": [{"exam_question_id": self.q2.id, "answer": "3"}],
        })
        self.assertEqual(reapplied.status_code, 200, reapplied.data)
        self.assertEqual(Result.objects.get(target_id=self.exam.id, enrollment=self.enrollment).total_score, 50)
        self.assertEqual(visible_scores(), [50, 50])

    def _post_rotate(
        self,
        sub_id: int,
        *,
        request_id: str = "rotate-test-1",
        rotation: int = 90,
    ):
        path = f"/submissions/submissions/{sub_id}/rotate-rescan/"
        request = self.factory.post(
            path,
            {"rotation_degrees": rotation, "client_request_id": request_id},
            format="json",
        )
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)
        view = SubmissionViewSet.as_view({"post": "rotate_rescan"})
        return view(request, pk=sub_id)

    def test_manual_edit_get_exposes_duplicate_siblings(self):
        response = self._get_manual_edit(self.kept.id)
        self.assertEqual(response.status_code, 200, response.data)
        siblings = response.data.get("duplicate_siblings") or []
        self.assertEqual(len(siblings), 1)
        self.assertEqual(siblings[0]["submission_id"], self.other.id)
        self.assertEqual(siblings[0]["status"], Submission.Status.DONE)

    @patch("apps.domains.submissions.views.submission_view.dispatch_submission")
    def test_rotate_rescan_reuses_original_and_is_idempotent(self, dispatch_submission):
        first = self._post_rotate(self.other.id)
        second = self._post_rotate(self.other.id)

        self.assertEqual(first.status_code, 201, first.data)
        self.assertTrue(first.data["created"])
        self.assertEqual(second.status_code, 200, second.data)
        self.assertFalse(second.data["created"])
        self.assertEqual(second.data["submission_id"], first.data["submission_id"])
        replacement = Submission.objects.get(id=first.data["submission_id"])
        self.assertEqual(replacement.file_key, self.other.file_key)
        self.assertEqual(replacement.payload["manual_rotation_degrees"], 90)
        self.assertEqual(
            replacement.payload["omr_rotation_request"]["source_submission_id"],
            self.other.id,
        )
        self.other.refresh_from_db()
        self.assertEqual(self.other.status, Submission.Status.DONE)
        dispatch_submission.assert_called_once_with(replacement)

    @patch("apps.domains.submissions.views.submission_view.dispatch_submission")
    def test_rotate_rescan_rejects_idempotency_key_reuse_with_different_rotation(
        self,
        dispatch_submission,
    ):
        first = self._post_rotate(self.other.id, request_id="stable-key", rotation=90)
        mismatch = self._post_rotate(self.other.id, request_id="stable-key", rotation=180)

        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(mismatch.status_code, 409, mismatch.data)
        self.assertEqual(mismatch.data["code"], "IDEMPOTENCY_PAYLOAD_MISMATCH")
        dispatch_submission.assert_called_once()

    def test_pending_answers_must_be_reviewed_before_replacing_a_sibling(self):
        self.kept.meta["manual_review"]["reasons"].append("ANSWER_SCORE_AMBIGUOUS")
        self.kept.save()
        revision = self.kept.updated_at.isoformat()
        for rejected in [
            self._post_accept(self.kept.id, payload={"expected_edit_revision": revision}),
            self._post_manual_edit(self.kept.id, {"identifier": {"enrollment_id": self.enrollment.id}}, overwrite=True),
            self._post_accept(self.kept.id, payload={"confirm_replacement_answers": True}),
        ]:
            self.assertEqual(rejected.status_code, 409, rejected.data)
            self.assertEqual(rejected.data["code"], "OMR_REPLACEMENT_REVIEW_REQUIRED")
        self.other.refresh_from_db()
        self.assertEqual(self.other.status, Submission.Status.DONE)
        accepted = self._post_accept(self.kept.id, payload={
            "expected_edit_revision": revision, "confirm_replacement_answers": True,
        })
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.other.refresh_from_db()
        self.assertEqual(self.other.status, Submission.Status.SUPERSEDED)

    def test_duplicate_adoption_requires_current_editor_revision_when_supplied(self):
        response = self._post_accept(self.kept.id, payload={"expected_edit_revision": "stale"})
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["code"], "OMR_EDIT_CHANGED")
        self.other.refresh_from_db()
        self.assertEqual(self.other.status, Submission.Status.DONE)
        retry = self._post_accept(self.kept.id, payload={"expected_edit_revision": self.kept.updated_at.isoformat()})
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertTrue(retry.data["graded"])

    def test_manual_edit_reads_sheet_once_to_compare_unchanged_answers(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        payload = {
            "identifier": {"enrollment_id": self.enrollment.id},
            "answers": [
                {"exam_question_id": self.q1.id, "answer": "1"},
                {"exam_question_id": self.q2.id, "answer": "3"},
            ],
        }
        with CaptureQueriesContext(connection) as queries:
            response = self._post_manual_edit(self.kept.id, payload, overwrite=True)
        self.assertEqual(response.status_code, 200, response.data)
        comparisons = [
            q["sql"] for q in queries
            if 'FROM "submissions_submissionanswer"' in q["sql"]
            and '"exam_question_id" IN' in q["sql"]
        ]
        self.assertEqual(len(comparisons), 1)
        self.assertEqual(Result.objects.get(enrollment=self.enrollment).total_score, 50)

    def test_ungraded_sibling_survives_incomplete_selection_and_overwrite_until_retry(self):
        SubmissionAnswer.objects.filter(submission=self.kept).delete()
        self.other.status = Submission.Status.ANSWERS_READY
        self.other.save(update_fields=["status"])
        SubmissionAnswer.objects.create(
            submission=self.other, tenant=self.tenant, exam_question_id=self.q1.id, answer="1",
        )
        payload = {"identifier": {"enrollment_id": self.enrollment.id}, "answers": []}
        before = self.kept.updated_at
        for adopt in (
            lambda: self._post_accept(self.kept.id),
            lambda: self._post_manual_edit(self.kept.id, payload, overwrite=True),
        ):
            response = adopt()
            self.assertEqual(response.status_code, 409, response.data)
            self.assertEqual(response.data["code"], "OMR_REPLACEMENT_NOT_READY")
            self.assertIn("answers", response.data["missing"])
            self.kept.refresh_from_db()
            self.other.refresh_from_db()
            self.assertEqual(self.kept.updated_at, before)
            self.assertTrue(self.kept.meta["manual_review"]["required"])
            self.assertEqual(self.other.status, Submission.Status.ANSWERS_READY)
            self.assertNotIn("discarded", self.other.meta or {})
            self.assertFalse(OMRStudentMatch.objects.filter(submission=self.kept).exists())
            self.assertFalse(ExamAttempt.objects.filter(exam=self.exam).exists())

        payload["answers"] = [
            {"exam_question_id": self.q1.id, "answer": "1"},
            {"exam_question_id": self.q2.id, "answer": "2"},
        ]
        retry = self._post_manual_edit(self.kept.id, payload, overwrite=True)
        self.assertEqual(retry.status_code, 200, retry.data)
        self.other.refresh_from_db()
        self.assertEqual(self.other.status, Submission.Status.FAILED)
        self.assertEqual(self.other.meta["discarded"]["kept_sibling_id"], self.kept.id)
        self.assertEqual(Result.objects.get(enrollment=self.enrollment).total_score, 100)

    def test_rejects_online_and_retired_selections_without_touching_current_scan(self):
        for source, state, error, expected in (
            (Submission.Source.ONLINE, Submission.Status.DONE, "", 400),
            (Submission.Source.OMR_SCAN, Submission.Status.SUPERSEDED, "", 409),
            (Submission.Source.OMR_SCAN, Submission.Status.FAILED, "discarded:duplicate", 409),
        ):
            Submission.objects.filter(pk=self.kept.id).update(source=source, status=state, error_message=error)
            response = self._post_accept(self.kept.id)
            self.assertEqual(response.status_code, expected, response.data)
            if expected == 409:
                self.assertEqual(response.data["code"], "OMR_EDIT_RETIRED")
            self.other.refresh_from_db()
            self.assertEqual(self.other.status, Submission.Status.DONE)
            self.assertNotIn("discarded", self.other.meta or {})

    def test_accept_from_duplicates_promotes_kept_and_supersedes_other(self):
        response = self._post_accept(self.kept.id)
        self.assertEqual(response.status_code, 200, response.data)
        self.kept.refresh_from_db()
        self.other.refresh_from_db()

        self.assertEqual(self.kept.status, Submission.Status.DONE)
        self.assertFalse(
            (self.kept.meta or {}).get("manual_review", {}).get("required")
        )
        self.assertEqual(
            (self.kept.meta or {}).get("identifier_status"), "matched"
        )
        self.assertEqual(
            (self.kept.meta or {}).get("accepted_from_duplicates", {}).get(
                "superseded_sibling_count"
            ),
            1,
        )

        # DONE 형제는 SUPERSEDED (재시험과 동일 도메인 의미)
        self.assertEqual(self.other.status, Submission.Status.SUPERSEDED)
        self.assertEqual(
            (self.other.meta or {}).get("discarded", {}).get("kept_sibling_id"),
            self.kept.id,
        )
        self.assertEqual(
            (self.other.meta or {}).get("discarded", {}).get("reason"),
            "superseded_by_duplicate_selection",
        )

        self.assertEqual(response.data["superseded_count"], 1)
        self.assertEqual(response.data["discarded_count"], 0)
        self.assertEqual(response.data["status"], Submission.Status.DONE)
        self.assertEqual(response.data["score"], 50.0)
        self.assertEqual(response.data["max_score"], 100.0)

        result = Result.objects.filter(
            target_type="exam",
            target_id=self.exam.id,
            enrollment_id=self.enrollment.id,
        ).order_by("-id").first()
        self.assertIsNotNone(result)
        self.assertEqual(float(result.total_score or 0), 50.0)

    def test_accept_from_duplicates_rebinds_same_attempt_instead_of_creating_retake(self):
        attempt = ExamAttempt.objects.create(
            exam=self.exam,
            enrollment=self.enrollment,
            submission_id=self.other.id,
            attempt_index=1,
            is_representative=True,
            status="done",
            meta={
                "initial_snapshot": {
                    "submission_id": self.other.id,
                    "total_score": 100,
                    "max_score": 100,
                    "source": "submission_sync",
                }
            },
        )
        Result.objects.create(
            target_type="exam",
            target_id=self.exam.id,
            enrollment=self.enrollment,
            attempt=attempt,
            total_score=100,
            max_score=100,
            objective_score=100,
        )

        response = self._post_accept(self.kept.id)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(ExamAttempt.objects.filter(exam=self.exam, enrollment=self.enrollment).count(), 1)
        attempt.refresh_from_db()
        self.assertEqual(attempt.submission_id, self.kept.id)
        self.assertEqual(attempt.attempt_index, 1)
        self.assertFalse(attempt.is_retake)
        self.assertEqual(
            attempt.meta["omr_scan_replacements"][-1]["previous_submission_id"],
            self.other.id,
        )
        result = Result.objects.get(target_id=self.exam.id, enrollment=self.enrollment)
        self.assertEqual(result.attempt_id, attempt.id)
        self.assertEqual(float(result.total_score), 50.0)

    def test_rejects_when_enrollment_missing(self):
        unmatched = Submission.objects.create(
            tenant=self.tenant,
            user=self.staff,
            target_type=Submission.TargetType.EXAM,
            target_id=self.exam.id,
            enrollment_id=None,
            source=Submission.Source.OMR_SCAN,
            status=Submission.Status.NEEDS_IDENTIFICATION,
            file_key="x.jpg",
        )
        response = self._post_accept(unmatched.id)
        self.assertEqual(response.status_code, 400)
        self.assertIn("학생 식별", response.data.get("detail", ""))

    def test_tenant_isolation(self):
        other_tenant = Tenant.objects.create(
            name="Other", code="other_dup", is_active=True
        )
        other_staff = User.objects.create_user(
            username="other_dup_staff",
            password="test1234",
            tenant=other_tenant,
            is_staff=True,
        )
        TenantMembership.ensure_active(
            tenant=other_tenant, user=other_staff, role="teacher"
        )
        response = self._post_accept(
            self.kept.id, tenant=other_tenant, user=other_staff
        )
        self.assertIn(response.status_code, (403, 404))


class IdentifierMatcherTests(TestCase):
    """
    IdentifierMatcher silent 1-digit error 방어 시나리오.

    워커가 status='ok' 로 보고하더라도 digits 안에 status='ambiguous' 자리가
    하나라도 있으면 시험 내 다른 학생이 1 자리 변형으로 매칭되는지 검증한다.
    모든 자리 ok 면 워커를 신뢰한다 (false positive 0).
    """

    def _make_exam_with_two_close_students(self):
        tenant = Tenant.objects.create(
            name="IDM", code="idm_tenant", is_active=True
        )
        staff = User.objects.create_user(
            username="idm_staff", password="x", tenant=tenant, is_staff=True,
        )
        TenantMembership.ensure_active(tenant=tenant, user=staff, role="teacher")
        lecture = Lecture.objects.create(
            tenant=tenant, title="L", name="L", subject="MATH"
        )
        session = Session.objects.create(lecture=lecture, order=1, title="S")
        exam = Exam.objects.create(
            tenant=tenant,
            title="EXAM",
            subject="MATH",
            exam_type=Exam.ExamType.REGULAR,
            pass_score=0,
            max_score=100,
            max_attempts=1,
        )
        exam.sessions.add(session)
        students = {}
        for code, name in (("12345678", "A"), ("12345679", "B")):
            sr = create_student_account(
                tenant=tenant,
                student_data={
                    "ps_number": f"IDM-{code}",
                    "name": name,
                    "phone": f"010{code}",
                    "parent_phone": "",
                    "omr_code": code,
                    "school_type": "HIGH",
                },
                password="test-password",
            )
            enr = Enrollment.objects.create(
                tenant=tenant,
                student=sr.student,
                lecture=lecture,
                status="ACTIVE",
            )
            SessionEnrollment.objects.create(
                tenant=tenant, session=session, enrollment=enr
            )
            ExamEnrollment.objects.create(exam=exam, enrollment=enr)
            students[code] = enr
        return tenant, exam, students

    def test_status_ok_without_ambiguous_digits_trusts_worker(self):
        from apps.domains.submissions.omr_pipeline.services.identifier_matcher import (
            IdentifierMatcher,
        )

        tenant, exam, students = self._make_exam_with_two_close_students()
        matcher = IdentifierMatcher(tenant=tenant, exam_id=exam.id)
        result = matcher.match({
            "status": "ok",
            "identifier": "12345678",
            "digits": [
                {"digit_index": i, "status": "ok", "value": int("12345678"[i])}
                for i in range(8)
            ],
        })
        self.assertEqual(result.enrollment_id, students["12345678"].id)
        self.assertEqual(result.kind, "exact")
        self.assertFalse(result.needs_review)
        self.assertEqual(result.identifier_status, "matched")

    def test_status_ok_with_one_ambiguous_digit_catches_competitor(self):
        from apps.domains.submissions.omr_pipeline.services.identifier_matcher import (
            IdentifierMatcher,
        )

        tenant, exam, students = self._make_exam_with_two_close_students()
        matcher = IdentifierMatcher(tenant=tenant, exam_id=exam.id)
        digits = [
            {"digit_index": i, "status": "ok", "value": int("12345678"[i])}
            for i in range(7)
        ]
        digits.append({
            "digit_index": 7,
            "status": "ambiguous",
            "value": 8,
            "marks": [{"number": 8}, {"number": 9}],
        })
        result = matcher.match({
            "status": "ok",
            "identifier": "12345678",
            "digits": digits,
        })
        self.assertEqual(result.enrollment_id, students["12345678"].id)
        self.assertEqual(result.kind, "exact_with_competitor")
        self.assertTrue(result.needs_review)
        self.assertIn("IDENTIFIER_AMBIGUOUS_DIGIT", result.review_reasons)
        self.assertEqual(result.identifier_status, "matched_ambiguous")

    def test_status_ambiguous_without_competitor_resolves(self):
        from apps.domains.submissions.omr_pipeline.services.identifier_matcher import (
            IdentifierMatcher,
        )

        tenant = Tenant.objects.create(name="IDM2", code="idm2", is_active=True)
        staff = User.objects.create_user(
            username="idm2_staff", password="x", tenant=tenant, is_staff=True,
        )
        TenantMembership.ensure_active(tenant=tenant, user=staff, role="teacher")
        lecture = Lecture.objects.create(
            tenant=tenant, title="L", name="L", subject="MATH"
        )
        session = Session.objects.create(lecture=lecture, order=1, title="S")
        exam = Exam.objects.create(
            tenant=tenant,
            title="E",
            subject="MATH",
            exam_type=Exam.ExamType.REGULAR,
            pass_score=0,
            max_score=100,
            max_attempts=1,
        )
        exam.sessions.add(session)
        sr = create_student_account(
            tenant=tenant,
            student_data={
                "ps_number": "IDM2-1",
                "name": "Only",
                "phone": "01099887766",
                "parent_phone": "",
                "omr_code": "99887766",
                "school_type": "HIGH",
            },
            password="test-password",
        )
        enr = Enrollment.objects.create(
            tenant=tenant, student=sr.student, lecture=lecture, status="ACTIVE"
        )
        SessionEnrollment.objects.create(
            tenant=tenant, session=session, enrollment=enr
        )
        ExamEnrollment.objects.create(exam=exam, enrollment=enr)
        matcher = IdentifierMatcher(tenant=tenant, exam_id=exam.id)
        digits = [
            {"digit_index": i, "status": "ok", "value": int("99887766"[i])}
            for i in range(7)
        ]
        digits.append({
            "digit_index": 7,
            "status": "ambiguous",
            "value": 6,
            "marks": [{"number": 6}, {"number": 8}, {"number": 0}],
        })
        result = matcher.match({
            "status": "ambiguous",
            "identifier": "99887766",
            "digits": digits,
        })
        self.assertEqual(result.enrollment_id, enr.id)
        self.assertEqual(result.kind, "exact")
        self.assertFalse(result.needs_review)
        self.assertEqual(result.identifier_status, "matched_ambiguous_resolved")

    def test_incomplete_identifier_returns_incomplete(self):
        from apps.domains.submissions.omr_pipeline.services.identifier_matcher import (
            IdentifierMatcher,
        )

        tenant = Tenant.objects.create(name="IDM3", code="idm3", is_active=True)
        exam = Exam.objects.create(
            tenant=tenant,
            title="E",
            subject="MATH",
            exam_type=Exam.ExamType.REGULAR,
            pass_score=0,
            max_score=100,
            max_attempts=1,
        )
        matcher = IdentifierMatcher(tenant=tenant, exam_id=exam.id)
        result = matcher.match({
            "status": "ok",
            "identifier": "1234567?",
        })
        self.assertIsNone(result.enrollment_id)
        self.assertEqual(result.kind, "incomplete")
        self.assertEqual(result.identifier_status, "incomplete")
        self.assertIn("IDENTIFIER_INCOMPLETE", result.review_reasons)

    def test_no_identifier_returns_missing(self):
        from apps.domains.submissions.omr_pipeline.services.identifier_matcher import (
            IdentifierMatcher,
            IdentifierMatchResult,
        )

        tenant = Tenant.objects.create(name="IDM4", code="idm4", is_active=True)
        exam = Exam.objects.create(
            tenant=tenant,
            title="E",
            subject="MATH",
            exam_type=Exam.ExamType.REGULAR,
            pass_score=0,
            max_score=100,
            max_attempts=1,
        )
        matcher = IdentifierMatcher(tenant=tenant, exam_id=exam.id)
        result = matcher.match(None)
        self.assertIsInstance(result, IdentifierMatchResult)
        self.assertIsNone(result.enrollment_id)
        self.assertEqual(result.kind, "missing")


class StateRecoveryTests(TestCase):
    """state_recovery: timeout/late-result OMR 자동 복구."""

    def setUp(self):
        from datetime import timedelta
        from django.utils import timezone as dj_tz

        self.tenant = Tenant.objects.create(
            name="SR", code="state_recovery", is_active=True
        )
        self.staff = User.objects.create_user(
            username="sr_staff", password="x", tenant=self.tenant, is_staff=True,
        )
        self.now = dj_tz.now()
        self.long_ago = self.now - timedelta(minutes=45)
        self.recent = self.now - timedelta(minutes=5)

    def _make_sub(self, *, status: str, updated_minutes_ago: int):
        from datetime import timedelta
        from django.utils import timezone as dj_tz

        s = Submission.objects.create(
            tenant=self.tenant,
            user=self.staff,
            target_type=Submission.TargetType.EXAM,
            target_id=1,
            enrollment_id=None,
            source=Submission.Source.OMR_SCAN,
            status=status,
            file_key="x.jpg",
        )
        # updated_at 을 인위적으로 과거로 (auto_now 우회 — update 쿼리 사용)
        target_dt = dj_tz.now() - timedelta(minutes=updated_minutes_ago)
        Submission.objects.filter(id=s.id).update(updated_at=target_dt)
        s.refresh_from_db()
        return s

    def _make_done_zero_answer_submission(self):
        student_result = create_student_account(
            tenant=self.tenant,
            student_data={
                "ps_number": "SR001",
                "name": "상태복구 학생",
                "phone": "01077770000",
                "parent_phone": "",
                "omr_code": "87654321",
                "school_type": "HIGH",
            },
            password="test1234",
        )
        lecture = Lecture.objects.create(
            tenant=self.tenant, title="SR Lecture", name="SR Lecture", subject="MATH"
        )
        session = Session.objects.create(lecture=lecture, order=1, title="SR Session")
        enrollment = Enrollment.objects.create(
            tenant=self.tenant,
            student=student_result.student,
            lecture=lecture,
            status="ACTIVE",
        )
        SessionEnrollment.objects.create(
            tenant=self.tenant, session=session, enrollment=enrollment
        )
        exam = Exam.objects.create(
            tenant=self.tenant,
            title="SR Exam",
            subject="MATH",
            exam_type=Exam.ExamType.REGULAR,
            pass_score=0,
            max_score=100,
            max_attempts=1,
        )
        exam.sessions.add(session)
        ExamEnrollment.objects.create(exam=exam, enrollment=enrollment)
        sheet = Sheet.objects.create(exam=exam, name="MAIN", total_questions=2)
        q1 = ExamQuestion.objects.create(sheet=sheet, number=1, score=50)
        q2 = ExamQuestion.objects.create(sheet=sheet, number=2, score=50)
        AnswerKey.objects.create(
            exam=exam,
            answers={str(q1.id): "1", str(q2.id): "2"},
        )
        submission = Submission.objects.create(
            tenant=self.tenant,
            user=self.staff,
            target_type=Submission.TargetType.EXAM,
            target_id=exam.id,
            enrollment_id=enrollment.id,
            source=Submission.Source.OMR_SCAN,
            status=Submission.Status.DONE,
            file_key="late-ai.jpg",
        )
        Result.objects.create(
            target_type="exam",
            target_id=exam.id,
            enrollment=enrollment,
            total_score=0,
            max_score=100,
            objective_score=0,
        )
        self.assertFalse(SubmissionAnswer.objects.filter(submission=submission).exists())
        return submission, enrollment, exam

    def _create_late_ai_result(self, submission: Submission):
        from django.apps import apps
        from django.utils import timezone as dj_tz

        AIJobModel = apps.get_model("ai_domain", "AIJobModel")
        AIResultModel = apps.get_model("ai_domain", "AIResultModel")
        job = AIJobModel.objects.create(
            job_id=f"late-ai-{submission.id}",
            job_type="omr_scan",
            status="DONE",
            tenant_id=str(submission.tenant_id),
            source_domain="submissions",
            source_id=str(submission.id),
            completed_at=dj_tz.now(),
        )
        AIResultModel.objects.create(
            job=job,
            payload={
                "submission_id": submission.id,
                "job_id": job.job_id,
                "tenant_id": str(submission.tenant_id),
                "status": "DONE",
                "version": "v15",
                "result": {
                    "aligned": True,
                    "alignment_method": "test",
                    "answers": [
                        {
                            "question_id": 1,
                            "detected": ["1"],
                            "status": "ok",
                            "marking": "1",
                            "confidence": 0.99,
                            "version": "v15",
                        },
                        {
                            "question_id": 2,
                            "detected": ["2"],
                            "status": "ok",
                            "marking": "2",
                            "confidence": 0.99,
                            "version": "v15",
                        },
                    ],
                    "identifier": None,
                },
            },
        )
        return job

    def test_recovers_stuck_grading(self):
        from apps.domains.submissions.omr_pipeline.services.state_recovery import (
            recover_stuck_submissions,
        )

        stuck = self._make_sub(status=Submission.Status.GRADING, updated_minutes_ago=45)
        report = recover_stuck_submissions(actor="test")
        self.assertIn(stuck.id, report.recovered)
        stuck.refresh_from_db()
        self.assertEqual(stuck.status, Submission.Status.FAILED)
        self.assertEqual(stuck.error_message, "stuck:grading_timeout")
        self.assertEqual(
            (stuck.meta or {}).get("state_recovery", {}).get("from_status"),
            Submission.Status.GRADING,
        )

    def test_skips_recent_submissions(self):
        from apps.domains.submissions.omr_pipeline.services.state_recovery import (
            recover_stuck_submissions,
        )

        recent = self._make_sub(
            status=Submission.Status.DISPATCHED, updated_minutes_ago=5
        )
        report = recover_stuck_submissions(actor="test")
        self.assertNotIn(recent.id, report.recovered)
        recent.refresh_from_db()
        self.assertEqual(recent.status, Submission.Status.DISPATCHED)

    def test_dry_run_detects_but_does_not_transition(self):
        from apps.domains.submissions.omr_pipeline.services.state_recovery import (
            recover_stuck_submissions,
        )

        stuck = self._make_sub(
            status=Submission.Status.EXTRACTING, updated_minutes_ago=45
        )
        report = recover_stuck_submissions(actor="test", dry_run=True)
        self.assertEqual(len(report.recovered), 0)
        self.assertTrue(
            any(a.submission_id == stuck.id for a in report.detected)
        )
        stuck.refresh_from_db()
        self.assertEqual(stuck.status, Submission.Status.EXTRACTING)

    def test_non_omr_source_ignored(self):
        from apps.domains.submissions.omr_pipeline.services.state_recovery import (
            recover_stuck_submissions,
        )
        from datetime import timedelta
        from django.utils import timezone as dj_tz

        s = Submission.objects.create(
            tenant=self.tenant,
            user=self.staff,
            target_type=Submission.TargetType.EXAM,
            target_id=1,
            enrollment_id=None,
            source=Submission.Source.OMR_MANUAL,
            status=Submission.Status.GRADING,
            file_key="x.jpg",
        )
        Submission.objects.filter(id=s.id).update(
            updated_at=dj_tz.now() - timedelta(minutes=45)
        )
        report = recover_stuck_submissions(actor="test")
        self.assertNotIn(s.id, report.recovered)

    def test_late_ai_recovery_hydrates_done_zero_score(self):
        from academy.application.use_cases.omr.late_answer_recovery import (
            recover_late_ai_answers,
        )

        submission, enrollment, exam = self._make_done_zero_answer_submission()
        self._create_late_ai_result(submission)

        report = recover_late_ai_answers(actor="test")

        self.assertIn(submission.id, report.recovered)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.DONE)
        self.assertEqual(
            SubmissionAnswer.objects.filter(submission=submission).count(),
            2,
        )
        self.assertEqual(
            (submission.meta or {}).get("late_ai_answer_recovery", {}).get("actor"),
            "test",
        )
        self.assertTrue(
            Result.objects.filter(
                target_type="exam",
                target_id=exam.id,
                enrollment_id=enrollment.id,
                total_score=100,
                max_score=100,
            ).exists()
        )

    def test_late_callback_acknowledges_discard_without_grading_or_writes(self):
        from django.apps import apps
        from apps.domains.ai.callbacks import dispatch_ai_result_to_domain

        submission, _enrollment, _exam = self._make_done_zero_answer_submission()
        Submission.objects.filter(pk=submission.pk).update(
            status=Submission.Status.FAILED, error_message="discarded:wrong_upload",
            meta={"discarded": {"reason": "wrong_upload"}},
        )
        job = self._create_late_ai_result(submission)
        payload = apps.get_model("ai_domain", "AIResultModel").objects.get(job=job).payload
        before = Submission.objects.filter(pk=submission.pk).values().get()
        with patch("academy.application.use_cases.omr.grading_readiness.grade_omr_submission_if_ready") as grade:
            handled = dispatch_ai_result_to_domain(
                job_id=job.job_id, status="DONE", result_payload=payload, error=None,
                source_domain="submissions", source_id=str(submission.id), tier="basic",
            )
        self.assertTrue(handled)
        grade.assert_not_called()
        self.assertEqual(Submission.objects.filter(pk=submission.pk).values().get(), before)
        self.assertFalse(submission.answers.exists())

    def test_unmatched_timeout_and_teacher_retry_accept_only_the_new_result(self):
        from copy import deepcopy
        from datetime import timedelta
        from django.apps import apps

        from academy.framework.workers.ai_sqs_worker import _dispatch_terminal_callback_from_message
        from apps.domains.submissions.omr_pipeline.services.state_recovery import recover_stuck_submissions
        from apps.domains.submissions.services.dispatcher import dispatch_submission
        from apps.domains.submissions.views.submission_view import SubmissionViewSet

        submission, _, _ = self._make_done_zero_answer_submission()
        AIJobModel = apps.get_model("ai_domain", "AIJobModel")
        AIResultModel = apps.get_model("ai_domain", "AIResultModel")
        old = self._create_late_ai_result(submission)
        Submission.objects.filter(pk=submission.pk).update(
            status=Submission.Status.DISPATCHED, enrollment_id=None, updated_at=self.now - timedelta(hours=3),
        )
        self.assertIn(submission.pk, recover_stuck_submissions().recovered)
        envelope = {"tenant_id": str(self.tenant.pk)}

        def deliver(job):
            self.assertTrue(_dispatch_terminal_callback_from_message(job.job_id, envelope, "basic"))

        failed = Submission.objects.filter(pk=submission.pk).values().get()
        self.assertEqual(failed["status"], Submission.Status.FAILED)
        deliver(old)
        self.assertEqual(Submission.objects.filter(pk=submission.pk).values().get(), failed)
        self.assertFalse(submission.answers.exists())

        def dispatch_after_old_delivery(retried):
            # The retry endpoint releases its first lock before redispatch.
            deliver(old)
            retried.refresh_from_db()
            self.assertEqual(retried.status, Submission.Status.SUBMITTED)
            self.assertFalse(retried.answers.exists())
            dispatch_submission(retried)

        TenantMembership.ensure_active(tenant=self.tenant, user=self.staff, role="owner")
        request = APIRequestFactory().post("/retry/", {}, format="json")
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)
        with (
            patch("apps.domains.submissions.views.submission_view.dispatch_submission", dispatch_after_old_delivery),
            patch("apps.domains.submissions.services.dispatcher._build_ai_payload", return_value=envelope),
        ):
            response = SubmissionViewSet.as_view({"post": "retry"})(request, pk=submission.pk)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], Submission.Status.DISPATCHED)
        new = AIJobModel.objects.exclude(pk=old.pk).get(source_domain="submissions", source_id=str(submission.pk))
        deliver(old)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.DISPATCHED)
        self.assertFalse(submission.answers.exists())

        payload = deepcopy(AIResultModel.objects.get(job=old).payload)
        payload["job_id"] = new.job_id
        answer = payload["result"]["answers"][0]
        answer.update(detected=["2"], marking="2")
        new.status = "DONE"
        new.save(update_fields=["status"])
        AIResultModel.objects.create(job=new, payload=payload)
        deliver(new)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.NEEDS_IDENTIFICATION)
        answers = list(submission.answers.order_by("id").values())
        self.assertEqual(len(answers), 2)
        recognition = OMRRecognitionRun.objects.get(submission=submission)
        self.assertEqual(recognition.job_id, new.job_id)
        self.assertEqual(recognition.raw_result["answers"][0]["detected"], ["2"])
        after = Submission.objects.filter(pk=submission.pk).values().get()
        deliver(old)
        deliver(new)
        self.assertEqual(Submission.objects.filter(pk=submission.pk).values().get(), after)
        self.assertEqual(list(submission.answers.order_by("id").values()), answers)

    def test_legacy_unmatched_scan_accepts_its_first_result_once(self):
        from academy.framework.workers.ai_sqs_worker import _dispatch_terminal_callback_from_message

        submission, _, _ = self._make_done_zero_answer_submission()
        Submission.objects.filter(pk=submission.pk).update(
            status=Submission.Status.NEEDS_IDENTIFICATION, enrollment_id=None,
        )
        job = self._create_late_ai_result(submission)
        for _ in range(2):
            self.assertTrue(_dispatch_terminal_callback_from_message(job.job_id, {"tenant_id": str(self.tenant.pk)}, "basic"))
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.NEEDS_IDENTIFICATION)
        self.assertEqual(submission.answers.count(), 2)
        self.assertEqual(submission.omr_recognition_runs.count(), 1)

    def test_recovery_does_not_select_an_old_result_when_latest_job_is_pending(self):
        from django.apps import apps
        from academy.application.use_cases.omr.late_answer_recovery import detect_late_ai_answer_candidates

        submission, _, _ = self._make_done_zero_answer_submission()
        AIJobModel = apps.get_model("ai_domain", "AIJobModel")
        old = self._create_late_ai_result(submission)
        self.assertIn(submission.pk, [row.submission_id for row in detect_late_ai_answer_candidates()])
        AIJobModel.objects.create(job_id="retry-pending", job_type=old.job_type, status="PENDING",
                                  tenant_id=old.tenant_id, source_domain=old.source_domain, source_id=old.source_id)
        self.assertNotIn(submission.pk, [row.submission_id for row in detect_late_ai_answer_candidates()])
        self.assertFalse(submission.answers.exists())

    def test_late_ai_callback_recovers_state_timeout_failure(self):
        from django.apps import apps

        from apps.domains.ai.callbacks import dispatch_ai_result_to_domain

        submission, enrollment, exam = self._make_done_zero_answer_submission()
        Submission.objects.filter(id=submission.id).update(
            status=Submission.Status.FAILED,
            error_message="stuck:dispatched_timeout",
            meta={
                "state_recovery": {
                    "from_status": Submission.Status.DISPATCHED,
                    "reason": "dispatched_timeout",
                }
            },
        )
        job = self._create_late_ai_result(submission)
        AIResultModel = apps.get_model("ai_domain", "AIResultModel")
        result_payload = AIResultModel.objects.get(job=job).payload

        handled = dispatch_ai_result_to_domain(
            job_id=job.job_id,
            status="DONE",
            result_payload=result_payload,
            error=None,
            source_domain="submissions",
            source_id=str(submission.id),
            tier="basic",
        )

        self.assertTrue(handled)
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.DONE)
        self.assertEqual(submission.error_message, "")
        self.assertEqual(
            SubmissionAnswer.objects.filter(submission=submission).count(),
            2,
        )
        self.assertTrue(
            Result.objects.filter(
                target_type="exam",
                target_id=exam.id,
                enrollment_id=enrollment.id,
                total_score=100,
                max_score=100,
            ).exists()
        )
        self.assertEqual(
            ResultFact.objects.filter(
                target_type="exam",
                target_id=exam.id,
                enrollment_id=enrollment.id,
                submission_id=submission.id,
            ).count(),
            2,
        )
        legacy_result = ExamResult.objects.get(submission=submission)
        self.assertEqual(legacy_result.status, ExamResult.Status.FINAL)
        self.assertIsNotNone(legacy_result.finalized_at)

    def test_late_ai_recovery_dry_run_does_not_write(self):
        from academy.application.use_cases.omr.late_answer_recovery import (
            recover_late_ai_answers,
        )

        submission, enrollment, exam = self._make_done_zero_answer_submission()
        self._create_late_ai_result(submission)

        report = recover_late_ai_answers(actor="test", dry_run=True)

        self.assertTrue(
            any(candidate.submission_id == submission.id for candidate in report.detected)
        )
        self.assertEqual(report.recovered, [])
        submission.refresh_from_db()
        self.assertEqual(submission.status, Submission.Status.DONE)
        self.assertFalse(SubmissionAnswer.objects.filter(submission=submission).exists())
        self.assertTrue(
            Result.objects.filter(
                target_type="exam",
                target_id=exam.id,
                enrollment_id=enrollment.id,
                total_score=0,
            ).exists()
        )

    def test_management_command_runs_late_ai_answer_recovery(self):
        from io import StringIO
        from django.core.management import call_command

        submission, _enrollment, _exam = self._make_done_zero_answer_submission()
        self._create_late_ai_result(submission)
        out = StringIO()

        call_command("recover_stuck_omr_submissions", stdout=out)

        self.assertIn("late_ai_detected=1", out.getvalue())
        self.assertIn("late_ai_recovered=1", out.getvalue())
        self.assertEqual(
            SubmissionAnswer.objects.filter(submission=submission).count(),
            2,
        )
