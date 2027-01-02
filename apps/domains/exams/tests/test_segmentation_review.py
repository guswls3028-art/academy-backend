from io import BytesIO
from unittest.mock import patch

from PIL import Image

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.exams.models import (
    AnswerKey,
    Exam,
    ExamQuestion,
    ExamQuestionProposal,
    QuestionExplanation,
    Sheet,
)
from apps.domains.exams.views.segmentation_review_view import (
    ExamSegmentationApproveView,
    ExamSegmentationReviewView,
    _retire_replaced_crops,
)


class ExamSegmentationReviewTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.tenant = Tenant.objects.create(name="Review", code="review", is_active=True)
        self.other = Tenant.objects.create(name="Other", code="other", is_active=True)
        self.user = get_user_model().objects.create_user(
            username="review-admin", password="pw", tenant=self.tenant, is_staff=True
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=self.user, role="admin")
        self.exam = Exam.objects.create(
            tenant=self.tenant,
            title="원본 해설 시험",
            exam_type=Exam.ExamType.REGULAR,
            grading_mode=Exam.GradingMode.WRITTEN,
            max_score=100,
            segmentation_status=Exam.SegmentationStatus.REVIEW_REQUIRED,
        )
        self.p1 = ExamQuestionProposal.objects.create(
            exam=self.exam,
            position=1,
            number=1,
            detected_number=1,
            problem_image_key=f"tenants/{self.tenant.id}/exams/questions/{self.exam.id}/q001.png",
            explanation_image_key=f"tenants/{self.tenant.id}/exams/explanations/{self.exam.id}/q001.png",
            region_meta={
                "source_render_mode": "source_content_reconstruction",
                "source_attachment_image_key": (
                    f"tenants/{self.tenant.id}/exams/explanations-review/"
                    f"{self.exam.id}/q001-source-attachment.png"
                ),
                "source_attachment_requires_review": True,
                "answer_candidate": "4",
                "answer_source_image_key": (
                    f"tenants/{self.tenant.id}/exams/answer-sources/"
                    f"{self.exam.id}/page-001.png"
                ),
                "answer_source_requested": True,
                "explanation_source_requested": True,
                "paired_source_status": "partial",
                "source_issues": ["explanation_coverage_incomplete"],
            },
            engine="hwp_endnote",
        )
        self.p2 = ExamQuestionProposal.objects.create(
            exam=self.exam,
            position=2,
            number=2,
            detected_number=2,
            problem_image_key=f"tenants/{self.tenant.id}/exams/questions/{self.exam.id}/q002.png",
            explanation_text="직접 쓴 풀이",
            engine="hwp_endnote",
        )
        # The asset-upload endpoint creates this placeholder before segmentation.
        Sheet.objects.create(exam=self.exam, name="MAIN", total_questions=0)

    def _request(self, method, path, data=None):
        request = getattr(self.factory, method)(path, data or {}, format="json")
        request.tenant = self.tenant
        force_authenticate(request, user=self.user)
        return request

    @patch(
        "apps.domains.exams.views.segmentation_review_view.generate_presigned_get_url_storage",
        side_effect=lambda **kwargs: f"https://files.test/{kwargs['key']}",
    )
    def test_review_lists_problem_and_teacher_explanation(self, _presign):
        response = ExamSegmentationReviewView.as_view()(
            self._request("get", "/review"), exam_id=self.exam.id
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["items"]), 2)
        self.assertEqual(response.data["paired_source_status"], "partial")
        self.assertEqual(
            response.data["source_issues"],
            ["explanation_coverage_incomplete"],
        )
        self.assertFalse(response.data["requires_segmentation_acknowledgement"])
        self.assertTrue(response.data["answer_source_requested"])
        self.assertTrue(response.data["explanation_source_requested"])
        self.assertTrue(response.data["items"][0]["has_teacher_explanation"])
        self.assertTrue(response.data["items"][0]["crop_adjustable"])
        self.assertEqual(response.data["items"][0]["problem_crop_ratio"], 1.0)
        self.assertIn("q001.png", response.data["items"][0]["explanation_image_url"])
        self.assertIn(
            "q001-source-attachment.png",
            response.data["items"][0]["source_attachment_image_url"],
        )
        self.assertTrue(
            response.data["items"][0]["source_attachment_requires_review"]
        )
        self.assertFalse(response.data["items"][0]["explanation_text_requires_review"])
        self.assertTrue(response.data["items"][1]["explanation_text_requires_review"])
        self.assertEqual(response.data["items"][0]["answer"], "4")
        self.assertIn(
            "answer-sources",
            response.data["items"][0]["answer_source_image_url"],
        )

    @patch("apps.domains.ai.gateway.dispatch_job")
    @patch("apps.domains.exams.views.segmentation_review_view.generate_presigned_get_url_storage", return_value="ok")
    def test_warnings_survive_reload_and_require_explicit_confirmation(self, _presign, _dispatch):
        self.p1.region_meta.update(unmatched_answer_numbers=[4], missing_question_numbers=[3])
        self.p1.save(update_fields=["region_meta"])
        self.p2.region_meta = {"quality_flags": ["choices_clipped"]}
        self.p2.save(update_fields=["region_meta"])
        data = {"items": [{"id": p.pk, "number": p.number, "included": True, "answer": "4"}
                          for p in (self.p1, self.p2)]}

        def approve():
            return ExamSegmentationApproveView.as_view()(
                self._request("post", "/approve", data), exam_id=self.exam.id,
            )

        for value in (False, "true", 1):
            data["acknowledge_segmentation_warnings"] = value
            self.assertEqual(approve().status_code, 400)
            self.assertFalse(ExamQuestion.objects.filter(sheet__exam=self.exam).exists())
            self.assertFalse(AnswerKey.objects.filter(exam=self.exam).exists())
        state = ExamSegmentationReviewView.as_view()(self._request("get", "/review"), exam_id=self.exam.id).data
        self.assertTrue(state["requires_segmentation_acknowledgement"])
        self.assertEqual(state["missing_question_numbers"], [3])
        self.assertEqual(state["unmatched_answer_numbers"], [4])
        self.assertEqual(state["items"][1]["quality_flags"], ["choices_clipped"])
        data["acknowledge_segmentation_warnings"] = True
        response = approve()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(ExamQuestion.objects.filter(sheet__exam=self.exam).count(), 2)

    @patch("apps.domains.ai.gateway.dispatch_job")
    def test_text_only_ocr_is_not_saved_when_reviewer_does_not_confirm_it(self, _dispatch):
        response = ExamSegmentationApproveView.as_view()(
            self._request(
                "post",
                "/approve",
                {
                    "items": [
                        {"id": self.p1.id, "number": 1, "included": False},
                        {
                            "id": self.p2.id,
                            "number": 2,
                            "included": True,
                            "include_explanation_text": False,
                        },
                    ]
                },
            ),
            exam_id=self.exam.id,
        )

        self.assertEqual(response.status_code, 200, response.data)
        question = ExamQuestion.objects.get(sheet__exam=self.exam)
        self.assertFalse(QuestionExplanation.objects.filter(question=question).exists())

    @patch("apps.domains.ai.gateway.dispatch_job")
    def test_approve_can_renumber_exclude_and_preserves_source_explanation(self, dispatch):
        response = ExamSegmentationApproveView.as_view()(
            self._request(
                "post",
                "/approve",
                {
                    "items": [
                        {"id": self.p1.id, "number": 3, "included": True},
                        {"id": self.p2.id, "number": 2, "included": False},
                    ]
                },
            ),
            exam_id=self.exam.id,
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.exam.refresh_from_db()
        self.assertEqual(self.exam.segmentation_status, Exam.SegmentationStatus.READY)
        question = ExamQuestion.objects.get(sheet__exam=self.exam)
        self.assertEqual(question.sheet.total_questions, 1)
        self.assertEqual(question.number, 3)
        self.assertEqual(question.score, 100)
        explanation = QuestionExplanation.objects.get(question=question)
        self.assertEqual(explanation.source, QuestionExplanation.Source.SOURCE_FILE)
        self.assertTrue(explanation.image_key.endswith("q001.png"))
        self.assertEqual(
            AnswerKey.objects.get(exam=self.exam).answers,
            {str(question.id): "4"},
        )
        self.assertFalse(ExamQuestionProposal.objects.filter(exam=self.exam).exists())
        dispatch.assert_called_once()

    @patch("apps.domains.ai.gateway.dispatch_job")
    def test_approve_saves_teacher_reviewed_answer_by_created_question_id(
        self,
        _dispatch,
    ):
        response = ExamSegmentationApproveView.as_view()(
            self._request(
                "post",
                "/approve",
                {
                    "items": [
                        {
                            "id": self.p1.id,
                            "number": 7,
                            "included": True,
                            "answer": "2|4",
                        },
                        {"id": self.p2.id, "number": 2, "included": False},
                    ]
                },
            ),
            exam_id=self.exam.id,
        )

        self.assertEqual(response.status_code, 200, response.data)
        question = ExamQuestion.objects.get(sheet__exam=self.exam)
        self.assertEqual(question.number, 7)
        self.assertEqual(
            AnswerKey.objects.get(exam=self.exam).answers,
            {str(question.id): "2|4"},
        )

    @patch("apps.domains.ai.gateway.dispatch_job")
    def test_review_without_answer_file_saves_teacher_answer_on_renumbered_question(self, _dispatch):
        self.p1.region_meta = {}
        self.p1.save(update_fields=["region_meta"])
        response = ExamSegmentationApproveView.as_view()(
            self._request("post", "/approve", {"items": [
                {"id": self.p1.pk, "number": 9, "included": True, "answer": 0},
                {"id": self.p2.pk, "number": 1, "included": True, "answer": ""},
            ]}),
            exam_id=self.exam.pk,
        )
        self.assertEqual(response.status_code, 200, response.data)
        answered = ExamQuestion.objects.get(sheet__exam=self.exam, number=9)
        self.assertEqual(AnswerKey.objects.get(exam=self.exam).answers, {str(answered.pk): "0"})

    @patch("apps.domains.exams.views.segmentation_review_view.generate_presigned_get_url_storage")
    def test_shared_answer_page_is_signed_once_per_review(self, sign):
        key = self.p1.region_meta["answer_source_image_key"]
        self.p2.region_meta = {"answer_source_image_key": key}
        self.p2.save(update_fields=["region_meta"])
        sign.side_effect = lambda *, key, **_: f"https://files.test/{key}"
        for visit in range(1, 3):
            response = ExamSegmentationReviewView.as_view()(
                self._request("get", "/review"), exam_id=self.exam.pk,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual([item["answer_source_image_url"] for item in response.data["items"]],
                             [f"https://files.test/{key}"] * 2)
            self.assertEqual(sum(call.kwargs["key"] == key for call in sign.call_args_list), visit)

    @patch("apps.domains.ai.gateway.dispatch_job")
    def test_approval_distributes_ten_points_across_sixty_questions(self, _dispatch):
        self.exam.max_score = 10
        self.exam.save(update_fields=["max_score"])
        ExamQuestionProposal.objects.bulk_create([
            ExamQuestionProposal(exam=self.exam, position=n, number=n) for n in range(3, 61)
        ])
        items = [{"id": p.pk, "number": p.number} for p in self.exam.question_proposals.all()]
        response = ExamSegmentationApproveView.as_view()(
            self._request("post", "/approve", {"items": items}), exam_id=self.exam.pk,
        )
        self.assertEqual(response.status_code, 200, response.data)
        scores = list(ExamQuestion.objects.filter(sheet__exam=self.exam)
                      .order_by("number").values_list("score", flat=True))
        self.assertGreaterEqual(min(scores), 0)
        self.assertEqual(scores, [0.17] * 40 + [0.16] * 20)

    def test_invalid_legacy_maximum_leaves_proposals_available_to_review(self):
        self.exam.max_score = -1
        self.exam.pass_score = -1
        self.exam.save(update_fields=["max_score", "pass_score"])
        items = [{"id": p.pk, "number": p.number} for p in self.exam.question_proposals.all()]
        response = ExamSegmentationApproveView.as_view()(
            self._request("post", "/approve", {"items": items}), exam_id=self.exam.pk,
        )
        self.assertEqual(response.status_code, 400)
        self.exam.refresh_from_db()
        self.assertEqual(self.exam.segmentation_status, Exam.SegmentationStatus.REVIEW_REQUIRED)
        self.assertEqual(self.exam.question_proposals.count(), 2)
        self.assertFalse(ExamQuestion.objects.filter(sheet__exam=self.exam).exists())

    @patch("apps.domains.ai.gateway.dispatch_job")
    def test_choice_repair_preserves_printed_number_and_matches_omr(self, _dispatch):
        self.exam.grading_mode = Exam.GradingMode.CHOICE
        self.exam.save(update_fields=["grading_mode", "updated_at"])
        items = [
            {"id": self.p1.id, "number": 3, "included": True, "answer": "2"},
            {"id": self.p2.id, "number": 2, "included": False},
        ]
        approve = ExamSegmentationApproveView.as_view()
        denied = approve(self._request("post", "/approve", {"items": items}), exam_id=self.exam.id)
        self.assertEqual(denied.status_code, 400)
        self.assertIn("OMR", str(denied.data["items"]))
        self.assertFalse(ExamQuestion.objects.filter(sheet__exam=self.exam).exists())
        self.assertEqual(self.exam.question_proposals.count(), 2)
        items[0]["number"] = 1
        saved = approve(self._request("post", "/approve", {"items": items}), exam_id=self.exam.id)
        self.assertEqual(saved.status_code, 200, saved.data)
        q = ExamQuestion.objects.get(sheet__exam=self.exam)
        self.assertEqual((q.number, q.sheet.total_questions, q.question_kind), (1, 1, "choice"))
        self.assertEqual(q.region_meta["detected_number"], self.p1.detected_number)
        self.assertEqual(AnswerKey.objects.get(exam=self.exam).answers[str(q.pk)], "2")

    @patch("apps.domains.ai.gateway.dispatch_job")
    def test_mixed_approval_uses_final_number_for_kind_and_answer(self, _dispatch):
        self.exam.grading_mode = Exam.GradingMode.MIXED
        self.exam.choice_question_count = 1
        self.exam.save(update_fields=["grading_mode", "choice_question_count", "updated_at"])
        items = [
            {"id": self.p1.id, "number": 2, "included": True, "answer": ""},
            {"id": self.p2.id, "number": 1, "included": True, "answer": "4"},
        ]
        single = [{**items[0], "included": False}, items[1]]
        rejected = ExamSegmentationApproveView.as_view()(
            self._request("post", "/approve", {"items": single}), exam_id=self.exam.id,
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("혼합형", str(rejected.data["items"]))
        self.assertEqual(self.exam.question_proposals.count(), 2)
        saved = ExamSegmentationApproveView.as_view()(
            self._request("post", "/approve", {"items": items}), exam_id=self.exam.id,
        )
        self.assertEqual(saved.status_code, 200, saved.data)
        a, b = ExamQuestion.objects.filter(sheet__exam=self.exam).order_by("number")
        self.assertEqual((a.question_kind, b.question_kind), ("choice", "essay"))
        self.assertEqual(a.image_key, self.p2.problem_image_key)
        self.assertEqual(AnswerKey.objects.get(exam=self.exam).answers, {str(a.pk): "4"})

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    @patch("apps.domains.ai.gateway.dispatch_job")
    def test_mixed_workbook_must_stay_in_the_final_choice_range(self, _dispatch):
        from apps.core.models import Program

        self.tenant.code = "qa-jsw-mixed"
        self.tenant.save(update_fields=["code"])
        Program.objects.filter(tenant=self.tenant).update(feature_flags={"jsw_academy": True})
        self.exam.grading_mode = Exam.GradingMode.MIXED
        self.exam.choice_question_count = 1
        self.exam.save(update_fields=["grading_mode", "choice_question_count"])
        key = "[순서] D-B-C"
        self.p1.region_meta["answer_candidate"] = key
        self.p1.save(update_fields=["region_meta"])
        items = [
            {"id": self.p1.pk, "number": 2, "answer": key},
            {"id": self.p2.pk, "number": 1, "answer": "4"},
        ]
        approve = ExamSegmentationApproveView.as_view()
        denied = approve(self._request("post", "/approve", {"items": items}), exam_id=self.exam.pk)
        self.assertEqual(denied.status_code, 400, denied.data)
        self.assertIn("선택형", str(denied.data))
        self.assertFalse(AnswerKey.objects.filter(exam=self.exam).exists())
        self.assertEqual(self.exam.question_proposals.count(), 2)
        items[0]["number"], items[1]["number"], items[1]["answer"] = 1, 2, ""
        saved = approve(self._request("post", "/approve", {"items": items}), exam_id=self.exam.pk)
        self.assertEqual(saved.status_code, 200, saved.data)
        first = ExamQuestion.objects.get(sheet__exam=self.exam, number=1)
        self.assertEqual(AnswerKey.objects.get(exam=self.exam).answers, {str(first.pk): key})

    @patch("apps.domains.ai.gateway.dispatch_job")
    def test_mixed_does_not_silently_move_boundary_and_rechecks_reviewed_settings(self, _dispatch):
        self.exam.grading_mode = Exam.GradingMode.MIXED
        self.exam.choice_question_count = 2
        self.exam.save(update_fields=["grading_mode", "choice_question_count", "updated_at"])
        items = [
            {"id": self.p1.pk, "number": 1, "answer": "4"},
            {"id": self.p2.pk, "number": 2, "answer": ""},
        ]
        approve = ExamSegmentationApproveView.as_view()
        expected = {"reviewed_grading_mode": "mixed", "reviewed_choice_count": 2}
        for supplied in ({}, {"mixed_choice_count": 1},
                         {**expected, "mixed_choice_count": True},
                         {**expected, "reviewed_choice_count": 3, "mixed_choice_count": 1},
                         {**expected, "mixed_choice_count": 2}):
            denied = approve(self._request("post", "/approve", {"items": items, **supplied}), exam_id=self.exam.id)
            self.assertEqual(denied.status_code, 400, (supplied, denied.data))
        self.exam.refresh_from_db()
        self.assertEqual(self.exam.choice_question_count, 2)
        self.assertEqual(self.exam.question_proposals.count(), 2)
        self.assertFalse(ExamQuestion.objects.filter(sheet__exam=self.exam).exists())
        result = approve(self._request("post", "/approve", {
            "items": items, **expected, "mixed_choice_count": 1,
        }), exam_id=self.exam.id)
        self.assertEqual(result.status_code, 200, result.data)
        self.exam.refresh_from_db()
        self.assertEqual((self.exam.choice_question_count, self.exam.sheet.choice_count), (1, 1))
        self.assertEqual(list(ExamQuestion.objects.filter(sheet__exam=self.exam).order_by("number")
                              .values_list("question_kind", flat=True)), ["choice", "essay"])

    @patch("apps.domains.ai.gateway.dispatch_job")
    def test_legacy_whole_image_approval_ignores_unchanged_or_excluded_ratios(self, _dispatch):
        self.p1.problem_crop_ratio = 1
        self.p1.save(update_fields=["problem_crop_ratio"])
        items = [
            {"id": self.p1.pk, "number": 1, "problem_crop_ratio": 0.99},
            {"id": self.p2.pk, "number": 2, "problem_crop_ratio": 1, "included": False},
        ]
        approve = ExamSegmentationApproveView.as_view()
        denied = approve(self._request("post", "/approve", {"items": items}), exam_id=self.exam.id)
        self.assertEqual(denied.status_code, 400, denied.data)
        self.assertIn("8~98%", str(denied.data["items"]))
        items[0]["problem_crop_ratio"] = 1
        saved = approve(self._request("post", "/approve", {"items": items}), exam_id=self.exam.id)
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(ExamQuestion.objects.get(sheet__exam=self.exam).image_key, self.p1.problem_image_key)

    def test_choice_approval_fails_closed_when_requested_answer_is_missing(self):
        self.exam.grading_mode = Exam.GradingMode.CHOICE
        self.exam.save(update_fields=["grading_mode", "updated_at"])

        response = ExamSegmentationApproveView.as_view()(
            self._request(
                "post",
                "/approve",
                {
                    "items": [
                        {"id": self.p1.id, "number": 1, "included": True},
                        {"id": self.p2.id, "number": 2, "included": True},
                    ]
                },
            ),
            exam_id=self.exam.id,
        )

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("2번", str(response.data["items"]))
        self.assertFalse(ExamQuestion.objects.filter(sheet__exam=self.exam).exists())
        self.assertFalse(AnswerKey.objects.filter(exam=self.exam).exists())
        self.exam.refresh_from_db()
        self.assertEqual(
            self.exam.segmentation_status,
            Exam.SegmentationStatus.REVIEW_REQUIRED,
        )

    @patch("apps.domains.ai.gateway.dispatch_job")
    def test_approve_can_explicitly_choose_reviewed_source_attachment(self, _dispatch):
        response = ExamSegmentationApproveView.as_view()(
            self._request(
                "post",
                "/approve",
                {
                    "items": [
                        {
                            "id": self.p1.id,
                            "number": 1,
                            "included": True,
                            "explanation_variant": "source_attachment",
                        },
                        {"id": self.p2.id, "number": 2, "included": False},
                    ]
                },
            ),
            exam_id=self.exam.id,
        )

        self.assertEqual(response.status_code, 200, response.data)
        question = ExamQuestion.objects.get(sheet__exam=self.exam)
        explanation = QuestionExplanation.objects.get(question=question)
        self.assertEqual(
            question.region_meta["explanation_variant"],
            "source_attachment",
        )
        self.assertTrue(explanation.image_key.endswith("q001-source-attachment.png"))

    @patch("apps.domains.ai.gateway.dispatch_job")
    @patch(
        "apps.domains.exams.views.segmentation_review_view."
        "delete_object_r2_storage"
    )
    @patch(
        "apps.domains.exams.views.segmentation_review_view."
        "upload_fileobj_to_r2_storage"
    )
    @patch(
        "apps.domains.exams.views.segmentation_review_view."
        "get_object_bytes_r2_storage"
    )
    def test_approve_recrops_single_hwp_problem_before_canonical_save(
        self,
        get_source,
        upload_crop,
        delete_object,
        _dispatch,
    ):
        source = BytesIO()
        Image.new("RGB", (100, 1000), "white").save(source, format="PNG")
        get_source.return_value = source.getvalue()
        self.p1.problem_crop_ratio = 0.3
        self.p1.save(update_fields=["problem_crop_ratio", "updated_at"])

        with self.captureOnCommitCallbacks(execute=True):
            response = ExamSegmentationApproveView.as_view()(
                self._request(
                    "post",
                    "/approve",
                    {
                        "items": [
                            {
                                "id": self.p1.id,
                                "number": 1,
                                "included": True,
                                "problem_crop_ratio": 0.62,
                            },
                            {"id": self.p2.id, "number": 2, "included": False},
                        ]
                    },
                ),
                exam_id=self.exam.id,
            )
            delete_object.assert_not_called()

        self.assertEqual(response.status_code, 200, response.data)
        question = ExamQuestion.objects.get(sheet__exam=self.exam)
        self.assertEqual(question.region_meta["problem_crop_ratio"], 0.62)
        self.assertIn("-r6200-", question.image_key)
        self.assertTrue(question.image_key.endswith(".png"))
        upload_crop.assert_called_once()
        uploaded = upload_crop.call_args.kwargs["fileobj"].getvalue()
        with Image.open(BytesIO(uploaded)) as crop:
            self.assertEqual(crop.size, (100, 620))
        delete_object.assert_called_once_with(key=self.p1.problem_image_key)

    @patch("apps.domains.exams.views.segmentation_review_view.delete_object_r2_storage")
    def test_replaced_crops_keep_referenced_and_retryable_images(self, delete_object):
        prefix = f"tenants/{self.tenant.pk}/exams/questions/{self.exam.pk}/"
        shared_key = prefix + "q003.png"
        ExamQuestion.objects.create(
            sheet=Sheet.objects.get(exam=self.exam), number=3, image_key=shared_key, score=1,
        )
        _retire_replaced_crops(self.tenant.pk, self.exam.pk, {
            shared_key, self.p1.problem_image_key, prefix + "a" * 64 + "/q004.png",
            f"tenants/{self.other.pk}/exams/questions/{self.exam.pk}/q005.png",
        })
        delete_object.assert_not_called()

    def test_other_tenant_exam_fails_closed(self):
        other_exam = Exam.objects.create(
            tenant=self.other,
            title="타 학원",
            exam_type=Exam.ExamType.REGULAR,
            segmentation_status=Exam.SegmentationStatus.REVIEW_REQUIRED,
        )
        response = ExamSegmentationReviewView.as_view()(
            self._request("get", "/review"), exam_id=other_exam.id
        )
        self.assertEqual(response.status_code, 404)

    def test_approve_rejects_non_boolean_included_value(self):
        response = ExamSegmentationApproveView.as_view()(
            self._request(
                "post",
                "/approve",
                {
                    "items": [
                        {"id": self.p1.id, "number": 1, "included": "false"},
                        {"id": self.p2.id, "number": 2, "included": True},
                    ]
                },
            ),
            exam_id=self.exam.id,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("포함 여부", str(response.data))
