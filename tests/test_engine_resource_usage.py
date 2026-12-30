"""Synthetic pages only. Check outputs and work counts independently of CPU speed."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import weakref

import cv2
import numpy as np
import pytest

from academy.adapters.ai.detection import hybrid_vlm_classifier as hybrid
from academy.adapters.ai.detection import segment_dispatcher as dispatcher
from academy.adapters.ai.detection import segment_opencv as opencv
from academy.adapters.ai.detection import segment_yolo as yolo
from academy.adapters.ai.detection.page_reader import page_reader
from academy.adapters.ai.omr import engine
from academy.application.use_cases.ai.pipelines import matchup_pipeline as matchup
from academy.application.use_cases.ai.pipelines import pdf_question_pipeline as pdf
from academy.domain.tools.paper_type import classify_paper_type
from apps.infrastructure.storage import r2


@pytest.mark.parametrize("delta", [0, 4, 5, 6, 255])
def test_omr_quality_threshold_matches_original_reduction(delta):
    # Vertical stripes alternate +/-2*delta in the default Laplacian.
    gray = np.zeros((60, 80), np.uint8)
    gray[:, ::2] = delta
    legacy = cv2.Laplacian(gray, cv2.CV_64F).var()
    assert legacy == 4 * delta**2
    assert (engine._laplacian_variance(gray) < 100) == (legacy < 100)
    bgr = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    _, raw, adjusted, binary = engine.prepare_omr_images(
        image_bgr=bgr, meta={"page": {"width": 297, "height": 210}},
        config=engine.AnswerDetectConfig(use_clahe=False),
    )
    expected = cv2.adaptiveThreshold(
        cv2.GaussianBlur(gray, (5, 5), 0), 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV, 21 if legacy < 100 else 15, 3 if legacy < 100 else 5,
    )
    assert np.array_equal(binary, expected)
    assert not np.shares_memory(raw, adjusted)


def test_omr_extreme_contrast_and_fixed_threshold(monkeypatch):
    gray = ((np.indices((301, 401)).sum(axis=0) % 2) * 255).astype(np.uint8)
    assert engine._laplacian_variance(gray) == pytest.approx(cv2.Laplacian(gray, cv2.CV_64F).var())
    monkeypatch.setattr(engine, "_laplacian_variance", Mock(side_effect=AssertionError))
    *_, binary = engine.prepare_omr_images(
        image_bgr=cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR),
        meta={"page": {"width": 297, "height": 210}},
        config=engine.AnswerDetectConfig(use_clahe=False, use_adaptive_threshold=False),
    )
    assert np.array_equal(binary, 255 - gray)


def test_scan_variants_share_decode_and_preserve_distinct_merge_policies(monkeypatch):
    read = Mock(return_value=np.full((1000, 800, 3), 255, np.uint8))
    monkeypatch.setattr(cv2, "imread", read)
    monkeypatch.setattr(dispatcher, "is_ocr_available", lambda: False)
    regions = Mock(return_value=[(100, 220), (250, 390)])
    monkeypatch.setattr(opencv, "_find_content_regions", regions)
    info = {"image_path": "page", "paper_type": "scan_dual"}
    dispatcher._prime_scan_layout_boxes_for_pdf([info], source_type="other", handwriting_bias=None)
    read.assert_called_once_with("page")
    assert regions.call_count == 2
    assert info[dispatcher._SCAN_LAYOUT_BOXES_DEFAULT] == [
        (0, 100, 400, 120), (0, 250, 400, 140), (400, 100, 400, 120), (400, 250, 400, 140),
    ]
    assert info[dispatcher._SCAN_LAYOUT_BOXES_FRAGMENT_MERGED] == [(0, 100, 400, 290), (400, 100, 400, 290)]
    read.return_value = np.zeros((60, 80, 3), np.uint8)
    assert opencv.scan_layout_variants("tiny") == ([], [])


def test_classifier_reuses_ocr_pixels_and_decodes_once_without_them(monkeypatch):
    image = np.full((400, 600, 3), 255, np.uint8)
    read = Mock(return_value=image)
    monkeypatch.setattr(cv2, "imread", read)
    args = dict(image_path="scan", page_width=600, page_height=400)
    decoded = classify_paper_type(**args, image_bgr=image)
    read.assert_not_called()
    assert classify_paper_type(**args) == decoded
    read.assert_called_once_with("scan")
    assert decoded.debug["is_dual_pixel"] == opencv.detect_dual_column_pixel("scan", image_bgr=image)


def test_page_reads_retry_failures_evict_and_stay_in_scope(monkeypatch):
    read = Mock(side_effect=[None, "original", "second", "third", "again", "other-job"])
    monkeypatch.setattr(cv2, "imread", read)
    load = page_reader(allowed_paths={"a", "b", "c"}, capacity=2)
    assert load("foreign") is None
    assert load("a") is None
    assert load("a") == "original" and load("b") == "second"
    assert load("a") == "original" and load("c") == "third"
    assert load("b") == "again"
    assert page_reader()("a") == "other-job"


def test_exam_loads_only_referenced_pages_and_rejects_foreign_fragments(monkeypatch):
    page = {"page_index": 1, "image_path": "body", "boxes": [(0, 0, 8, 8)]}
    part = {"source": "context", "bounds": (0, 0, 8, 4), "before": True}
    page["related_crops"] = [[part]]
    pages = [page, {"page_index": 0, "image_path": "context"}, {"page_index": 2, "image_path": "unused"}]
    read = Mock(side_effect=lambda path: np.full((8, 8, 3), 42 if path == "body" else 88, np.uint8))
    monkeypatch.setattr(cv2, "imread", read)
    put = Mock()
    monkeypatch.setattr(r2, "upload_fileobj_to_r2_storage", put)
    args = dict(pages=pages, tenant_id="3", exam_id=7, job_id="test",
                questions=[dict(page_index=1, number=1, bbox=page["boxes"][0])])
    assert pdf._crop_and_upload_question_images(**args)[1]
    png = put.call_args.kwargs["fileobj"].getvalue()
    image = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
    assert (image[:4] == 88).all() and (image[-8:] == 42).all()
    part["source"] = "foreign"
    assert pdf._crop_and_upload_question_images(**args) == {}
    assert [c.args[0] for c in read.call_args_list] == ["body", "context", "body"]
    put.assert_called_once()


def test_matchup_reuses_crops_and_limits_page_lifetime(monkeypatch):
    live = []

    def decode(path):
        if checking_areas and live:
            assert live[-1]() is None
        image = np.full((40, 40, 3), int(path), np.uint8)
        live.append(weakref.ref(image))
        return image

    monkeypatch.setattr(cv2, "imread", decode)
    questions = [dict(image_path=str(i // 2), bbox=(0, 0, 10, 10), number=i+1) for i in range(10)]
    checking_areas = True
    assert matchup._filter_questions_by_min_area(questions, min_ratio_raw=".1", document_id=7) == []
    checking_areas = False
    assert len(live) == 5 and not any(ref() is not None for ref in live)
    live.clear()
    monkeypatch.setenv("MATCHUP_OVER_CROP_PADDING", "0")
    put = Mock()
    monkeypatch.setattr(r2, "upload_fileobj_to_r2_storage", put)
    monkeypatch.setattr(cv2, "imwrite", Mock(side_effect=AssertionError))
    try:
        matchup._upload_cropped_images(questions, "3", "7", "test")
        assert len(live) == 5 and put.call_count == len(questions)
        for q, call in zip(questions, put.call_args_list):
            assert Path(q["cropped_image_path"]).read_bytes() == call.kwargs["fileobj"].getvalue()
    finally:
        matchup._cleanup_cropped_image_temps(questions)
    live.clear()
    classify = Mock(side_effect=["problem", "_error:timeout"])
    monkeypatch.setattr(hybrid, "classify_box_image", classify)
    kept, stats = hybrid.filter_questions_by_hybrid_vlm(questions, cost_cap_calls=2)
    assert kept == questions and stats["errors"] == 1 and stats["cost_cap_hit"]
    assert len(live) == 1 and classify.call_count == 2


def test_yolo_transfers_all_coordinates_once_and_preserves_order(monkeypatch):
    coords = Mock()
    coords.cpu.return_value.numpy.return_value = np.array([
        [2.1, 20.3, 6.2, 25.7], [8, 9, 12, 13], [1, 9, 5, 13], [2, 3, 2, 5],
    ])
    boxes = Mock()
    boxes.__len__ = Mock(return_value=4)
    boxes.xyxy = coords
    monkeypatch.setattr(yolo, "_get_model", lambda: Mock(return_value=[SimpleNamespace(boxes=boxes)]))
    assert yolo.segment_questions_yolo("scan") == [(1, 9, 4, 4), (8, 9, 4, 4), (2, 20, 4, 5)]
    coords.cpu.assert_called_once()
