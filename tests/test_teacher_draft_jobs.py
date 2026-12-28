from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from PIL import Image
from rest_framework.test import APIRequestFactory, force_authenticate

from academy.adapters.db.django.repositories_ai import _scrub_terminal_job_payload
from apps.core.models import Program, Tenant, TenantMembership
from apps.domains.ai.gateway import _cleanup_publish_failure_artifact
from apps.domains.ai.services.job_access import user_can_read_job
from apps.domains.tools import teacher_draft as tool
from apps.shared.contracts.ai_job import AIJob
from apps.shared.contracts.teacher_draft import owned_input


class TeacherDraftJobs(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = APIRequestFactory()
        self.tenant = Tenant.objects.create(code="teacher-proposal", name="Synthetic", is_active=True)
        self.owner = self.member("owner")
        self.question = {"task": "reply", "question": "Why is this past tense?", "privacy_confirmed": "true"}

    def member(self, role):
        user = get_user_model().objects.create_user(username="test_" + role, tenant=self.tenant, password="test1234")
        TenantMembership.ensure_active(tenant=self.tenant, user=user, role=role)
        return user

    def call(self, data=None, *, user=None):
        view = tool.TeacherDraftCreate if data is not None else tool.TeacherDraftStatus
        request = self.factory.post("/", data, format="multipart") if data is not None else self.factory.get("/")
        request.tenant = self.tenant
        force_authenticate(request, user=user or self.owner)
        return view.as_view()(request, **({} if data is not None else {"job_id": "synthetic"}))

    def test_operator_receives_distinct_failures_without_private_content(self):
        from apps.core.management.commands.check_dev_alerts import rule_teacher_draft_failures
        from apps.domains.ai.models import AIJobModel

        for index, state in enumerate(("FAILED", "DONE", "FAILED", "FAILED")):
            self.assertIsNone(rule_teacher_draft_failures())
            AIJobModel.objects.create(
                tenant_id=str(self.tenant.pk), job_type="teacher_draft", job_id=f"draft-{index}",
                status=state, payload={"private": "answer"}, error_message="internal",
            )
        signal = rule_teacher_draft_failures()
        self.assertEqual(signal["total"], 3)
        self.assertEqual({r["job_id"] for r in signal["rows"]}, {"draft-0", "draft-2", "draft-3"})
        self.assertTrue(all(set(row) == {"job_id", "tenant_id"} for row in signal["rows"]))

    def test_inactive_program_or_student_or_missing_consent_or_contacts(self):
        with patch.object(tool, "upload_fileobj_to_r2_storage") as put:
            Program.objects.filter(tenant=self.tenant).update(is_active=False)
            self.assertEqual(self.call(self.question).status_code, 404)
            Program.objects.filter(tenant=self.tenant).update(is_active=True)
            self.assertEqual(self.call(self.question, user=self.member("student")).status_code, 403)
            for bad in [{"privacy_confirmed": "false"}, {"question": "010-1234-5678"},
                        {"question": " "}, {"task": "grading", "max_score": "9", "rubric": "test"}]:
                self.assertEqual(self.call({**self.question, **bad}).status_code, 400)
            put.assert_not_called()

    def test_teacher_reference_is_optional_confirmed_and_scoped_to_feedback_or_reply(self):
        for task, field in [("feedback", "assessment"), ("reply", "question")]:
            source = {field: "2번 시제", "reference": "2번은 yesterday가 단서", "student_name": "제외"}
            with self.assertRaises(tool.ValidationError):
                tool.context_for(task, source)
            source["reference_confirmed"] = "true"
            self.assertEqual(tool.context_for(task, source), {
                field: "2번 시제", "reviewed_explanation": source["reference"], "note": "",
            })
            with self.assertRaises(tool.ValidationError):
                tool.context_for(task, {**source, "reference": "010-0000-0000"})

    def test_invalid_or_sensitive_criteria_and_pooled_photos_are_rejected_before_upload(self):
        values = {"task": "grading", "privacy_confirmed": "true", "rubric": "과거형", "max_score": "2"}
        row = {"criterion": "의미", "maximum": 1}
        other = {"criterion": "시제", "maximum": 1}
        for rows in ([], [row, row], [row, {**other, "maximum": 1.5}],
                     [row, {**other, "criterion": "010-0000-0000"}], [row, {**other, "maximum": True}]):
            with self.subTest(rows=rows), self.assertRaises(tool.ValidationError):
                tool.context_for("grading", {**values, "criteria": json.dumps(rows)})
        data = {**values, "criteria": json.dumps([row, other])}
        self.assertEqual(tool.context_for("grading", data)["criteria"], [row, other])
        with patch.object(tool, "upload_fileobj_to_r2_storage") as upload:
            self.assertEqual(self.call({**data, "image": [
                SimpleUploadedFile("first.png", b"first"), SimpleUploadedFile("second.png", b"second"),
            ]}).status_code, 400)
        upload.assert_not_called()

    def test_optional_problem_requires_deliberate_confirmation_and_only_one_photo(self):
        photo = BytesIO()
        Image.new("RGB", (500, 200), "white").save(photo, "PNG")

        def image():
            return SimpleUploadedFile("name.png", photo.getvalue())

        confirmed = {**self.question, "problem_photo_confirmed": "true"}
        feedback = {**confirmed, "task": "feedback", "assessment": "1번 오답"}
        with patch.object(tool, "upload_fileobj_to_r2_storage") as put, \
             patch.object(tool, "dispatch_tools_ai_job", return_value={"ok": True, "job_id": "synthetic"}) as send:
            for data in (self.question, feedback, {**confirmed, "task": "clinic", "instruction": "내일 10시"}):
                self.assertEqual(self.call({**data, "image": image()}).status_code, 400)
            self.assertEqual(self.call({**confirmed, "image": [image(), image()]}).status_code, 400)
            self.assertEqual(self.call({**feedback, "problem_number": "2", "image": image()}).status_code, 400)
            put.assert_not_called()
            for data in (confirmed, {**feedback, "problem_number": "1"}):
                self.assertEqual(self.call({**data, "image": image()}).status_code, 202)
                body = json.loads(put.call_args.kwargs["fileobj"].getvalue())
                self.assertTrue(body["context"]["problem_photo_confirmed"])
                self.assertTrue(body["photo"].startswith("/9j/"))
                self.assertEqual(set(send.call_args.kwargs["payload"]),
                                 {"request_user_id", "tenant_id", "draft_input_key", "task"})

    def test_photo_and_context_do_not_enter_queue(self):
        photo = BytesIO()
        Image.new("RGB", (500, 200), "white").save(photo, "PNG")
        captured = {}
        with patch.object(tool, "upload_fileobj_to_r2_storage", side_effect=lambda **kw: captured.update(kw)), \
             patch.object(tool, "dispatch_tools_ai_job", return_value={"ok": True, "job_id": "synthetic"}) as send:
            res = self.call({"task": "grading", "privacy_confirmed": "true", "rubric": "past tense",
                             "image": SimpleUploadedFile("name.png", photo.getvalue()), "max_score": "2.5"})
            self.assertEqual(res.status_code, 202)
            self.assertEqual(res["Cache-Control"], "no-store")
            body = json.loads(captured["fileobj"].getvalue())
            self.assertTrue(body["photo"].startswith("/9j/"))
            self.assertEqual(body["context"]["max_score"], 2.5)
            payload = send.call_args.kwargs["payload"]
            self.assertEqual(set(payload), {"request_user_id", "tenant_id", "draft_input_key", "task"})
            self.assertEqual(owned_input(payload, self.tenant.pk), captured["key"])
            self.assertFalse(owned_input(payload, self.tenant.pk + 1))
            job = SimpleNamespace(job_type="teacher_draft", payload=payload)
            self.assertTrue(_scrub_terminal_job_payload(job))
            self.assertNotIn("draft_input_key", job.payload)

    def test_another_teacher_cannot_read_and_provider_errors_stay_private(self):
        job = SimpleNamespace(job_id="synthetic", status="DONE", payload={"request_user_id": str(self.owner.pk), "task": "reply"})
        stored = {"task": "reply", "review_status": "teacher_review_required", "text": "A proposal", "debug": "private"}
        with patch.object(tool.repositories_ai, "get_job_model_for_status", return_value=job) as read, \
             patch.object(tool.repositories_ai.DjangoAIJobRepository, "get_result_payload_for_job", return_value=stored):
            self.assertEqual(self.call(user=self.member("teacher")).status_code, 404)
            result = self.call().data["result"]
            read.assert_called_with("synthetic", str(self.tenant.pk), job_type="teacher_draft")
            self.assertEqual(result["text"], "A proposal")
            self.assertNotIn("debug", result)
            self.assertFalse(user_can_read_job(user=self.owner, tenant=self.tenant, job_type="teacher_draft"))
            job.status = "FAILED"
            self.assertIsNone(self.call().data["result"])

    def test_retry_and_exact_owned_cleanup(self):
        with patch.object(tool, "upload_fileobj_to_r2_storage"), patch.object(tool, "delete_object_r2_storage") as remove, \
             patch.object(tool, "dispatch_tools_ai_job", side_effect=[{"ok": False}, {"ok": True, "job_id": "2"}]) as send:
            self.assertEqual(self.call(self.question).status_code, 503)
            remove.assert_called_once_with(key=send.call_args.kwargs["payload"]["draft_input_key"])
            self.assertEqual(self.call(self.question).status_code, 202)
            self.assertEqual(self.call(self.question).status_code, 429)
            payload = send.call_args.kwargs["payload"]
        with patch("apps.infrastructure.storage.r2.delete_object_r2_storage") as delete:
            for tenant in (self.tenant.pk + 1, self.tenant.pk):
                _cleanup_publish_failure_artifact(AIJob.new(type="teacher_draft", payload=payload, tenant_id=str(tenant)))
            delete.assert_called_once_with(key=payload["draft_input_key"])
