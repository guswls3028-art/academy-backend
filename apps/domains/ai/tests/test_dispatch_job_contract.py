from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from apps.domains.ai.gateway import _publish_after_commit, dispatch_job
from apps.domains.ai.models import AIJobModel
from apps.shared.contracts.ai_job import AIJob


class DispatchJobContractTests(SimpleTestCase):
    @patch("apps.domains.ai.gateway._propagate_publish_failure")
    @patch("apps.domains.ai.gateway.ai_repo.job_save_failed")
    @patch("apps.domains.ai.gateway.publish_job", return_value=False)
    def test_publisher_false_marks_job_failed(
        self,
        _publish,
        save_failed,
        propagate_failure,
    ):
        job = AIJob.new(
            type="wrong_note_pdf_generation",
            payload={"wrong_note_pdf_job_id": 7},
            tenant_id="1",
            source_domain="results_wrong_note_pdf",
            source_id="7",
        )
        job_model = SimpleNamespace(job_id=job.id)

        _publish_after_commit(job, job_model)

        save_failed.assert_called_once_with(
            job_model,
            "SQS publisher rejected the job",
            "SQS publisher rejected the job",
        )
        propagate_failure.assert_called_once_with(
            job_model,
            "SQS publisher rejected the job",
        )

    def test_rejects_missing_tenant_id_before_job_creation(self):
        result = dispatch_job(
            job_type="excel_parsing",
            payload={"tenant_id": "1"},
            tenant_id=None,
            source_domain="students",
            source_id="1",
        )

        self.assertFalse(result["ok"])
        self.assertEqual(result["rejection_code"], "missing_tenant_id")
        self.assertIsNone(result["job_id"])

    def test_rejects_missing_source_domain_before_job_creation(self):
        result = dispatch_job(
            job_type="excel_parsing",
            payload={"tenant_id": "1"},
            tenant_id="1",
            source_domain=None,
            source_id="1",
        )

        self.assertFalse(result["ok"])
        self.assertEqual(result["rejection_code"], "missing_source_domain")

    def test_rejects_payload_tenant_mismatch_before_job_creation(self):
        result = dispatch_job(
            job_type="excel_parsing",
            payload={"tenant_id": "2"},
            tenant_id="1",
            source_domain="students",
            source_id="1",
        )

        self.assertFalse(result["ok"])
        self.assertEqual(result["rejection_code"], "tenant_mismatch")


