"""Regression cases for layouts which previously produced silent missing content."""
from pathlib import Path

import cv2
import fitz
import numpy as np
import pytest

from academy.adapters.ai.detection import segment_dispatcher as ds
from academy.adapters.ai.detection.pdf_layout_recovery import recover_printed_rows
from academy.adapters.tools.pymupdf_renderer import TextBlock
from academy.application.use_cases.ai.pipelines import matchup_pipeline as matchup
from academy.application.use_cases.ai.pipelines import pdf_question_pipeline as exam

FONT = Path("apps/domains/assets/omr/renderer/fonts/NotoSansKR-Regular.ttf")


def _text(page, x, y, text):
    page.insert_text((x, y), text, fontname="noto", fontfile=str(FONT), fontsize=11)


@pytest.fixture
def split(tmp_path):
    ds.begin_pdf_seg_scope()

    def run(doc):
        path = str(tmp_path / "test.pdf")
        doc.save(path)
        doc.close()
        return ds.segment_questions_multipage(path)["pages"]

    try:
        yield run
    finally:
        ds.cleanup_registered_pdf_seg_tmp_dirs()


@pytest.mark.parametrize("label", ["[{}]", "({})", "문제 {}.", "Q{}.", "{}번", "{}", "boxed", "circled"])
@pytest.mark.parametrize("rows", [True, False])
def test_number_formats_keep_separate_columns(split, label, rows):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    entries = []
    for col, x in enumerate((33, 306)):
        for row, y in enumerate((76, 394)):
            n = col * 2 + row + 1
            if label == "boxed":
                page.draw_rect(fitz.Rect(x - 4, y - 14, x + 18, y + 5))
                entries.extend([(x, y, f"{n:02}"), (x + 25, y, "다음 중 옳은 것은?")])
            else:
                prefix = "①②③④"[n - 1] if label == "circled" else label.format(n)
                entries.append((x, y, f"{prefix} 다음 중 옳은 것은?"))
            entries.extend([(x, y + 21, f"x + 3 = {n + 5}"), (x, y + 135, "① 1  ② 2  ③ 3  ④ 4  ⑤ 5")])
    for entry in sorted(entries, key=lambda item: item[1] if rows else 0):
        _text(page, *entry)
    result = split(doc)[0]
    assert result["numbers"] == [1, 2, 3, 4]
    assert not result["quality_flags"]
    for n, (x, y, w, h) in zip(result["numbers"], result["boxes"]):
        assert (x + w < 306 / .36) if n <= 2 else (x > 265 / .36)
        assert h > 135 / .36 and y + h <= 842 / .36


