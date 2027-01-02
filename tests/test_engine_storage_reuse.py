"""Document image uploads keep their bytes, order and recovery with a shared client."""
from hashlib import sha256
from io import BytesIO
from threading import Barrier
from unittest.mock import Mock, call

import cv2
import numpy as np
import pytest

from academy.adapters.ai.detection import segment_dispatcher
from academy.application.use_cases.ai.pipelines import matchup_pipeline as matchup
from academy.application.use_cases.ai.pipelines import pdf_question_pipeline as pdf
from apps.infrastructure.storage import exam_images, r2
from apps.infrastructure.storage.image_uploads import image_upload_batch
from apps.shared.contracts.ai_job import AIJob


@pytest.fixture
def page(monkeypatch, tmp_path):
    pixels = np.arange(48 * 32 * 3, dtype=np.uint8).reshape(48, 32, 3)
    path = str(tmp_path / "page.png")
    assert cv2.imwrite(path, pixels)
    data = dict(page_index=0, image_path=path, numbers=[1, 2, 3],
                boxes=[(0, i * 16, 32, 16) for i in range(3)], has_embedded_text=True)
    segment = Mock(return_value=dict(is_pdf=True, pages=[data], total_boxes=3))
    monkeypatch.setattr(pdf, "segment_questions_multipage", segment)
    monkeypatch.setattr(segment_dispatcher, "segment_questions_multipage", segment)
    monkeypatch.setattr(r2, "_storage_bucket", lambda: "synthetic")
    monkeypatch.setattr(exam_images, "_storage_bucket", lambda: "synthetic")
    return path, np.split(pixels, 3)


def test_pdf_lost_receipt_keeps_other_keys_and_retries_same_png_on_fresh_client(page, monkeypatch):
    path, tiles = page
    monkeypatch.setattr(pdf, "_extract_pdf_text", lambda _: ({}, {}))
    saved = []
    concurrent = Barrier(3, timeout=5)

    def upload(*, Fileobj, Key, Bucket, ExtraArgs, Config):
        assert not Config.use_threads
        concurrent.wait()
        saved.append((Fileobj.read(), Key, Bucket, ExtraArgs))
        if len(saved) <= 3 and Key.endswith("/q002.png"):
            raise TimeoutError("lost response")

    clients = [Mock(), Mock()]
    for client in clients:
        client.upload_fileobj.side_effect = upload
    factory = Mock(side_effect=clients)
    monkeypatch.setattr(exam_images, "_get_s3_client", factory)
    results = [
        pdf.run_pdf_question_pipeline(
            job=AIJob.new(type="question_segmentation", payload={}), local_path=path,
            payload={"exam_id": 9}, tenant_id="7", record_progress=Mock(),
        ).result
        for _ in range(2)
    ]
    expected = []
    for number, tile in enumerate(tiles, 1):
        png = cv2.imencode(".png", tile)[1].tobytes()
        key = f"tenants/7/exams/questions/9/{sha256(png).hexdigest()}/q{number:03d}.png"
        expected.append((png, key, "synthetic", {"ContentType": "image/png"}))
    assert sorted(saved[:3]) == sorted(saved[3:]) == sorted(expected)
    assert list(results[0]["question_image_keys"]) == [1, 3]
    assert "image_missing" in results[0]["questions"][1]["quality_flags"]
    assert list(results[1]["question_image_keys"].values()) == [item[1] for item in expected]
    assert factory.call_count == 2
    for client in clients:
        client.close.assert_called_once_with()


def test_pdf_drains_solutions_and_discards_only_unconfirmed_keys_and_passages(page, monkeypatch):
    path, _ = page
    monkeypatch.setattr(pdf, "_extract_pdf_text", lambda _: ({}, {}))
    monkeypatch.setattr(pdf, "_extract_explanations", lambda *a, **kw: [
        {"question_number": n, "text": str(n), "page_index": 0} for n in (1, 2, 3)
    ])
    monkeypatch.setattr(pdf, "_record_passage", lambda q, **kw: q.update(shared_passage_v1={"number": q["number"]}))
    client = Mock()
    # First crop cannot start a client. The final solution loses its receipt.
    factory = Mock(side_effect=[TimeoutError("setup"), client])
    monkeypatch.setattr(exam_images, "_get_s3_client", factory)

    def upload(*, Key, **kwargs):
        if "/explanations/" in Key and Key.endswith("/q003.png"):
            raise TimeoutError("last write")

    client.upload_fileobj.side_effect = upload
    result = pdf.run_pdf_question_pipeline(
        job=AIJob.new(type="question_segmentation", payload={}), local_path=path,
        payload={"exam_id": 12}, tenant_id="8", record_progress=Mock(),
    ).result
    assert factory.call_count == 2 and client.upload_fileobj.call_count == 5
    client.close.assert_called_once_with()
    assert list(result["question_image_keys"]) == [2, 3]
    first, second, third = result["questions"]
    assert "image_missing" in first["quality_flags"] and "shared_passage_v1" not in first
    assert [row["shared_passage_v1"]["number"] for row in (second, third)] == [2, 3]
    assert [item["text"] for item in result["explanations"]] == ["1", "2", "3"]
    for n, row in enumerate(result["explanations"][:2], 1):
        assert row["image_key"].startswith("tenants/8/exams/explanations/12/")
        assert row["image_key"].endswith(f"/q{n:03d}.png")
    assert "image_key" not in result["explanations"][2]