@override_settings(R2_EXCEL_BUCKET="test-excel")
class EnrollmentExcelPublishFailureCleanupTests(TestCase):
    @patch("apps.infrastructure.storage.r2.delete_object_r2_excel")
    @patch("apps.domains.ai.gateway.publish_job", return_value=False)
    def test_real_publish_rejection_removes_exact_enrollment_excel_upload(
        self,
        _publish_job,
        delete_excel_object,
    ):
        file_key = "excel/17/0123456789abcdef0123456789abcdef.xlsx"

        with self.captureOnCommitCallbacks(execute=True):
            result = dispatch_job(
                job_type="excel_parsing",
                payload={
                    "file_key": file_key,
                    "bucket": "test-excel",
                    "tenant_id": 17,
                    "lecture_id": 23,
                    "student_match_mode": "existing_only",
                },
                tenant_id="17",
                source_domain="enrollment",
                source_id="23",
                tier="basic",
                idempotency_key=f"excel:{file_key}",
            )

        self.assertTrue(result["ok"])
        delete_excel_object.assert_called_once_with(key=file_key)
        job = AIJobModel.objects.get(job_id=result["job_id"])
        self.assertEqual(job.status, "FAILED")
        self.assertIsNotNone(job.completed_at)

    @patch("apps.infrastructure.storage.r2.delete_object_r2_excel")
    @patch("apps.domains.ai.gateway.publish_job", return_value=False)
    def test_student_roster_rejection_requires_its_exact_upload_identity(self, publish, delete):
        key = "excel/17/0123456789abcdef0123456789abcdef.xlsx"
        payload = {"tenant_id": 17, "file_key": key, "bucket": "test-excel", "password_mode": "random"}
        for reason, changes, owner in [
            ("no ownership", {}, None),
            ("another upload", {}, f"excel:{key[:-6]}1.xlsx"),
            ("wrong bucket", {"bucket": "test-other", "file_key": key.replace("0123", "0213")}, None),
            ("different tenant", {"file_key": key.replace("/17/", "/18/")}, None),
            ("not a student roster", {"lecture_id": 23, "file_key": key.replace("0123", "0312")}, None),
            ("student roster", {}, f"excel:{key}"),
        ]:
            with self.subTest(reason=reason):
                data = {**payload, **changes}
                if changes:
                    owner = f"excel:{data['file_key']}"
                with self.captureOnCommitCallbacks(execute=True):
                    result = dispatch_job(job_type="excel_parsing", payload=data, tenant_id="17",
                                          source_domain="students", source_id=None, tier="basic",
                                          idempotency_key=owner)
                self.assertTrue(result["ok"])
                self.assertTrue(AIJobModel.objects.filter(job_id=result["job_id"], status="FAILED",
                                                         completed_at__isnull=False).exists())
                if reason == "student roster":
                    delete.assert_called_once_with(key=key)
                else:
                    delete.assert_not_called()

    @patch("apps.domains.ai.gateway._propagate_publish_failure")
    @patch("apps.domains.ai.gateway._cleanup_publish_failure_artifact")
    @patch("apps.domains.ai.gateway.publish_job", side_effect=TimeoutError("late send timeout"))
    def test_late_send_failure_preserves_winning_claim_and_source(self, publish, cleanup, propagate):
        from django.utils import timezone

        for status in ("RUNNING", "DONE", "FAILED", "CANCELLED"):
            with self.subTest(status=status):
                delivery = AIJob.new(type="ocr", tenant_id="17", payload={"tenant_id": "17"})
                job = AIJobModel.objects.create(job_id=delivery.id, tenant_id="17", job_type="ocr", status="PENDING")
                claimed = timezone.now() if status == "RUNNING" else None
                AIJobModel.objects.filter(pk=job.pk).update(status=status, locked_at=claimed)
                _publish_after_commit(delivery, job)
                job.refresh_from_db()
                self.assertEqual((job.status, job.locked_at), (status, claimed))
        with patch("apps.domains.ai.gateway.ai_repo.job_save_failed", side_effect=RuntimeError("no DB")):
            _publish_after_commit(delivery, job)
        cleanup.assert_not_called()
        propagate.assert_not_called()

    @patch("apps.infrastructure.storage.r2.delete_object_r2_excel")
    @patch("apps.domains.ai.gateway.ai_repo.job_save_failed")
    @patch("apps.domains.ai.gateway.publish_job", return_value=False)
    def test_publish_rejection_does_not_delete_unowned_excel_keys(
        self,
        _publish_job,
        _job_save_failed,
        delete_excel_object,
    ):
        cases = [
            ("students", "excel/17/0123456789abcdef0123456789abcdef.xlsx"),
            ("enrollment", "excel/18/0123456789abcdef0123456789abcdef.xlsx"),
            ("enrollment", "excel/17/not-a-generated-upload.xlsx"),
        ]

        for source_domain, file_key in cases:
            job = AIJob.new(
                type="excel_parsing",
                payload={
                    "file_key": file_key,
                    "bucket": "test-excel",
                    "tenant_id": 17,
                },
                tenant_id="17",
                source_domain=source_domain,
                source_id="23",
            )
            with self.subTest(source_domain=source_domain, file_key=file_key):
                _publish_after_commit(job, SimpleNamespace(job_id=job.id))

        delete_excel_object.assert_not_called()
