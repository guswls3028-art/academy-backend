from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from PIL import Image
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.exams.models import AnswerKey, Exam, ExamAsset, ExamQuestion, ExamQuestionProposal
from apps.domains.exams.views.question_images import QuestionImagesView
from apps.domains.exams.views.segmentation_review_view import ExamSegmentationApproveView
from apps.support.exams.view_dependencies import pdf_extract_exam_validation_error


class QuestionImageTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(code="img", name="Synthetic", is_active=True)
        self.user = get_user_model().objects.create_user(username="qa-staff", tenant=self.tenant, is_staff=True)
        TenantMembership.ensure_active(tenant=self.tenant, user=self.user, role="admin")
        self.exam = Exam.objects.create(tenant=self.tenant, title="Workbook", is_active=False,
                                        exam_type="regular", grading_mode="written", max_score=100)
        self.files = {}
        for name, effect in [
            ("upload_fileobj_to_r2_storage", lambda *, key, fileobj, **kw: self.files.update({key: fileobj.read()})),
            ("delete_object_r2_storage", lambda *, key: self.files.pop(key, None)),
            ("generate_presigned_get_url_storage", lambda *, key, **kw: key),
            ("copy_storage_object_to_file", lambda *, key, destination, **kw: destination.write(self.files[key])),
        ]:
            self.enterContext(patch("apps.domains.exams.views.question_images." + name, side_effect=effect))

    def request(self, data=None, *, params=None, approve=False):
        factory = APIRequestFactory()
        if data is None:
            request = factory.get("/", params or {})
        else:
            request = factory.post("/", data, format="json" if approve else "multipart")
        request.tenant = self.tenant
        force_authenticate(request, user=self.user)
        view = ExamSegmentationApproveView if approve else QuestionImagesView
        return view.as_view()(request, exam_id=self.exam.id)

    def save_image(self, kind="problem", **kwargs):
        stream = BytesIO()
        Image.new("RGB", (50, 60), "white").save(stream, format="PNG")
        file = SimpleUploadedFile("capture.png", stream.getvalue(), "image/png")
        return self.request({"file": file, "kind": kind, **kwargs})

    def target(self, index=0):
        item = self.request().data["items"][index]
        return {"id": item["id"], "image_version": item["image_version"]}

    @patch("apps.domains.ai.contracts.dispatch_job")
    def test_proposals_review_then_single_replacements_preserve_others_and_answers(self, dispatch):
        self.assertEqual(self.save_image(number=5).data["status"], "review_required")
        self.assertEqual(self.save_image(number=6).status_code, 200)
        self.assertEqual(self.save_image(number=6).status_code, 409)
        self.assertEqual(len(self.files), 2)
        self.assertEqual(pdf_extract_exam_validation_error(tenant=self.tenant, exam_id=self.exam.id), "regular_locked")
        old = self.target()
        self.assertEqual(self.save_image("explanation", **old).status_code, 200)
        self.assertEqual(self.save_image(**old).status_code, 409)
        self.assertEqual(len(self.files), 3)
        items = [{"number": 5, "answer": "yes", **old}, {"number": 6, **self.target(1)}]
        self.assertEqual(self.request({"items": items}, approve=True).status_code, 400)
        items[0].update(self.target())
        self.assertEqual(self.request({"items": items}, approve=True).data["status"], "ready")
        first, second = ExamQuestion.objects.filter(sheet__exam=self.exam)
        self.assertEqual(first.explanation.source, "manual")
        first.explanation.text = "Keep this text"
        first.explanation.save()
        saved = self.target()
        self.assertEqual(self.save_image(**old).status_code, 409)
        self.assertEqual(self.save_image(**saved).status_code, 200)
        self.assertEqual(self.save_image("explanation", **self.target()).status_code, 200)
        self.assertEqual(self.save_image(number=7).status_code, 409)
        rows = self.request().data["items"]
        self.assertNotEqual(rows[0]["problem_image_url"], first.image_key)
        self.assertNotEqual(rows[0]["explanation_image_url"], first.explanation.image_key)
        self.assertEqual(rows[1]["problem_image_url"], second.image_key)
        first.refresh_from_db()
        self.assertEqual(first.explanation.text, "Keep this text")
        self.assertEqual(first.score, 50)
        self.assertEqual(AnswerKey.objects.get(exam=self.exam).answers, {str(first.id): "yes"})
        response = self.request(params={"kind": "problem", **self.target()})
        self.assertEqual(b"".join(response.streaming_content), self.files[first.image_key])

    def test_editing_auto_proposal_drops_only_stale_passage(self):
        self.exam.segmentation_status = "review_required"
        self.exam.save()
        proposal = ExamQuestionProposal.objects.create(exam=self.exam, number=2, position=1,
            region_meta={"shared_passage_v1": {"group": "a"}, "answer_candidate": "B"})
        self.assertEqual(self.save_image("explanation", **self.target()).status_code, 200)
        proposal.refresh_from_db()
        self.assertIn("shared_passage_v1", proposal.region_meta)
        self.assertEqual(self.save_image(**self.target()).status_code, 200)
        proposal.refresh_from_db()
        self.assertNotIn("shared_passage_v1", proposal.region_meta)
        self.assertEqual(proposal.region_meta["answer_candidate"], "B")

    def test_foreign_invalid_processing_and_failed_recovery(self):
        self.assertEqual(self.save_image(number=1000).status_code, 400)
        self.assertEqual(self.request({"kind": "problem", "number": 3,
            "file": SimpleUploadedFile("x.png", b"bad", "image/png")}).status_code, 400)
        self.assertFalse(self.files)
        self.exam.segmentation_status = "processing"
        self.exam.save()
        self.assertEqual(self.save_image(number=1).status_code, 409)
        self.exam.segmentation_status = "failed"
        self.exam.save()
        self.assertEqual(self.save_image(number=1).status_code, 200)
        key = f"tenants/{self.tenant.id}/exams/pdf-extract/source.pdf"
        self.files[key] = b"%PDF-original"
        asset = ExamAsset.objects.create(exam=self.exam, asset_type="problem_source", file_key=key)
        params = {"kind": "explanation", "source": "original"}
        self.assertEqual(b"".join(self.request(params=params).streaming_content), self.files[key])
        asset.file_key = "tenants/99999/exams/pdf-extract/foreign.pdf"
        asset.save()
        self.assertEqual(self.request(params=params).status_code, 400)
        self.tenant = Tenant.objects.create(code="other", name="Other", is_active=True)
        TenantMembership.ensure_active(tenant=self.tenant, user=self.user, role="admin")
        self.assertIn(self.save_image(number=2).status_code, (403, 404))

    @patch("apps.domains.ai.contracts.dispatch_job")
    def test_manual_image_never_confirms_unreviewed_text(self, _dispatch):
        self.exam.segmentation_status = "review_required"
        self.exam.save()
        p = ExamQuestionProposal.objects.create(exam=self.exam, number=1, position=1, engine="text",
                                               explanation_text="Unverified automatic explanation")
        self.assertEqual(self.save_image("explanation", **self.target()).status_code, 200)
        p.refresh_from_db()
        self.assertFalse(p.explanation_text)
        approved = self.request({"items": [{"number": 1, **self.target()}]}, approve=True)
        self.assertEqual(approved.status_code, 200, approved.data)
        solution = ExamQuestion.objects.get(sheet__exam=self.exam).explanation
        self.assertEqual(solution.text, "")
        self.assertEqual(solution.source, "manual")
        self.assertTrue(solution.image_key)
