from __future__ import annotations

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from PIL import Image
from rest_framework.test import APIRequestFactory, force_authenticate

from academy.adapters.db.django import repositories_ai as ai_repo
from apps.core.models import Tenant, TenantMembership
from apps.domains.tools.problem_solver.views import (
    TeacherProblemExplanationJobCreateView,
    TeacherProblemExplanationJobStatusView,
)
from apps.shared.contracts.ai_job import AIJob


def _valid_png() -> bytes:
    output = BytesIO()
    Image.new("RGB", (640, 480), "white").save(output, format="PNG")
    return output.getvalue()


class TeacherProblemExplanationViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.tenant = Tenant.objects.create(
            name="Solver Academy",
            code="solver_academy",
            is_active=True,
        )
        self.user = get_user_model().objects.create_user(
            username="solver_teacher",
            password="test1234",
            tenant=self.tenant,
            is_staff=True,
        )
        TenantMembership.ensure_active(
            tenant=self.tenant,
            user=self.user,
            role="teacher",
        )
        self.factory = APIRequestFactory()

    def _authenticate(self, request, *, user=None, tenant=None):
        request.tenant = tenant or self.tenant
        force_authenticate(request, user=user or self.user)
        return request

    @patch(
        "apps.domains.tools.problem_solver.views.dispatch_tools_ai_job",
        return_value={"ok": True, "job_id": "solver-job-1"},
    )
    @patch("apps.domains.tools.problem_solver.views.upload_fileobj_to_r2_storage")
    def test_create_dispatches_teacher_owned_job_without_exposing_storage_key(
        self,
        upload_file,
        dispatch_job,
    ):
        request = self.factory.post(
            "/api/v1/tools/problem-solver/jobs/",
            {
                "image": SimpleUploadedFile(
                    "problem.png",
                    _valid_png(),
                    content_type="image/png",
                ),
                "subject": "수학",
                "privacy_confirmed": "true",
            },
            format="multipart",
        )

        response = TeacherProblemExplanationJobCreateView.as_view()(
            self._authenticate(request)
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data, {"job_id": "solver-job-1", "status": "PENDING"})
        self.assertEqual(response["Cache-Control"], "no-store")
        uploaded_key = upload_file.call_args.kwargs["key"]
        self.assertTrue(
            uploaded_key.startswith(
                f"tenants/{self.tenant.id}/tools/problem-solver/tmp/"
            )
        )
        dispatched = dispatch_job.call_args.kwargs
        self.assertEqual(dispatched["job_type"], "teacher_problem_explanation")
        self.assertEqual(dispatched["tenant_id"], str(self.tenant.id))
        self.assertEqual(dispatched["payload"]["request_user_id"], str(self.user.id))
        self.assertEqual(dispatched["payload"]["source_image_key"], uploaded_key)
        self.assertNotIn("source_image_key", response.data)

    @patch("apps.domains.tools.problem_solver.views.upload_fileobj_to_r2_storage")
    def test_create_requires_privacy_confirmation_before_upload(self, upload_file):
        request = self.factory.post(
            "/api/v1/tools/problem-solver/jobs/",
            {
                "image": SimpleUploadedFile(
                    "problem.png",
                    _valid_png(),
                    content_type="image/png",
                ),
            },
            format="multipart",
        )

        response = TeacherProblemExplanationJobCreateView.as_view()(
            self._authenticate(request)
        )

        self.assertEqual(response.status_code, 400)
        upload_file.assert_not_called()

    def test_create_rejects_student_membership(self):
        student = get_user_model().objects.create_user(
            username="solver_student",
            password="test1234",
            tenant=self.tenant,
        )
        TenantMembership.ensure_active(
            tenant=self.tenant,
            user=student,
            role="student",
        )
        request = self.factory.post(
            "/api/v1/tools/problem-solver/jobs/",
            {
                "image": SimpleUploadedFile(
                    "problem.png",
                    _valid_png(),
                    content_type="image/png",
                ),
                "privacy_confirmed": "true",
            },
            format="multipart",
        )

        response = TeacherProblemExplanationJobCreateView.as_view()(
            self._authenticate(request, user=student)
        )

        self.assertEqual(response.status_code, 403)

    def test_status_is_scoped_to_requesting_teacher_and_whitelists_result(self):
        job = SimpleNamespace(
            job_id="solver-done-job",
            job_type="teacher_problem_explanation",
            status="DONE",
            tenant_id=str(self.tenant.id),
            payload={
                "tenant_id": str(self.tenant.id),
                "request_user_id": str(self.user.id),
                "source_image_key": "must-not-leak",
            },
            error_message="older attempt metadata must not hide a stored success",
            last_error="older attempt metadata",
        )
        stored_result = {
            "answer": "3",
            "explanation": "양변을 정리하면 3입니다.",
            "answer_check": "대입하면 등식이 성립합니다.",
            "confidence": "high",
            "subject": "수학",
            "provider_debug": "must-not-leak",
        }

        request = self.factory.get(
            "/api/v1/tools/problem-solver/jobs/solver-done-job/"
        )
        with (
            patch(
                "apps.domains.tools.problem_solver.views.ai_repo.get_job_model_for_status",
                return_value=job,
            ),
            patch(
                "apps.domains.tools.problem_solver.views.ai_repo."
                "DjangoAIJobRepository.get_result_payload_for_job",
                return_value=stored_result,
            ),
        ):
            response = TeacherProblemExplanationJobStatusView.as_view()(
                self._authenticate(request),
                job_id=job.job_id,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["result"]["review_status"], "teacher_review_required")
        self.assertNotIn("provider_debug", response.data["result"])
        self.assertNotIn("source_image_key", str(response.data))

        other_teacher = get_user_model().objects.create_user(
            username="other_solver_teacher",
            password="test1234",
            tenant=self.tenant,
            is_staff=True,
        )
        TenantMembership.ensure_active(
            tenant=self.tenant,
            user=other_teacher,
            role="teacher",
        )
        other_request = self.factory.get(
            "/api/v1/tools/problem-solver/jobs/solver-done-job/"
        )
        with patch(
            "apps.domains.tools.problem_solver.views.ai_repo.get_job_model_for_status",
            return_value=job,
        ):
            other_response = TeacherProblemExplanationJobStatusView.as_view()(
                self._authenticate(other_request, user=other_teacher),
                job_id=job.job_id,
            )
        self.assertEqual(other_response.status_code, 404)

    def test_persisted_done_failure_is_visible_without_changing_shared_state(self):
        for field in ("error_message", "last_error"):
            with self.subTest(field=field):
                job = ai_repo.job_create(
                    job_id=f"solver-done-failure-{field}", job_type="teacher_problem_explanation",
                    status="DONE", tier="basic", tenant_id=str(self.tenant.id),
                    source_domain="tools_problem_solver",
                    payload={"tenant_id": str(self.tenant.id), "request_user_id": str(self.user.id)},
                    **{field: "synthetic provider secret response must not escape"},
                )
                for _ in range(2):
                    request = self.factory.get(f"/api/v1/tools/problem-solver/jobs/{job.job_id}/")
                    response = TeacherProblemExplanationJobStatusView.as_view()(
                        self._authenticate(request), job_id=job.job_id,
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.data["status"], "FAILED")
                    self.assertIsNone(response.data["result"])
                    self.assertIn("다시 시도", response.data["error"])
                    self.assertNotIn("synthetic", str(response.data))
                    self.assertEqual(response["Cache-Control"], "no-store")
                job.refresh_from_db()
                self.assertEqual(job.status, "DONE")
                other_tenant = Tenant.objects.create(name="Other", code=f"other-{field}", is_active=True)
                other_user = get_user_model().objects.create_user(
                    username=f"other-{field}", password="test1234", tenant=other_tenant, is_staff=True,
                )
                TenantMembership.ensure_active(tenant=other_tenant, user=other_user, role="teacher")
                request = self.factory.get(f"/api/v1/tools/problem-solver/jobs/{job.job_id}/")
                denied = TeacherProblemExplanationJobStatusView.as_view()(
                    self._authenticate(request, user=other_user, tenant=other_tenant), job_id=job.job_id,
                )
                self.assertEqual(denied.status_code, 404)
                self.assertNotIn("synthetic", str(denied.data))

    def test_terminal_result_requires_usable_text_and_grounded_confidence(self):
        job = ai_repo.job_create(
            job_id="solver-quality", job_type="teacher_problem_explanation",
            status="DONE", tier="basic", tenant_id=str(self.tenant.id),
            source_domain="tools_problem_solver",
            payload={"tenant_id": str(self.tenant.id), "request_user_id": str(self.user.id)},
        )
        valid = {"answer": "0", "explanation": "x를 정리하면 0이다.", "confidence": "high"}
        for stored, confidence in (
            ({}, None), ({"answer": "0"}, None), ({**valid, "answer": "  "}, None),
            ({**valid, "explanation": {"debug": "internal"}}, None),
            (valid, "low"),
            ({**valid, "answer": "검수 필요", "answer_check": "조건 누락"}, "low"),
            ({**valid, "answer_check": "0을 대입해 양변이 같다."}, "high"),
        ):
            with self.subTest(stored=stored), patch(
                "apps.domains.tools.problem_solver.views.ai_repo."
                "DjangoAIJobRepository.get_result_payload_for_job", return_value=stored,
            ):
                request = self.factory.get(f"/api/v1/tools/problem-solver/jobs/{job.job_id}/")
                response = TeacherProblemExplanationJobStatusView.as_view()(
                    self._authenticate(request), job_id=job.job_id,
                )
                self.assertEqual(response.data["status"], "DONE" if confidence else "FAILED")
                if confidence:
                    self.assertEqual(response.data["result"]["confidence"], confidence)
                    self.assertEqual(response.data["result"]["answer"], stored["answer"])
                else:
                    self.assertIsNone(response.data["result"])
                    self.assertNotIn("internal", str(response.data))

    def test_failed_status_does_not_expose_provider_error(self):
        job = SimpleNamespace(
            job_id="solver-failed-job",
            job_type="teacher_problem_explanation",
            status="FAILED",
            tenant_id=str(self.tenant.id),
            payload={
                "tenant_id": str(self.tenant.id),
                "request_user_id": str(self.user.id),
            },
            error_message="provider secret response",
            last_error="internal model trace",
        )
        request = self.factory.get(
            "/api/v1/tools/problem-solver/jobs/solver-failed-job/"
        )

        with patch(
            "apps.domains.tools.problem_solver.views.ai_repo.get_job_model_for_status",
            return_value=job,
        ):
            response = TeacherProblemExplanationJobStatusView.as_view()(
                self._authenticate(request),
                job_id=job.job_id,
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("다시 시도", response.data["error"])
        self.assertNotIn("provider", str(response.data))
        self.assertNotIn("trace", str(response.data))


class TeacherProblemExplanationWorkerTests(SimpleTestCase):
    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_publish_failure_cleanup_deletes_only_owned_temp_key(self, delete_source):
        from apps.domains.ai.gateway import _cleanup_publish_failure_artifact

        job = AIJob.new(
            type="teacher_problem_explanation",
            tenant_id="7",
            source_domain="tools_problem_solver",
            payload={
                "tenant_id": "7",
                "source_image_key": (
                    "tenants/7/tools/problem-solver/tmp/test/problem.png"
                ),
            },
        )

        _cleanup_publish_failure_artifact(job)

        delete_source.assert_called_once_with(
            key="tenants/7/tools/problem-solver/tmp/test/problem.png"
        )

    @patch(
        "academy.application.use_cases.ai.pipelines.teacher_problem_explanation.delete_object_r2_storage"
    )
    @patch(
        "academy.application.use_cases.ai.pipelines.teacher_problem_explanation.cleanup_tmp_for_path"
    )
    @patch(
        "academy.application.use_cases.ai.pipelines.teacher_problem_explanation.generate_transcribed_explanations",
        return_value=[{
            "answer": "②",
            "explanation": "조건을 순서대로 적용하면 ②입니다.",
            "answer_check": "조건을 모두 만족합니다.",
            "confidence": "high",
        }],
    )
    @patch(
        "academy.application.use_cases.ai.pipelines.teacher_problem_explanation.transcribe_problem_image",
        return_value="다음 중 옳은 것은?",
    )
    @patch(
        "academy.application.use_cases.ai.pipelines.teacher_problem_explanation.consume_ai_quota"
    )
    def test_worker_returns_review_draft_and_deletes_source(
        self,
        consume_quota,
        transcribe,
        generate,
        cleanup_tmp,
        delete_source,
    ):
        from academy.application.use_cases.ai.pipelines.teacher_problem_explanation import (
            handle_teacher_problem_explanation_job,
        )

        with TemporaryDirectory() as temp_dir:
            image_path = Path(temp_dir) / "problem.png"
            image_path.write_bytes(_valid_png())
            with patch(
                "academy.application.use_cases.ai.pipelines.teacher_problem_explanation.download_r2_key_to_tmp",
                return_value=str(image_path),
            ):
                job = AIJob.new(
                    type="teacher_problem_explanation",
                    tenant_id="7",
                    source_domain="tools_problem_solver",
                    payload={
                        "tenant_id": "7",
                        "request_user_id": "11",
                        "source_image_key": (
                            "tenants/7/tools/problem-solver/tmp/test/problem.png"
                        ),
                        "content_type": "image/png",
                        "subject": "과학",
                    },
                )
                result = handle_teacher_problem_explanation_job(job)

        self.assertEqual(result.status, "DONE", result.error)
        self.assertEqual(result.result["review_status"], "teacher_review_required")
        self.assertNotIn("transcription", result.result)
        consume_quota.assert_called_once_with(kind="problem_studio_transcription")
        transcribe.assert_called_once()
        generate.assert_called_once()
        cleanup_tmp.assert_called_once_with(str(image_path))
        delete_source.assert_called_once_with(
            key="tenants/7/tools/problem-solver/tmp/test/problem.png"
        )

    @patch(
        "academy.application.use_cases.ai.pipelines.teacher_problem_explanation.delete_object_r2_storage"
    )
    def test_worker_rejects_cross_tenant_source_without_deleting_it(self, delete_source):
        from academy.application.use_cases.ai.pipelines.teacher_problem_explanation import (
            handle_teacher_problem_explanation_job,
        )

        job = AIJob.new(
            type="teacher_problem_explanation",
            tenant_id="7",
            source_domain="tools_problem_solver",
            payload={
                "tenant_id": "8",
                "request_user_id": "11",
                "source_image_key": (
                    "tenants/8/tools/problem-solver/tmp/test/problem.png"
                ),
                "content_type": "image/png",
            },
        )

        result = handle_teacher_problem_explanation_job(job)

        self.assertEqual(result.status, "FAILED")
        self.assertEqual(result.error, "tenant_id mismatch")
        delete_source.assert_not_called()

    @patch(
        "academy.application.use_cases.ai.pipelines.teacher_problem_explanation.delete_object_r2_storage"
    )
    def test_worker_deletes_owned_source_when_payload_is_invalid(self, delete_source):
        from academy.application.use_cases.ai.pipelines.teacher_problem_explanation import (
            handle_teacher_problem_explanation_job,
        )

        source_key = "tenants/7/tools/problem-solver/tmp/test/problem.png"
        job = AIJob.new(
            type="teacher_problem_explanation",
            tenant_id="7",
            source_domain="tools_problem_solver",
            payload={
                "tenant_id": "7",
                "request_user_id": "11",
                "source_image_key": source_key,
                "content_type": "image/gif",
            },
        )

        result = handle_teacher_problem_explanation_job(job)

        self.assertEqual(result.status, "FAILED")
        self.assertEqual(result.error, "invalid content type")
        delete_source.assert_called_once_with(key=source_key)
