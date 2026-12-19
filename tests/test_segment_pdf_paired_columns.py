"""PDF creation order must not change which question is visible in a crop."""

from types import SimpleNamespace

import fitz
import pytest
from PIL import Image

from academy.adapters.ai.detection import segment_dispatcher as dispatcher
from academy.adapters.tools.pymupdf_renderer import PdfDocument, TextBlock
from academy.application.use_cases.ai.pipelines.matchup_pipeline import _boxes_to_questions
from academy.application.use_cases.ai.pipelines.pdf_question_pipeline import _build_question_list


@pytest.mark.parametrize("korean", [True, False])
@pytest.mark.parametrize("order", ["rows", "stems", "mixed", "columns"])
def test_same_row_questions_keep_their_own_stem_diagram_and_choices(tmp_path, korean, order, monkeypatch):
    source = tmp_path / "two-columns.pdf"
    lines = []
    with fitz.open() as doc:
        page = doc.new_page(width=595, height=842)
        for col, x in enumerate((34, 315)):
            for row, y in enumerate((88, 405)):
                number = 2 * col + row + 1
                stem = "다음 중 옳은 것을 고르시오." if korean else "Which statement is correct?"
                lines.extend([
                    (x, y, f"{number}. {stem}", "korea" if korean else "helv", row, True),
                    (x, y + 108, "A. One    B. Two    C. Three", "helv", row, False),
                ])
                page.draw_rect(fitz.Rect(x, y + 25, x + 231, y + 80), width=2)
                page.draw_rect(fitz.Rect(x + 235, y + 40, x + 237, y + 60), width=1)
        if order == "rows":
            lines.sort(key=lambda item: item[1])
        elif order == "stems":
            lines.sort(key=lambda item: (not item[5], item[1] if item[5] else 0))
        elif order == "mixed":
            lines.sort(key=lambda item: (item[4], item[1] if not item[4] else 0))
        for x, y, text, font, _, _ in lines:
            page.insert_text((x, y), text, fontname=font, fontsize=11)
        doc.save(source)

    calls = []
    original = PdfDocument.extract_text_line_groups

    def track(self, index):
        calls.append(index)
        return original(self, index)

    monkeypatch.setattr(PdfDocument, "extract_text_line_groups", track)
    dispatcher.begin_pdf_seg_scope()
    try:
        result = dispatcher.segment_questions_multipage(
            str(source), source_type="school_exam_pdf" if korean else None,
        )
        assert calls == ([] if order == "columns" else [0])
        pages = result["pages"]
        assert [q["number"] for q in _boxes_to_questions(pages)] == [1, 2, 3, 4]
        assert [q["number"] for q in _build_question_list(pages, {})] == [1, 2, 3, 4]
        with Image.open(pages[0]["image_path"]) as rendered:
            scale = 200 / 72
            for i, (x, y, w, h) in enumerate(pages[0]["boxes"]):
                stem_x, stem_y = (34, 315)[i // 2], (88, 405)[i % 2]
                assert x <= stem_x * scale < (stem_x + 231) * scale < x + w < (stem_x + 235) * scale
                assert y < (stem_y - 9) * scale < (stem_y + 108) * scale < y + h
                if i % 2 == 0:
                    assert y + h <= pages[0]["boxes"][i + 1][1]
                if i >= 2:
                    assert x > 295 * scale
                meta = pages[0]["bbox_meta"][i]
                assert meta["display_box"] == (x, y, w, h)
                assert meta["audit_box"] == meta["body_box"]
                assert meta["audit_box"][2] < w
                with rendered.crop((x, y, x + w, y + h)).convert("L") as crop:
                    assert crop.getpixel((round((stem_x + 231) * scale) - x, round((stem_y + 50) * scale) - y)) < 100
    finally:
        dispatcher.cleanup_registered_pdf_seg_tmp_dirs()


@pytest.mark.parametrize("case", ["stacked", "shared", "duplicate", "steps", "decimal", "owner", "failed"])
def test_ambiguous_pairs_preserve_original_blocks(case):
    first = TextBlock("1. 다음 중 옳은 것은?", 34, 80, 201, 94)
    second = TextBlock("2. 다음 중 옳은 것은?", 315, 80, 490, 94)
    if case == "stacked":
        first.x1 = 460
        second = TextBlock(second.text, 34, 96, 451, 110)
    elif case == "duplicate":
        second.text = first.text
    elif case == "steps":
        first.text, second.text = "1. 비커에 물을 담는다.", "2. 온도를 잰다."
    elif case == "decimal":
        second.text = "3.14 is the value used."
    blocks = [TextBlock(first.text + "\n" + second.text, 34, 80, 490, second.y1)]
    groups = [[first, second]]
    if case in ("shared", "owner"):
        title = "[1~2] 공통 자료" if case == "shared" else "7. Read the following statements."
        blocks.insert(0, TextBlock(title, 34, 40, 511, 54))
        groups.insert(0, [blocks[0]])

    def extract(index):
        if case == "failed":
            raise ValueError("unavailable line data")
        return groups

    doc = SimpleNamespace(extract_text_line_groups=extract)
    assert dispatcher._separate_paired_pdf_columns(doc, 0, blocks, 595) is blocks


def test_column_image_read_failure_does_not_discard_numbered_regions(monkeypatch):
    from academy.domain.tools.question_splitter import QuestionRegion

    def unavailable(*args):
        raise dispatcher.cv2.error("decode failed")

    monkeypatch.setattr(dispatcher.cv2, "imread", unavailable)
    original = [(34, 50, 200, 220), (315, 50, 490, 220)]
    regions = [QuestionRegion(n, box, 0) for n, box in enumerate(original, 1)]
    dispatcher._extend_clipped_column_edges("unavailable", regions, page_width=595, page_height=842)
    assert [region.display_bbox for region in regions] == original