@pytest.mark.parametrize("cols", [(33, 255), (33, 215, 397)])
def test_independent_grid_columns(split, cols):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    for row, y in enumerate((76, 394)):
        for col, x in enumerate(cols):
            _text(page, x, y, f"{col * 2 + row + 1}. 다음 중 옳은 것은?")
            page.draw_rect(fitz.Rect(x + 5, y + 30, x + 150, y + 108))
        for x in cols:
            _text(page, x, y + 135, "① 1  ② 2  ③ 3  ④ 4  ⑤ 5")
    result = split(doc)[0]
    assert result["numbers"] == list(range(1, len(cols) * 2 + 1))
    for i, (left, top, w, h) in enumerate(result["boxes"]):
        owner = cols[i // 2]
        assert left * .36 <= owner and (left + w) * .36 >= owner + 150
        assert all(x == owner or not left <= x / .36 <= left + w for x in cols)
    assert not result["quality_flags"]


@pytest.mark.parametrize("prefixes", [("1.", "①", "②"), ("", "①", "②"), ("1.", "(1)", "(2)")])
def test_do_not_promote_choice_text_or_subquestions(prefixes):
    blocks = [TextBlock(f"{prefix} Is this correct?", 32, y, 248, y + 15)
              for prefix, y in zip(prefixes, (60, 140, 220))]
    assert recover_printed_rows(None, 0, blocks, 595) is blocks


@pytest.mark.parametrize("pages", [2, 3, 4, 5])
def test_restarted_packet_keeps_every_crop(split, pages):
    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page(width=595, height=842)
        _text(page, 33, 34, f"제{i + 1}부")
        for n in (1, 2):
            _text(page, 33, n * 230, f"{n}. 다음 중 옳은 것은?")
            _text(page, 33, n * 230 + 90, "① 1    ② 2    ③ 3")
    result = split(doc)
    assert [p["numbers"] for p in result] == [[1, 2]] * pages
    questions = exam._build_question_list(result, {})
    assert [q["meta"]["original_number"] for q in questions] == [1, 2] * pages
    assert len(set(q["number"] for q in questions)) == pages * 2
    assert len(matchup._boxes_to_questions(result)) == pages * 2


def test_late_restart_remains_distinct_after_removing_stray_diagram_numbers():
    from academy.domain.tools.question_splitter import QuestionRegion, validate_anchors_across_pages

    sections = [[i, i + 1] for i in range(1, 41, 2)] + [[1, 2], [3, 4], [5, 6], [7, 8], [1, 2, 3, 9]]
    regions = [[QuestionRegion(n, (0, i * 150, 300, i * 150 + 120), p)
                for i, n in enumerate(numbers)] for p, numbers in enumerate(sections)]
    kept = validate_anchors_across_pages(regions)
    assert [r.number for r in kept[-1]] == [9]
    pages = [{"page_index": i, "image_path": "local", "numbers": [r.number for r in group],
              "bbox_meta": [{"semantic_flags": list(r.semantic_flags)} for r in group],
              "boxes": [(0, j * 150, 300, 120) for j in range(len(group))]} for i, group in enumerate(kept)]
    items = matchup._boxes_to_questions(pages)
    assert [q["number"] for q in items] == list(range(1, 50))
    assert [q["local_number"] for q in items[-9:]] == list(range(1, 10))


@pytest.mark.parametrize("angle", [-4, 0, 4])
def test_skewed_flat_scan_preserves_stems_and_reading_order(split, angle):
    # An off-centre first row of text crosses the midpoint at +4 degrees.
    scan = np.full((1684, 1190, 3), 255, dtype=np.uint8)
    matrix = cv2.getRotationMatrix2D((595, 842), angle, 1)
    corners = []
    for x in (66, 611):
        for y in (152, 788):
            cv2.putText(scan, "3. Find the answer", (x, y), cv2.FONT_HERSHEY_SIMPLEX, .65, (0, 0, 0), 2)
            cv2.putText(scan, "x + 3 = 7", (x, y + 40), cv2.FONT_HERSHEY_SIMPLEX, .65, (0, 0, 0), 2)
            cv2.rectangle(scan, (x + 10, y + 74), (x + 456, y + 202), (0, 0, 0), 2)
            cv2.line(scan, (x + 20, y + 84), (x + 446, y + 192), (0, 0, 0), 2)
            cv2.putText(scan, "A. 1   B. 2   C. 3   D. 4", (x, y + 270), cv2.FONT_HERSHEY_SIMPLEX, .65, (0, 0, 0), 2)
            corners.append(np.array([[x, y - 13, 1], [x + 456, y + 202, 1], [x, y + 270, 1]]) @ matrix.T)
    scan = cv2.warpAffine(scan, matrix, (1190, 1684), borderValue=(255, 255, 255))
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_image(page.rect, stream=cv2.imencode(".png", scan)[1].tobytes())
    result = split(doc)[0]
    assert len(result["boxes"]) == 4
    for (x, y, w, h), points in zip(result["boxes"], corners):
        assert all(x * .72 <= a <= (x + w) * .72 and y * .72 <= b <= (y + h) * .72 for a, b in points)


def test_short_sections_do_not_disappear_or_reuse_ids():
    from academy.domain.tools.question_splitter import QuestionRegion, validate_anchors_across_pages

    regions = [[QuestionRegion(n, (0, i * 150, 300, i * 150 + 120), p)
                for i, n in enumerate(numbers)]
               for p, numbers in enumerate(([1, 2], [3, 4], [1, 2], [3, 4]))]
    kept = validate_anchors_across_pages(regions)
    pages = [{"page_index": i, "image_path": "local", "numbers": [r.number for r in group],
              "boxes": [(0, j * 150, 300, 120) for j in range(len(group))]} for i, group in enumerate(kept)]
    assert [q["number"] for q in matchup._boxes_to_questions(pages)] == list(range(1, 9))


@pytest.mark.parametrize("restart", [False, True])
def test_shared_header_is_copied_only_across_consecutive_questions(split, restart):
    doc = fitz.open()
    for i in range(2):
        page = doc.new_page(width=595, height=842)
        if not i:
            _text(page, 30, 52, "[1~3] 다음 글을 읽고 물음에 답하시오.")
            _text(page, 30, 78, "The birds fly home in spring.")
        for j, y in enumerate((164, 488)):
            n = j + 1 + (0 if restart else i * 2)
            _text(page, 33, y, f"{n}. 다음 중 옳은 것은?")
            _text(page, 33, y + 72, "① 1   ② 2   ③ 3   ④ 4   ⑤ 5")
    pages = split(doc)
    assert pages[0]["related_crops"][1][0]["before"]
    if restart:
        assert not pages[1].get("related_crops")
    else:
        extras = pages[1]["related_crops"]
        assert extras[0][0]["source"] == pages[0]["image_path"]
        assert not extras[1]


@pytest.mark.parametrize("across, split_choices", [(True, False), (True, True), (False, False)])
def test_encoded_crop_keeps_shared_text_or_continued_choices(split, monkeypatch, across, split_choices):
    import apps.infrastructure.storage.r2 as r2

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    if not across:
        _text(page, 30, 52, "[1~2] 다음 글을 읽고 물음에 답하시오.")
        _text(page, 30, 70, "The tree outside our window is tall.")
        _text(page, 30, 88, "It grows a little more each spring.")
    for n, y in enumerate((160, 662 if across else 478), start=1):
        _text(page, 33, y, f"{n}. 다음 중 옳은 것은?")
        _text(page, 37, y + 21, "x + 3 = 7")
        page.draw_rect(fitz.Rect(38, y + 37, 254, y + 101))
        if not across or n != 2:
            _text(page, 37, y + 135, "① 1  ② 2  ③ 3  ④ 4  ⑤ 5")
        elif split_choices:
            _text(page, 37, y + 135, "① 15   ② 25   ③ 35")
    if across:
        page = doc.new_page(width=595, height=842)
        _text(page, 33, 50, "④ 45   ⑤ 55" if split_choices else "① 15    ② 25    ③ 35    ④ 45    ⑤ 55")
        for n, y in enumerate((160, 460), start=3):
            _text(page, 33, y, f"{n}. 다음 중 옳은 것은?")
            _text(page, 37, y + 135, "① 1   ② 2   ③ 3   ④ 4   ⑤ 5")
    pages = split(doc)
    extra = pages[0]["related_crops"][1][0]
    assert extra["before"] == (not across)
    assert extra["source"] == pages[int(across)]["image_path"]
    assert ("continued_choices" in (pages[0]["quality_flags"] or [[], []])[1]) == across
    # Compare the actual upload bytes to independent source-pixel rectangles.
    uploads = []

    def capture(*, fileobj, **kwargs):
        uploads.append(cv2.imdecode(np.frombuffer(fileobj.read(), np.uint8), cv2.IMREAD_COLOR))

    monkeypatch.setattr(r2, "upload_fileobj_to_r2_storage", capture)
    exam._crop_and_upload_question_images(
        questions=exam._build_question_list(pages, {}), pages=pages, tenant_id="17", exam_id=12, job_id="qa",
    )
    second = uploads[1]
    x, y, w, h = pages[0]["boxes"][1]
    assert second.shape[0] > h + 12
    assert y + h >= (763 if across else 579) / .36
    x0, y0, x1, y1 = extra["bounds"]
    assert y0 < (43 if across else 45) / .36 and y1 >= (50 if across else 88) / .36
    assert y1 < 150 / .36
    source = cv2.imread(extra["source"])[y0:y1, x0:x1]
    start = h + 12 if across else 0
    assert np.array_equal(second[start:start + source.shape[0], :source.shape[1]], source)
    uploads.clear()
    monkeypatch.setenv("MATCHUP_OVER_CROP_PADDING", "1")
    question = matchup._boxes_to_questions(pages)[1]
    matchup._upload_cropped_images([question], "17", "12", "qa-forms")
    try:
        assert np.array_equal(uploads[0], second)
    finally:
        Path(question["cropped_image_path"]).unlink()


def test_blank_scan_gutter_does_not_bind_choices_to_the_next_problem():
    from academy.adapters.ai.detection.segment_opencv import _respect_scan_gutters

    strip = np.zeros((2300, 800), np.uint8)
    for top in (200, 1080):
        strip[top:top + 300, 30:320] = 255
        strip[top + 375:top + 410, 30:500] = 255
    regions = [(200, 500), (575, 1110), (1110, 1490)]
    result = _respect_scan_gutters(strip, regions)
    assert len(result) == 2 and result[0][1] >= 610 and result[1][0] <= 1080
    assert result[0][1] < 700 < result[1][0]
    assert _respect_scan_gutters(strip, result) == result
    q = exam._build_question_list([{"page_index": 0, "boxes": [(10, 20, 50, 50)]}], {})[0]
    assert q["quality_flags"] == ["number_unverified"]
