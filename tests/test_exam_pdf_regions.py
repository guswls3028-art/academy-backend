"""Compare the PNGs saved from synthetic paper and teacher PDFs at the storage boundary."""
from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import Mock

import cv2
import fitz
import numpy as np
import pytest

from academy.adapters.ai.detection import segment_dispatcher
from academy.adapters.ai.detection.exam_pdf_regions import trim_exam_box
from academy.application.use_cases.ai.pipelines import pdf_question_pipeline as pipeline
from apps.shared.contracts.ai_job import AIJob


FONT = Path("apps/domains/assets/omr/renderer/fonts/NotoSansKR-Regular.ttf")
RED, GREEN, BLUE, PURPLE = (1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 0, 1)


def _line(page, x, y, text, color=(0, 0, 0)):
    page.insert_text((x, y), text, fontname="noto", fontfile=str(FONT), fontsize=11, color=color)


def _has(image, color):
    return np.count_nonzero(np.all(image == np.array(color) * 255, axis=2)) > 10


@pytest.fixture
def process(tmp_path, monkeypatch):
    objects = {}

    def store(*, key, fileobj, **kwargs):
        data = fileobj.read()
        assert key.split("/")[-2] == sha256(data).hexdigest()
        objects[key] = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)[:, :, ::-1]

    monkeypatch.setattr("apps.infrastructure.storage.r2.upload_fileobj_to_r2_storage", store)
    client = Mock()
    client.upload_fileobj.side_effect = lambda *, Key, Fileobj, **kw: store(key=Key, fileobj=Fileobj)
    monkeypatch.setattr("apps.infrastructure.storage.exam_images._get_s3_client", lambda: client)
    monkeypatch.setattr(pipeline, "_extract_ocr_page_texts", lambda pages: {})
    monkeypatch.setattr(segment_dispatcher, "is_ocr_available", lambda: False)

    def run(doc, role="problem"):
        path = tmp_path / "synthetic.pdf"
        doc.save(path)
        doc.close()
        segment_dispatcher.begin_pdf_seg_scope()
        try:
            result = pipeline.run_pdf_question_pipeline(
                job=AIJob.new(type="question_segmentation", payload={}), local_path=str(path),
                payload={"exam_id": "20", "source_role": role}, tenant_id="17", record_progress=lambda *a, **kw: None,
            )
        finally:
            segment_dispatcher.cleanup_registered_pdf_seg_tmp_dirs()
        assert result.status == "DONE"
        return json.loads(json.dumps(result.result)), objects

    return run


@pytest.mark.parametrize("heading", ["[1~3] 다음 글을 읽고 물음에 답하시오.", "※ [1～3] 다음 글을 읽으시오.",
                                     "Questions 1–3 refer to this passage."])
def test_passage_is_separate_identical_and_only_with_its_own_stems(process, heading):
    doc = fitz.open()
    for i in range(2):
        page = doc.new_page(width=595, height=842)
        _line(page, 30, 30, "English Test", PURPLE)
        if not i:
            _line(page, 30, 61, heading, GREEN)
            _line(page, 30, 85, "A bird returned to the tree in spring.", GREEN)
        for j, y in enumerate((160, 490)):
            n = 2 * i + j + 1
            _line(page, 33, y, f"{n}. 다음 중 옳은 것은?", (RED, BLUE)[j])
            _line(page, 33, y + 35, "Choose a verb.")
            page.draw_line((33, y + 37), (100, y + 37))
            _line(page, 33, y + 68, "① 1   ② 2   ③ 3   ④ 4   ⑤ 5")
    result, images = process(doc)
    assert [q["number"] for q in result["questions"]] == [1, 2, 3, 4]
    fragments = []
    for question in result["questions"]:
        n = question["number"]
        key = result["question_image_keys"][str(n)]
        crop = images[key]
        assert _has(crop, RED) == bool(n % 2) and _has(crop, BLUE) != bool(n % 2)
        assert _has(crop, GREEN) == (n <= 3) and not _has(crop, PURPLE)
        if n == 4:
            assert "shared_passage_v1" not in question
            continue
        mark = question["shared_passage_v1"]
        assert mark["png"] == key.split("/")[-2] and mark["offset"] == 0 and mark["number"] == n
        passage = crop[:mark["height"], :mark["width"]]
        assert _has(passage, GREEN) and not _has(passage, RED) and not _has(passage, BLUE)
        fragments.append((mark["group"], passage.shape, passage.tobytes()))
        assert crop.shape[0] == mark["height"] + 12 + question["bbox"][3]
    assert len(set(fragments)) == 1


