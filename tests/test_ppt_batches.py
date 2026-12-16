"""Owner isolation and DB -> Tools -> completion -> download without browser polling."""
import io
import tempfile
import uuid
import zipfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import fitz
import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import resolve
from django.utils import timezone
from pptx import Presentation
from rest_framework.test import APIRequestFactory, force_authenticate

from academy.application.use_cases.tools.worker_dispatcher import handle_tools_job
from apps.core.models import Tenant, TenantMembership
from apps.domains.ai.callbacks import dispatch_ai_result_to_domain
from apps.domains.ai.models import AIJobModel, AIResultModel
from apps.domains.tools.ppt.batches import maintain_batches
from apps.domains.tools.ppt.models import PptBatch, PptBatchItem


class TestPptBatches(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.tenant = Tenant.objects.create(code="batchtest", name="Batch", is_active=True)
        self.owner = self.staff("owner")
        self.objects = {}
        self.published = []
        self.mock("apps.domains.ai.gateway.publish_job", side_effect=self.publish)
        self.mock("academy.application.use_cases.ai.pipelines.ppt_handler._record_progress")
        self.mock("academy.adapters.ai.storage.downloader.download_r2_key_to_tmp", side_effect=self.download)
        self.mock("apps.infrastructure.storage.r2.upload_fileobj_to_r2_storage", side_effect=self.upload)
        self.mock("apps.infrastructure.storage.r2.copy_storage_object_to_file", side_effect=self.copy)
        self.sign = self.mock("apps.infrastructure.storage.r2.generate_presigned_get_url_storage",
                              return_value="https://example.test/fresh")
        self.delete = self.mock("apps.infrastructure.storage.r2.delete_object_r2_storage")
        with fitz.open() as doc:
            doc.new_page().insert_text((72, 100), "1. Synthetic question for slides")
            self.pdf = doc.tobytes()

    def mock(self, target, **kwargs):
        p = patch(target, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def staff(self, name, tenant=None):
        tenant = tenant or self.tenant
        user = get_user_model().objects.create_user(username=name, tenant=tenant, is_staff=True)
        TenantMembership.ensure_active(tenant=tenant, user=user, role="teacher")
        return user

    def publish(self, job):
        self.published.append(job)
        return True

    def upload(self, *, key, fileobj, **kwargs):
        self.objects[key] = fileobj.read()

    def download(self, *, r2_key, job_id):
        path = Path(tempfile.mkdtemp()) / "input.pdf"
        path.write_bytes(self.objects[r2_key])
        return str(path)

    def copy(self, *, key, destination, max_bytes):
        return destination.write(self.objects[key])

    def call(self, suffix="", data=None, user=None, tenant=None):
        path = "/api/v1/tools/ppt/batches/" + suffix
        if data is None:
            request = self.factory.get(path)
        else:
            request = self.factory.post(path, data, format="multipart" if suffix == "uploads/" else "json")
        request.tenant = tenant or self.tenant
        force_authenticate(request, user=user or self.owner)
        match = resolve(path)
        with self.captureOnCommitCallbacks(execute=True):
            return match.func(request, **match.kwargs)

    def stage(self, content=None):
        pdf = SimpleUploadedFile("수업.pdf", content or self.pdf, "application/pdf")
        response = self.call("uploads/", {"pdf": pdf})
        self.assertEqual(response.status_code, 201, response.data)
        return response.data["token"]

    def plan(self, count=2):
        return {"request_id": str(uuid.uuid4()), "items": [
            {"token": self.stage(), "settings": {"invert": bool(i), "aspect_ratio": "4:3" if i else "16:9"}}
            for i in range(count)
        ]}

    def callback(self, job):
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(dispatch_ai_result_to_domain(
                job_id=job.id, source_domain=job.source_domain, source_id=job.source_id,
                status="DONE", result_payload={}, error=None,
            ))

    def finish(self, job, *, fail=False, notify=True):
        row = AIJobModel.objects.get(job_id=job.id)
        row.status = "DONE"
        if fail:
            # Basic failures can have a DONE row and a terminal error.
            row.error_message = "private-storage-path"
        else:
            result = handle_tools_job(job)
            self.assertEqual(result.status, "DONE", result)
            AIResultModel.objects.create(job=row, payload=result.result)
        row.completed_at = timezone.now()
        row.save()
        if notify:
            self.callback(job)

    def test_background_success_duplicate_delivery_reload_and_download(self):
        plan = self.plan()
        accepted = self.call(data=plan)
        self.assertEqual(accepted.status_code, 201, accepted.data)
        batch = accepted.data["id"] + "/"
        self.assertEqual(self.call(data=plan).data, accepted.data)
        self.assertEqual(len(self.published), 1)
        self.assertEqual([i["status"] for i in accepted.data["items"]], ["RUNNING", "WAITING"])
        first = self.published[0]
        self.assertFalse(first.payload["settings"]["invert"])
        self.finish(first)
        self.callback(first)
        self.assertEqual(len(self.published), 2)
        self.assertTrue(self.published[1].payload["settings"]["invert"])
        self.finish(self.published[1])
        summary = self.call().data["batches"][0]
        self.assertEqual(self.call(batch).data, summary)
        self.assertEqual([i["status"] for i in summary["items"]], ["DONE", "DONE"])
        self.assertNotIn("r2_key", str(summary))
        self.assertNotIn("download_url", str(summary))
        item = summary["items"][0]
        self.assertEqual(item["job_id"], first.id)
        individual = self.call(batch + f"items/{item['id']}/download/")
        self.assertEqual(individual.data["filename"], "수업.pptx")
        self.assertEqual(self.sign.call_args.kwargs["expires_in"], 3600)
        archive = self.call(batch + "download/")
        with zipfile.ZipFile(io.BytesIO(b"".join(archive.streaming_content))) as z:
            self.assertEqual(z.namelist(), ["01_수업.pptx", "02_수업.pptx"])
            for name, expected in zip(z.namelist(), [16/9, 4/3]):
                pptx = Presentation(io.BytesIO(z.read(name)))
                self.assertGreater(len(pptx.slides), 0)
                self.assertAlmostEqual(pptx.slide_width / pptx.slide_height, expected, places=3)
        archive.file_to_stream.close()
        maintain_batches()
        self.assertEqual(self.delete.call_count, 2)
        self.assertEqual({x.kwargs["key"] for x in self.delete.call_args_list},
                         {job.payload["r2_key"] for job in self.published})
        AIResultModel.objects.filter(job__job_id=first.id).update(payload={"r2_key": "tenants/other/file.pptx"})
        self.assertEqual(self.call(batch + "download/").status_code, 409)

    def test_cancel_failure_recovery_no_poll_and_no_duplicate_retry(self):
        pending = self.call(data=self.plan(3)).data
        base = pending["id"] + "/items/"
        first, second, third = [base + item["id"] + "/" for item in pending["items"]]
        self.assertEqual(self.call(first + "cancel/", {}).status_code, 409)
        self.assertEqual(self.call(third + "cancel/", {}).status_code, 200)
        self.finish(self.published[0], fail=True, notify=False)
        PptBatch.objects.update(check_at=timezone.now())
        with self.captureOnCommitCallbacks(execute=True):
            maintain_batches()
        self.assertEqual(len(self.published), 2)
        self.assertEqual(self.call(second + "cancel/", {}).status_code, 409)
        retry = self.call(first + "retry/", {"attempt": 1})
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(len(self.published), 2)
        self.assertNotIn("private-storage-path", str(retry.data))
        self.finish(self.published[1])
        self.assertEqual(len(self.published), 3)
        self.assertEqual(self.published[0].payload, self.published[2].payload)
        self.callback(self.published[0])
        self.finish(self.published[2], fail=True)
        self.assertEqual(self.call(first + "retry/", {"attempt": 1}).status_code, 409)
        self.assertEqual(self.call(first + "retry/", {"attempt": 2}).status_code, 200)
        self.finish(self.published[3])
        self.assertEqual([i["status"] for i in self.call().data["batches"][0]["items"]],
                         ["DONE", "DONE", "CANCELLED"])

    def test_repeated_failures_are_visible_and_do_not_block_the_queue(self):
        self.call(data=self.plan(3))
        with self.assertLogs("apps.domains.tools.ppt.batches", level="ERROR") as logs:
            self.finish(self.published[0], fail=True)
            self.finish(self.published[1], fail=True)
        self.assertIn("PPT_BATCH_REPEATED_FAILURE", "\n".join(logs.output))
        self.assertEqual(len(self.published), 3)
        self.assertEqual(PptBatchItem.objects.get(status="RUNNING").position, 2)

    def test_scope_idempotency_and_bad_upload(self):
        peer = self.staff("peer")
        other = Tenant.objects.create(code="otherbatch", name="Other", is_active=True)
        outsider = self.staff("outsider", other)
        student = get_user_model().objects.create_user(username="student", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=student, role="student")
        self.assertEqual(self.call(user=student).status_code, 403)
        broken = SimpleUploadedFile("broken.pdf", b"not-pdf", "application/pdf")
        self.assertEqual(self.call("uploads/", {"pdf": broken}).status_code, 400)
        self.assertFalse(self.objects)
        plan = self.plan()
        self.assertEqual(self.call(data=plan, user=peer).status_code, 400)
        self.assertEqual(self.call(data=plan, user=outsider, tenant=other).status_code, 400)
        self.assertFalse(PptBatch.objects.exists())
        summary = self.call(data=plan).data
        for user, tenant in [(peer, self.tenant), (outsider, other)]:
            self.assertEqual(self.call(user=user, tenant=tenant).data["batches"], [])
            base = summary["id"] + "/"
            self.assertEqual(self.call(base, user=user, tenant=tenant).status_code, 404)
            self.assertEqual(self.call(base + "download/", user=user, tenant=tenant).status_code, 404)
            path = base + "items/" + summary["items"][1]["id"] + "/cancel/"
            self.assertEqual(self.call(path, {}, user=user, tenant=tenant).status_code, 404)
        plan["items"].reverse()
        self.assertEqual(self.call(data=plan).status_code, 409)
        plan["request_id"] = str(uuid.uuid4())
        self.assertEqual(self.call(data=plan).status_code, 400)
        self.assertEqual(len(self.published), 1)

    def test_lost_send_republishes_same_id_and_expired_retry_never_runs(self):
        submit = self.call(data=self.plan()).data
        send = self.mock("apps.domains.tools.ppt.batches.republish_batch_job")
        AIJobModel.objects.update(created_at=timezone.now() - timedelta(minutes=10))
        PptBatch.objects.update(check_at=timezone.now())
        with self.captureOnCommitCallbacks(execute=True):
            maintain_batches()
            maintain_batches()
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[0].job_id, self.published[0].id)
        self.finish(self.published[0], fail=True)
        PptBatchItem.objects.filter(status="FAILED").update(source_expires_at=timezone.now())
        retry = f"{submit['id']}/items/{submit['items'][0]['id']}/retry/"
        self.assertEqual(self.call(retry, {"attempt": 1}).status_code, 409)
        self.assertFalse(self.call().data["batches"][0]["items"][0]["can_retry"])


@pytest.mark.django_db(transaction=True)
def test_simultaneous_terminal_callbacks_start_the_next_pdf_once():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connection, connections

    from apps.domains.tools.ppt.batches import settle_job

    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks")
    tenant = Tenant.objects.create(code="pptconcurrent", name="Batch race", is_active=True)
    owner = get_user_model().objects.create_user(username="batchrace", tenant=tenant, is_staff=True)
    scope = {"tenant": tenant, "owner": owner}
    batch = PptBatch.objects.create(**scope, request_id=uuid.uuid4(), fingerprint="race")
    first = PptBatchItem.objects.create(**scope, batch=batch, filename="a.pdf", position=0, size=100,
                                        status="RUNNING", job_id=str(uuid.uuid4()), attempt=1)
    PptBatchItem.objects.create(**scope, batch=batch, filename="b.pdf", position=1, size=100, status="WAITING")
    AIJobModel.objects.create(
        job_id=first.job_id, tenant_id=str(tenant.pk), job_type="ppt_generation", status="FAILED",
        source_domain="tools_ppt_batch", source_id=str(batch.pk), payload={
            "owner_user_id": str(owner.pk), "tenant_id": str(tenant.pk), "r2_key": first.source_key,
        },
    )
    start = Barrier(2)

    def settle():
        try:
            start.wait(10)
            settle_job(first.job_id, batch.pk)
        finally:
            connections.close_all()

    with patch("apps.domains.ai.gateway.publish_job", return_value=True) as publish:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(settle) for _ in range(2)]
            for future in futures:
                future.result(timeout=20)
    assert publish.call_count == 1
    assert batch.items.get(status="RUNNING").job_id == publish.call_args.args[0].id
    assert AIJobModel.objects.filter(source_id=str(batch.pk)).count() == 2
