"""Question-image warnings must survive both consumers and spare intentional shared content."""

from pathlib import Path
from types import SimpleNamespace

import cv2
import fitz
import numpy as np
import pytest

from academy.adapters.ai.detection import segment_dispatcher as dispatcher
from academy.adapters.ai.detection.question_crop_quality import crop_warnings
from academy.application.use_cases.ai.pipelines.matchup_pipeline import _boxes_to_questions
from academy.application.use_cases.ai.pipelines.pdf_question_pipeline import _build_question_list
from academy.domain.tools.segmentation_review import internal_number_gaps


@pytest.mark.parametrize("order", ["columns", "rows"])
@pytest.mark.parametrize("style", ["expression", "wrap", "english", "mixed", "math"])
def test_column_geometry_without_prompt_keywords(tmp_path, order, style):
    font = Path("apps/domains/assets/omr/renderer/fonts/NotoSansKR-Regular.ttf")
    path = tmp_path / "geometry.pdf"
    lines = []
    with fitz.open() as doc:
        page = doc.new_page(width=595, height=842)
        for col, x in enumerate((34, 315)):
            for row, y in enumerate((88, 405)):
                n = col * 2 + row + 1
                question = {
                    "expression": ["(x+1)(x-2)=0 의 해는?"],
                    "wrap": ["다음 함수의 그래프를 보고", "옳은 것을 모두 고르시오."],
                    "english": ["Let x be a real number.", "What is the value of x?"],
                    "math": ["두 실수 x, y가 아래 조건을", "만족할 때, x+y의 최댓값은?"],
                    "mixed": ["다음 중 옳은 것은?"] if not row else ["두 실수 x, y가 아래 조건을", "만족하면?"],
                }[style]
                question[0] = f"{n}. {question[0]}"
                lines.extend((x, y + offset * (13 if style == "wrap" else 19), text, n)
                             for offset, text in enumerate(question))
                lines.append((x, y + 142, "① 10   ② 20   ③ 30   ④ 40   ⑤ 50", n))
                page.draw_rect(fitz.Rect(x + 5, y + 44, x + 210, y + 115), width=1.3)
        if order == "rows":
            lines.sort(key=lambda line: line[1])
        for x, y, text, _ in lines:
            page.insert_text((x, y), text, fontname="noto", fontfile=str(font), fontsize=11)
        doc.save(path)
    dispatcher.begin_pdf_seg_scope()
    try:
        pages = dispatcher.segment_questions_multipage(str(path))["pages"]
        assert not pages[0]["quality_flags"]
        for questions in (_boxes_to_questions(pages), _build_question_list(pages, {})):
            assert [q["number"] for q in questions] == [1, 2, 3, 4]
            for q in questions:
                x, y, w, h = q["bbox"]
                box = fitz.Rect(x * .36, y * .36, (x + w) * .36, (y + h) * .36)
                for sx, sy, _, n in lines:
                    assert (fitz.Point(sx + 2, sy - 4) in box) == (n == q["number"])
                i = q["number"] - 1
                sx, sy = (34, 315)[i // 2], (88, 405)[i % 2]
                assert box.contains(fitz.Rect(sx + 5, sy + 44, sx + 210, sy + 115))
    finally:
        dispatcher.cleanup_registered_pdf_seg_tmp_dirs()


def test_cut_figure_and_choice_belong_to_the_same_column_only(tmp_path):
    image = np.full((500, 640), 255, np.uint8)
    cv2.rectangle(image, (52, 80), (202, 204), 0, 2)
    cv2.line(image, (389, 20), (389, 480), 0, 2)
    path = str(tmp_path / "scan.png")
    assert cv2.imwrite(path, image)
    info = dict(image_path=path, render_scale_x=2, render_scale_y=2, text_blocks=[
        SimpleNamespace(text="① yes ② no", x0=22, x1=110, y0=104, y1=112),
        SimpleNamespace(text="⑤ final", x0=20, x1=100, y0=182, y1=200),
    ])
    boxes = [(20, 20, 240, 143), (20, 315, 240, 125), (330, 20, 255, 153)]
    warnings = crop_warnings(info, boxes, [])
    assert warnings == [["choices_clipped", "figure_clipped"], [], []]
    pages = [{"page_index": 0, "image_path": path, "boxes": boxes, "numbers": [1, 2, 3], "quality_flags": warnings}]
    assert _boxes_to_questions(pages)[0]["meta_extra"]["segmentation_flags"] == warnings[0]
    assert _build_question_list(pages, {})[0]["quality_flags"] == warnings[0]
    boxes[0] = (20, 20, 240, 214)
    assert crop_warnings(info, boxes, []) == []


def test_matchup_rechecks_actual_uploaded_padding_and_replacement_crops(tmp_path, monkeypatch):
    from academy.application.use_cases.ai.pipelines import matchup_pipeline
    import apps.infrastructure.storage.r2 as r2

    image = np.full((500, 640), 255, np.uint8)
    cv2.rectangle(image, (52, 80), (202, 204), 0, 2)
    path = str(tmp_path / "scan.png")
    assert cv2.imwrite(path, image)
    page = {"page_index": 0, "image_path": path, "boxes": [(20, 20, 240, 143)],
            "choice_rows": [(38, 210, 210, 227, 2, 2)]}
    question = {"image_path": path, "number": 1, "page_index": 0, "bbox": [20, 20, 240, 143],
                "meta_extra": {"segmentation_flags": ["clean_pdf_v2", "figure_clipped"]}}
    monkeypatch.setattr(r2, "upload_fileobj_to_r2_storage", lambda **kwargs: None)
    monkeypatch.setenv("MATCHUP_OVER_CROP_PADDING", "0")
    for height, expected in [(222, []), (161, ["choices_clipped", "figure_clipped"])]:
        question["bbox"][3] = height
        matchup_pipeline._upload_cropped_images([question], "17", "23", "quality")
        try:
            matchup_pipeline._check_uploaded_crops([page], [question])
            assert question["meta_extra"]["segmentation_flags"] == ["clean_pdf_v2", *expected]
            assert "_uploaded_box" not in question
        finally:
            Path(question.pop("cropped_image_path")).unlink()
    invalid = {"image_path": path, "number": 2, "page_index": 0, "bbox": [720, 20, 40, 40]}
    matchup_pipeline._upload_cropped_images([invalid], "17", "23", "invalid-quality")
    assert "image_key" not in invalid


def test_photo_edges_shadows_and_page_rules_are_not_diagrams(tmp_path):
    image = np.full((1600, 1200), 245, np.uint8)
    image[:, :85] = 35
    image[1340:, :300] = 70
    for x in (144, 565, 626, 1140):
        cv2.line(image, (x, 80), (x, 1500), 0, 2)
    boxes = [(0, 65, 600, 740), (600, 65, 600, 740), (0, 850, 600, 640)]
    path = str(tmp_path / "photo.jpg")
    info = {"image_path": path, "paper_type": "student_answer_photo"}
    assert cv2.imwrite(path, image)
    assert crop_warnings(info, boxes, []) == []
    cv2.rectangle(image, (233, 646), (460, 835), 0, 3)
    assert cv2.imwrite(path, image)
    assert crop_warnings(info, boxes, []) == [["figure_clipped"], [], []]


def test_overlap_requires_ink_and_excludes_shared_passages(tmp_path):
    path = str(tmp_path / "page.png")
    info = {"image_path": path}
    boxes = [(20, 20, 240, 200), (20, 121, 240, 200)]
    image = np.full((400, 400), 255, np.uint8)
    assert cv2.imwrite(path, image)
    assert not crop_warnings(info, boxes, [])
    image[150:172, 60:143] = 0
    assert cv2.imwrite(path, image)
    assert crop_warnings(info, boxes, []) == [["question_overlap"], ["question_overlap"]]
    assert not crop_warnings(info, boxes, [{"context_box": boxes[0]}, {}])
    assert not crop_warnings(info, boxes, [{}, {"semantic_flags": ["shared_context"]}])
    assert not crop_warnings({"image_path": str(tmp_path / "absent.png")}, boxes[:1], [])


def test_internal_gaps_do_not_guess_the_first_last_or_section_boundary():
    assert internal_number_gaps([11, 14, 11, 12, 101, 102, 201, 0, None, 10**9]) == [13]
    assert internal_number_gaps([1, 2, 3, 4, 99, 101]) == []
