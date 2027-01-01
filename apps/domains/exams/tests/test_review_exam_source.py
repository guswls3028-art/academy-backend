"""Existing-source job staging, scoped publication and non-destructive approval."""

from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.exams.management.commands import review_exam_source as command
from apps.domains.exams.models import (
    AnswerKey, Exam, ExamAsset, ExamQuestion, ExamQuestionProposal, QuestionExplanation, Sheet,
)
from apps.domains.exams.views.question_images import QuestionImagesView
from apps.domains.exams.views.segmentation_review_view import ExamSegmentationReviewView, ExamSegmentationApproveView
from apps.support.exams.view_dependencies import get_exam_ai_job_model


class StoredExamReviewTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(code="qa-rerun", name="QA")
        self.user = get_user_model().objects.create_user(username="teacher", tenant=self.tenant, is_staff=True)
        TenantMembership.ensure_active(tenant=self.tenant, user=self.user, role="teacher")
        self.exam = Exam.objects.create(tenant=self.tenant, title="QA", segmentation_status="ready")
        self.args = {"tenant_id": self.tenant.pk, "exam_id": self.exam.pk}
        self.sheet = Sheet.objects.create(exam=self.exam, total_questions=1, choice_count=1)
        self.row = ExamQuestion.objects.create(sheet=self.sheet, number=1, score=6, question_kind="choice")
        self.key = AnswerKey.objects.create(exam=self.exam, answers={str(self.row.pk): "3"})
        self.prefix = f"tenants/{self.tenant.pk}/exams/"
        self.asset = ExamAsset.objects.create(exam=self.exam, asset_type="problem_source",
                                             file_key=self.prefix + "pdf-extract/test.pdf")
        self.enterContext(patch.object(command, "generate_presigned_get_url_storage", return_value="test.pdf"))
        for module in ("question_images", "segmentation_review_view"):
            self.enterContext(patch("apps.domains.exams.views." + module + ".generate_presigned_get_url_storage",
                                    return_value="ok"))
        self.job = None
        self.dispatch = self.enterContext(patch.object(command, "dispatch_ai_job", side_effect=self.queue))

    def queue(self, **kwargs):
        job_id = "qa-job" if self.job is None else f"qa-job-{self.job.pk + 1}"
        self.job = get_exam_ai_job_model().objects.create(job_id=job_id, status="DONE", **kwargs)
        self.job.result = self.job._meta.get_field("result").related_model.objects.create(
            job=self.job, payload={
                "exam_id": self.exam.pk, "questions": [{"number": n} for n in (1, 2)],
                "question_image_keys": {str(n): f"{self.prefix}questions/{self.exam.pk}/q{n}.png" for n in (1, 2)},
                "explanations": [{"question_number": 1, "image_key": f"{self.prefix}explanations/{self.exam.pk}/one.png",
                                  "page_index": 4}],
            },
        )
        return {"ok": True, "job_id": self.job.job_id}

    def call(self, view=ExamSegmentationReviewView, data=None):
        factory = APIRequestFactory()
        req = factory.get("/") if data is None else factory.post("/", data, format="json")
        req.tenant = self.tenant
        force_authenticate(req, user=self.user)
        return view.as_view()(req, exam_id=self.exam.pk)

    def stage(self):
        version = command.review_source(**self.args)["version"]
        for _ in range(2):
            staged = command.review_source(**self.args, stage=version)
            self.assertEqual(staged["job"], "qa-job")
        self.dispatch.assert_called_once()
        self.assertEqual(command.review_source(**self.args, inspect_job="qa-job")["questions"], 2)
        return {"publish": "qa-job", "expected_questions": 2, "expected_explanations": 1}

    def test_retry_of_completed_job_is_idempotent_and_supersedes_old_results(self):
        params = self.stage()
        original = self.job
        version = original.payload["source_review_version"]
        retry = dict(stage=version, retry_job=original.job_id)
        call_command(command.Command(), "--tenant-id", str(self.tenant.pk), "--exam-id", str(self.exam.pk),
                     "--stage", version, "--retry-job", original.job_id, stdout=StringIO())
        replacement = self.job
        self.assertNotEqual(replacement.job_id, original.job_id)
        self.assertNotEqual(replacement.idempotency_key, original.idempotency_key)
        for request in (retry, {"stage": version}):
            self.assertEqual(command.review_source(**self.args, **request)["job"], replacement.job_id)
        self.assertEqual(self.dispatch.call_count, 2)
        for request in (params, {"inspect_job": original.job_id}):
            with self.assertRaises(CommandError):
                command.review_source(**self.args, **request)
        self.assertFalse(self.exam.question_proposals.exists())
        last = command.review_source(**self.args, stage=version, retry_job=replacement.job_id)["job"]
        with self.assertRaises(CommandError):
            command.review_source(**self.args, **retry)
        command.review_source(**self.args, **{**params, "publish": last})
        self.assertEqual(set(self.exam.question_proposals.values_list("source_job_id", flat=True)), {last})

    def test_retry_rejects_unscoped_running_and_changed_plans(self):
        self.stage()
        version = self.job.payload["source_review_version"]
        retry = dict(stage=version, retry_job=self.job.job_id)
        for request in ({"retry_job": self.job.job_id}, {**retry, "retry_job": "other-job"},
                        {**retry, "retry_job": ""}):
            with self.assertRaises(CommandError):
                command.review_source(**self.args, **request)
        self.job.status = "RUNNING"
        self.job.save()
        with self.assertRaises(CommandError):
            command.review_source(**self.args, **retry)
        self.job.status = "DONE"
        self.job.save()
        self.asset.file_key = self.prefix + "pdf-extract/new.pdf"
        self.asset.save()
        for plan in (version, command.review_source(**self.args)["version"]):
            with self.assertRaises(CommandError):
                command.review_source(**self.args, **{**retry, "stage": plan})
        self.dispatch.assert_called_once()

    def test_next_plan_keeps_automatic_exclusions_and_protects_manual_edits(self):
        params = self.stage()
        command.review_source(**self.args, **params)
        version = command.review_source(**self.args)["version"]
        staged = command.review_source(**self.args, stage=version)
        self.assertNotEqual(staged["job"], params["publish"])
        with self.assertRaises(CommandError):
            command.review_source(**self.args, **params)
        excluded = self.exam.question_proposals.get(number=2)
        self.assertFalse(excluded.included)
        self.assertTrue(excluded.region_meta["outside_sheet"])
        excluded.region_meta["manual_images"] = True
        excluded.save()
        for request in ({"stage": version, "retry_job": staged["job"]}, {**params, "publish": staged["job"]}):
            with self.assertRaises(CommandError):
                command.review_source(**self.args, **request)
        self.assertTrue(self.exam.question_proposals.filter(pk=excluded.pk).exists())
        self.assertEqual(self.dispatch.call_count, 2)

    def test_full_page_fallback_is_not_a_question_explanation(self):
        params = self.stage()
        result = self.job.result
        page = f"{self.prefix}explanation-sources/{self.exam.pk}/page-1.png"
        result.payload["explanations"] = [
            {"question_number": 1, "image_key": page, "source_render_mode": "source_page_preserved"},
            {"question_number": 2, "image_key": page},
        ]
        result.payload["source_issues"] = ["explanation_source_preserved_manual_review"]
        result.save()
        report = command.review_source(**self.args, inspect_job=self.job.job_id)
        self.assertEqual(report["explanations"], 0)
        self.assertEqual(report["full_page_explanations"], [1, 2])
        self.assertEqual(report["source_issues"], result.payload["source_issues"])
        self.assertEqual(report["warnings"], 2)
        for count in (0, 2):
            with self.assertRaisesMessage(CommandError, "full-page"):
                command.review_source(**self.args, **{**params, "expected_explanations": count})
        self.assertFalse(self.exam.question_proposals.exists())

    def test_failed_source_upload_or_missing_problem_can_be_retried_without_publishing(self):
        params = self.stage()
        result = self.job.result
        result.payload["source_issues"] = ["explanation_source_processing_failed"]
        result.save()
        report = command.review_source(**self.args, inspect_job=self.job.job_id)
        self.assertEqual(report["explanations"], 1)
        self.assertEqual(report["source_issues"], ["explanation_source_processing_failed"])
        with self.assertRaises(CommandError):
            command.review_source(**self.args, **params)
        result.payload["source_issues"] = []
        result.payload["question_image_keys"].pop("1")
        result.save()
        with self.assertRaisesMessage(CommandError, "Missing or invalid"):
            command.review_source(**self.args, **params)
        self.assertFalse(self.exam.question_proposals.exists())
        retry = command.review_source(**self.args, stage=report["version"], retry_job=report["job"])
        command.review_source(**self.args, **{**params, "publish": retry["job"]})
        self.assertEqual(self.exam.question_proposals.count(), 2)

    def test_review_does_not_renumber_grade_or_replace_confirmed_text(self):
        comment = QuestionExplanation.objects.create(question=self.row, text="Reviewed", source="source_file")
        params = self.stage()
        self.assertFalse(self.exam.question_proposals.exists())
        with self.assertRaises(CommandError):
            command.review_source(**self.args, **{**params, "expected_questions": 3})
        result = command.review_source(**self.args, **params)
        self.assertEqual(result["outside_sheet"], [2])
        self.assertEqual(command.review_source(**self.args, **params)["state"], "already_published")
        self.exam.refresh_from_db()
        self.assertEqual(self.exam.segmentation_status, "ready")
        state = self.call().data
        self.assertEqual(state["status"], "review_required")
        self.assertEqual(state["existing_question_numbers"], [1])
        self.assertEqual(state["items"][0]["explanation_page_index"], 4)
        images = self.call(QuestionImagesView).data
        self.assertFalse(images["can_add"])
        self.assertTrue(images["explanation_uses_problem_source"])
        self.assertEqual(images["items"][0]["explanation_page_index"], 4)
        items = [{k: r[k] for k in ("id", "number", "included", "image_version")} for r in state["items"]]
        self.assertEqual([p["included"] for p in items], [True, False])
        self.assertEqual(self.call(ExamSegmentationApproveView, {"items": items}).status_code, 400)
        body = {"items": items, "review_existing_images": True}
        items[1]["included"] = True
        self.assertEqual(self.call(ExamSegmentationApproveView, body).status_code, 400)
        items[1]["included"] = False
        response = self.call(ExamSegmentationApproveView, body)
        self.assertEqual(response.status_code, 200, response.data)
        self.row.refresh_from_db()
        comment.refresh_from_db()
        self.assertEqual(comment.text, "Reviewed")
        self.assertTrue(comment.image_key.endswith("one.png"))
        self.assertTrue(self.row.image_key.endswith("q1.png"))
        self.assertEqual(self.row.score, 6)
        self.assertEqual(self.row.question_kind, "choice")
        self.assertEqual(ExamQuestion.objects.filter(sheet=self.sheet).count(), 1)
        self.assertEqual(AnswerKey.objects.get(pk=self.key.pk).answers, {str(self.row.pk): "3"})
        self.assertEqual(self.call().data["status"], "ready")
        with self.assertRaises(CommandError):
            command.review_source(**self.args, **params)

    def test_stale_asset_and_manual_review_are_not_replaced(self):
        params = self.stage()
        self.asset.file_key = self.prefix + "pdf-extract/later.pdf"
        self.asset.save()
        with self.assertRaises(CommandError):
            command.review_source(**self.args, **params)
        ExamQuestionProposal.objects.create(exam=self.exam, number=1, position=1, engine="manual")
        with self.assertRaises(CommandError):
            command.review_source(**self.args)
        self.assertEqual(self.exam.question_proposals.count(), 1)

    def test_scoped_tenant_and_manual_protection(self):
        with self.assertRaises(CommandError):
            command.review_source(tenant_id=self.tenant.pk + 1, exam_id=self.exam.pk)
        old = self.asset.file_key
        self.asset.file_key = "tenants/99999/exams/pdf-extract/a.pdf"
        self.asset.save()
        with self.assertRaises(CommandError):
            command.review_source(**self.args)
        self.asset.file_key = old
        self.asset.save()
        self.row.image_key = self.prefix + "images/teacher.png"
        self.row.save()
        with self.assertRaises(CommandError):
            command.review_source(**self.args)

    def test_rejects_edit_after_preview(self):
        command.review_source(**self.args, **self.stage())
        items = self.call().data["items"]
        self.row.image_key = self.prefix + "images/new.png"
        self.row.save()
        result = self.call(ExamSegmentationApproveView, {"items": items, "review_existing_images": True})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(self.exam.question_proposals.count(), 2)

    def test_unapproved_empty_sheet_replaces_only_machine_proposals(self):
        self.row.delete()
        self.key.delete()
        self.exam.segmentation_status = "review_required"
        self.exam.save()
        ExamQuestionProposal.objects.create(exam=self.exam, position=1, number=9, engine="text", source_job_id="old")
        params = self.stage()
        self.assertEqual(self.exam.question_proposals.get().number, 9)
        command.review_source(**self.args, **params)
        state = self.call().data
        self.assertEqual(state["existing_question_numbers"], [])
        self.assertEqual([p["number"] for p in state["items"]], [1, 2])
        self.assertFalse(ExamQuestion.objects.filter(sheet=self.sheet).exists())