def test_matchup_shares_client_for_crops_and_page_preview(page, monkeypatch):
    path, tiles = page
    client = Mock()
    factory = Mock(return_value=client)
    monkeypatch.setattr(r2, "_get_s3_client", factory)
    monkeypatch.setenv("MATCHUP_OVER_CROP_PADDING", "0")
    for name in ("_real_vlm_vision_configured", "_apply_vlm_page_role_filter",
                 "_augment_questions_with_vlm_for_empty_pages", "_augment_questions_with_vlm_for_underfilled_pages",
                 "_insert_skeleton_problems", "_extract_texts", "_generate_embeddings", "_generate_image_embeddings"):
        monkeypatch.setattr(matchup, name, Mock(return_value=None))
    monkeypatch.setattr(matchup, "_filter_questions_by_hybrid_vlm", lambda questions, **kw: questions)
    result = matchup.run_matchup_pipeline(
        job=AIJob.new(type="matchup_analysis", payload={}), local_path=path, tenant_id="7",
        payload={"source_type": "school_exam_pdf", "document_id": "9", "excluded_pages": [99]},
        record_progress=Mock(),
    ).result
    puts = [item.kwargs for item in client.upload_fileobj.call_args_list]
    assert len(puts) == 4
    assert [p["Key"] for p in puts] == [q["image_key"] for q in result["problems"]] + result["page_image_keys"]
    assert [p["Fileobj"].getvalue() for p in puts[:3]] == [
        cv2.imencode(".png", tile, [cv2.IMWRITE_PNG_COMPRESSION, 6])[1].tobytes() for tile in tiles
    ]
    assert result["page_dimensions"] == [(32, 48)]
    factory.assert_called_once()
    client.close.assert_called_once_with()


def test_scope_is_lazy_and_restores_outer_client_and_ordinary_uploads_on_failure(monkeypatch):
    outer, inner, timed, normal = (Mock() for _ in range(4))
    factory = Mock(side_effect=[outer, inner, timed, normal])
    monkeypatch.setattr(r2, "_get_s3_client", factory)
    monkeypatch.setattr(r2, "_storage_bucket", lambda: "synthetic")

    def put(key, timeout=None):
        r2.upload_fileobj_to_r2_storage(
            fileobj=BytesIO(b"png"), key=key, content_type="image/png", timeout_seconds=timeout,
        )

    with image_upload_batch():
        factory.assert_not_called()
        put("a")
        with pytest.raises(ValueError, match="stop"), image_upload_batch():
            put("b")
            raise ValueError("stop")
        inner.close.assert_called_once_with()
        put("c", timeout=3)
        put("d")
        outer.close.assert_not_called()
    outer.close.assert_called_once_with()
    put("e")
    assert factory.call_args_list == [call(timeout_seconds=v) for v in (None, None, 3, None)]
    assert [item.kwargs["Key"] for item in outer.upload_fileobj.call_args_list] == ["a", "d"]
    assert normal.upload_fileobj.call_args.kwargs["Key"] == "e"


def test_client_setup_can_recover_and_document_scope_excludes_ocr_cache(monkeypatch):
    images, cache = Mock(), Mock()
    factory = Mock(side_effect=[TimeoutError, images, cache])
    monkeypatch.setattr(r2, "_get_s3_client", factory)
    monkeypatch.setattr(r2, "_storage_bucket", lambda: "synthetic")
    with image_upload_batch():
        with pytest.raises(TimeoutError):
            r2.upload_fileobj_to_r2_storage(fileobj=BytesIO(), key="first", content_type="image/png")
        r2.upload_fileobj_to_r2_storage(fileobj=BytesIO(), key="second", content_type="image/png")
        r2.upload_fileobj_to_r2_storage(fileobj=BytesIO(), key="ocr", content_type="application/json")
    assert images.upload_fileobj.call_args.kwargs["Key"] == "second"
    assert cache.upload_fileobj.call_args.kwargs["Key"] == "ocr"
    images.close.assert_called_once_with()