@pytest.mark.parametrize("heading", ["[1~2] 다음 글을 읽고 물음에 답하시오.", "Questions 1-2 refer to this text."])
def test_left_passage_does_not_replace_the_first_right_column_stem(process, heading):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    _line(page, 33, 68, heading, GREEN)
    _line(page, 33, 91, "A small bird is singing on the branch of the tree.", GREEN)
    page.draw_line((302, 50), (302, 788), color=PURPLE)
    for n, y in enumerate((160, 440), 1):
        _line(page, 320, y, f"{n}. 다음 중 옳은 것은?", RED if n == 1 else BLUE)
        _line(page, 320, y + 32, "A sentence. Read the above and answer.")
        _line(page, 320, y + 64, "① 1   ② 2   ③ 3   ④ 4   ⑤ 5")
    result, images = process(doc)
    first, second = result["questions"]
    assert first["shared_passage_v1"]["group"] == second["shared_passage_v1"]["group"]
    for question in (first, second):
        crop = images[result["question_image_keys"][str(question["number"])]]
        assert _has(crop, GREEN) and not _has(crop, PURPLE)
        assert _has(crop, RED) == (question is first)
        assert _has(crop, BLUE) == (question is second)


@pytest.mark.parametrize("role", ["problem", "explanation"])
def test_numbered_solutions_exclude_other_columns_folios_and_keep_original(process, role):
    doc = fitz.open()
    if role == "problem":
        page = doc.new_page(width=595, height=842)
        for n in range(1, 5):
            _line(page, 33, 165 * n, f"{n}. 다음 중 옳은 것은?")
            _line(page, 33, 165 * n + 45, "① 1   ② 2   ③ 3   ④ 4   ⑤ 5")
    page = doc.new_page(width=595, height=842)
    _line(page, 33, 48, "정답 및 해설", PURPLE)
    colors = (RED, GREEN, BLUE, (0, 1, 1))
    for i, color in enumerate(colors):
        x, y = 33 + 282 * (i // 2), 110 + 290 * (i % 2)
        _line(page, x, y, f"{i + 1}. [정답] ②")
        _line(page, x, y + 30, "The answer is in the second sentence.", color)
        page.draw_rect((x, y + 48, x + 120, y + 66))
    page.draw_line((297, 70), (297, 785), color=PURPLE)
    _line(page, 180, 805, "- 11 -", PURPLE)
    result, images = process(doc, role)
    entries = result["explanations"]
    assert [e["question_number"] for e in entries] == [1, 2, 3, 4]
    for i, entry in enumerate(entries):
        crop = images[entry["image_key"]]
        assert [_has(crop, c) for c in colors] == [index == i for index in range(4)]
        assert not _has(crop, PURPLE)
        assert 200 < crop.shape[0] < 340  # includes the diagram after the text
        if role == "explanation":
            assert entry["source_render_mode"] == "source_region_preserved"
            assert entry["source_attachment_requires_review"]
            source = images[entry["source_attachment_image_key"]]
            assert _has(source, PURPLE) and all(_has(source, c) for c in colors)


def test_uncertain_repeated_solution_numbers_keep_page_for_review(process):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    for y in (170, 430):
        _line(page, 33, y, "1. Teacher solution from this section.")
    result, _ = process(doc, "explanation")
    entries = result["explanations"]
    assert len(entries) == 2 and entries[0]["image_key"] == entries[1]["image_key"]
    assert all(e["source_render_mode"] == "source_page_preserved" for e in entries)


def test_numbered_english_labels_preserve_page_if_one_upload_fails(process, monkeypatch):
    upload = pipeline.upload_exam_png

    def fail_second_crop(*args, **kwargs):
        if kwargs["filename"] == "q002.png":
            raise TimeoutError("synthetic interrupted upload")
        return upload(*args, **kwargs)

    monkeypatch.setattr(pipeline, "upload_exam_png", fail_second_crop)
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    _line(page, 33, 130, "Q1. Choose the past tense.", GREEN)
    _line(page, 33, 230, "[2] A plural subject requires a plural verb.", RED)
    result, images = process(doc, "explanation")
    first, second = result["explanations"]
    assert first["text"] == "Choose the past tense."
    assert first["source_render_mode"] == "source_region_preserved"
    assert not _has(images[first["image_key"]], RED)
    assert second["source_render_mode"] == "source_page_preserved"
    assert first["source_attachment_image_key"] == second["image_key"]
    assert _has(images[second["image_key"]], RED)


def test_trim_removes_only_outside_rules_and_keeps_underline_diagram_and_choices():
    image = np.full((450, 640, 3), 255, np.uint8)
    cv2.line(image, (6, 0), (6, 449), (0, 0, 0), 2)
    cv2.line(image, (25, 435), (639, 435), (0, 0, 0), 2)
    cv2.putText(image, "1. Read the sentence", (50, 88), cv2.FONT_HERSHEY_SIMPLEX, .8, (0, 0, 0), 2)
    cv2.line(image, (50, 93), (300, 93), (0, 0, 0), 2)
    cv2.rectangle(image, (50, 120), (600, 250), (0, 0, 0), 2)
    cv2.putText(image, "A. a   B. b   C. c   D. d", (50, 320), cv2.FONT_HERSHEY_SIMPLEX, .8, (0, 0, 0), 2)
    x, y, w, h = trim_exam_box(image, (0, 0, 640, 450))
    assert 8 < x < 50 and y < 70 and x + w > 600 and 322 < y + h < 432


@pytest.mark.parametrize("footer_rule", [True, False])
def test_teacher_dividers_detached_from_text_and_crossing_column(process, footer_rule):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    _line(page, 32, 38, "정답 및 해설")
    for i in range(4):
        x, y = 32 + 286 * (i // 2), 120 + 325 * (i % 2)
        _line(page, x, y, f"{i + 1}. [정답] ③")
        _line(page, x, y + 28, "This sentence needs a singular verb.", BLUE)
        page.draw_line((x, y + 31), (x + 208, y + 31), color=GREEN)
        if not i % 2:
            page.draw_line((x, y + 125), (x + 235, y + 125), color=PURPLE)
    page.draw_line((298, 58), (298, 784), color=PURPLE)
    if footer_rule:
        page.draw_line((30, 782), (565, 782), color=PURPLE)
    _line(page, 261, 814, "- 1 -")
    result, images = process(doc, "explanation")
    assert [e["question_number"] for e in result["explanations"]] == [1, 2, 3, 4]
    for item in result["explanations"]:
        crop = images[item["image_key"]]
        assert _has(crop, BLUE) and _has(crop, GREEN)
        assert not _has(crop, PURPLE)
        assert crop.shape[0] < 175
        assert _has(images[item["source_attachment_image_key"]], PURPLE)


def test_solution_preserves_boxed_figure_internal_line_and_long_underline():
    image = np.full((620, 620, 3), 255, np.uint8)
    cv2.putText(image, "1. Solution", (25, 55), cv2.FONT_HERSHEY_SIMPLEX, .8, (0, 0, 0), 2)
    cv2.line(image, (25, 60), (590, 60), (0, 0, 0), 2)
    cv2.line(image, (25, 145), (590, 145), (0, 0, 0), 2)
    cv2.rectangle(image, (25, 266), (590, 410), (0, 0, 0), 2)
    x, y, w, h = trim_exam_box(image, (0, 0, 620, 620), solution=True)
    assert x < 25 and y < 35 and x + w > 590 and y + h > 410
    x, y, w, h = trim_exam_box(image, (0, 0, 620, 124), solution=True)
    assert y + h > 60
