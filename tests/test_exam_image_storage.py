"""Worker retries may arrive after approval. Exercise real upload bytes against an in-memory store."""

from hashlib import sha256
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from academy.adapters.tools.hwp_endnote_images import HwpEndnoteExtraction, HwpEndnoteVisual
from academy.application.use_cases.ai.pipelines import hwp_question_pipeline as hwp, pdf_question_pipeline as pdf
from apps.infrastructure.storage import r2
from apps.shared.contracts.ai_job import AIJob


@pytest.fixture
def store(monkeypatch):
    objects = {"tenants/3/exams/questions/7/q001.png": b"legacy approved"}

    def put(*, key, fileobj, content_type):
        assert content_type == "image/png"
        data = fileobj.read()
        assert key.split("/")[-2] == sha256(data).hexdigest()
        objects[key] = data

    delete = Mock()
    monkeypatch.setattr(r2, "delete_object_r2_storage", delete)
    monkeypatch.setattr(r2, "upload_fileobj_to_r2_storage", put)
    monkeypatch.setattr(hwp, "upload_fileobj_to_r2_storage", put)
    yield objects
    delete.assert_not_called()
    assert objects["tenants/3/exams/questions/7/q001.png"] == b"legacy approved"


def test_pdf_crops_and_support_pages_use_final_bytes_across_jobs(monkeypatch, store):
    page = {"page_index": 0, "image_path": "synthetic", "numbers": [1], "boxes": [(0, 0, 8, 8)]}
    question = {"page_index": 0, "number": 1, "bbox": page["boxes"][0]}
    solution = {"question_number": 1, "page_index": 0}
    image = np.zeros((16, 16, 3), np.uint8)
    monkeypatch.setattr(cv2, "imread", lambda _: image)

    def save(job, tenant="3", exam=7):
        params = dict(pages=[page], tenant_id=tenant, exam_id=exam, job_id=job)
        keys = [
            pdf._crop_and_upload_question_images(questions=[question], **params)[1],
            pdf._crop_and_upload_explanation_images(explanations=[solution], **params)[1],
        ]
        for role in ("answer", "explanation"):
            entry = {"page_index": 0}
            pdf._attach_preserved_support_pages(entries=[entry], source_role=role, **params)
            keys.append(entry["source_image_key" if role == "answer" else "image_key"])
        return keys

    keys = save("approved")
    for key, kind in zip(keys, ("questions", "explanations", "answer-sources", "explanation-sources")):
        assert key.startswith(f"tenants/3/exams/{kind}/7/")
        assert key.endswith("/page-001.png" if kind.endswith("-sources") else "/q001.png")
    approved = dict(store)
    assert save("retry") == keys and store == approved
    assert set(keys).isdisjoint(save("same-file", tenant="4"))
    assert set(keys).isdisjoint(save("same-file", exam=8))
    image[:] = 128
    assert set(keys).isdisjoint(save("approved"))
    assert all(store[key] == data for key, data in approved.items())


def test_pdf_interrupted_after_put_reuses_the_unconfirmed_object(monkeypatch, store):
    monkeypatch.setattr(cv2, "imread", lambda _: np.zeros((8, 8, 3), np.uint8))
    put = r2.upload_fileobj_to_r2_storage

    def interrupted(**kwargs):
        put(**kwargs)
        raise TimeoutError("lost receipt")

    params = dict(
        pages=[{"page_index": 0, "image_path": "synthetic"}], tenant_id="3", exam_id=7,
        questions=[{"number": 1, "page_index": 0, "bbox": [0, 0, 8, 8]}],
    )
    monkeypatch.setattr(r2, "upload_fileobj_to_r2_storage", interrupted)
    assert pdf._crop_and_upload_question_images(job_id="interrupted", **params) == {}
    assert len(store) == 2
    before = dict(store)
    monkeypatch.setattr(r2, "upload_fileobj_to_r2_storage", put)
    assert pdf._crop_and_upload_question_images(job_id="retry", **params)[1] in before
    assert store == before


@pytest.mark.parametrize("filename", ["paper.hwp", "paper.hwpx"])
def test_hwp_problem_explanation_and_raw_attachment_share_retry_policy(monkeypatch, store, filename):
    def save(shade):
        def visual(delta):
            ok, png = cv2.imencode(".png", np.full((8, 8, 3), shade + delta, np.uint8))
            assert ok
            return HwpEndnoteVisual(number=1, png_bytes=png.tobytes(), width=8, height=8, picture_count=1)

        extraction = HwpEndnoteExtraction(
            control_numbers=(1,), visuals=(visual(1),), paired_visuals=(visual(2),), problem_visuals=(visual(3),),
        )
        monkeypatch.setattr(hwp, "extract_document_endnotes", lambda *args, **kwargs: extraction)
        job = AIJob.new(type="question_segmentation", payload={"exam_id": 7, "filename": filename}, tenant_id="3")
        data = hwp.run_hwp_question_pipeline(
            job=job, local_path="unused", payload=job.payload, tenant_id=job.tenant_id,
            record_progress=lambda *args, **kwargs: None,
        ).result
        _, paired = hwp.extract_and_upload_hwp_explanations(
            local_path="unused", filename=filename, tenant_id="3", exam_id=7,
        )
        assert paired == data["explanations"]
        return data["question_image_keys"][1], paired[0]["image_key"], paired[0]["source_attachment_image_key"]

    keys = save(0)
    for key, kind in zip(keys, ("questions", "explanations", "explanations-review")):
        assert key.startswith(f"tenants/3/exams/{kind}/7/")
        assert key.endswith("/q001-source-attachment.png" if kind == "explanations-review" else "/q001.png")
    approved = dict(store)
    assert save(0) == keys and store == approved
    assert set(keys).isdisjoint(save(127))
    assert all(store[key] == data for key, data in approved.items())
