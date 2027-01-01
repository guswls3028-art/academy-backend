"""Synthetic native PDF to rendered teacher crops. No source documents or storage required."""
from pathlib import Path

import fitz
import pytest

from academy.adapters.ai.detection.teacher_pdf_regions import detect_teacher_pdf


FONT = str(Path("apps/domains/assets/omr/renderer/fonts/NotoSansKR-Regular.ttf"))


def _text(page, x, y, text, *, white=False, size=9):
    page.insert_text((x, y), text, fontname="noto", fontfile=FONT, fontsize=size,
                     color=(1, 1, 1) if white else (0, 0, 0))


def _sheet(doc):
    return doc.new_page(width=595, height=842)


def _read(doc, tmp_path):
    path = tmp_path / "teacher.pdf"
    doc.save(path)
    doc.close()
    return detect_teacher_pdf(str(path))


def _key(page, choices="③②①"):
    _text(page, 40, 40, "시험 정답 및 해설")
    for n, choice in enumerate(choices, 1):
        _text(page, n * 50, 75, str(n))
        _text(page, n * 50 + 22, 75, choice)


def _tab(page, x, y, number, label):
    page.draw_rect((x - 4, y - 11, x + 15, y + 3), fill=(0, .3, .4))
    _text(page, x, y, f"{number:02}", white=True)
    _text(page, x + 20, y, label)


def test_integrated_exam_keeps_the_leading_column_of_the_next_sheet(tmp_path):
    doc = fitz.open()
    _text(_sheet(doc), 45, 120, "1. A question about the passage.")
    page = _sheet(doc)
    _key(page)
    _text(page, 40, 160, "1) ③ [Sample A]")
    _text(page, 40, 190, "First explanation.")
    _text(page, 310, 60, "2) ② [Sample B]")
    _text(page, 310, 100, "Second explanation.")
    _text(page, 310, 750, "Continue on the left.")
    page = _sheet(doc)
    _text(page, 40, 55, "Remainder of B.")
    page.draw_rect((40, 72, 256, 160), width=1)
    _text(page, 310, 60, "3) ① [Sample C]")
    _text(page, 310, 100, "Third explanation.")
    _text(page, 230, 822, "Page 3 / 3")
    one, two, three = _read(doc, tmp_path)
    assert [e["answer"] for e in (one, two, three)] == ["3", "2", "1"]
    assert all(e["day"] is None and e["section"] == 1 and e["_start_page"] == 1 for e in (one, two, three))
    assert one["_regions"][0][2] > 80  # omit the independent summary table
    assert two["page_index"] == 1 and [r[0] for r in two["_regions"]] == [1, 2]
    assert two["_regions"][0][1] > 297 and two["_regions"][1][3] < 297
    assert 160 < two["_regions"][1][4] < 200  # keep the complete diagram below the text
    assert "Remainder" in two["text"] and "Third" not in two["text"]
    assert "Remainder" not in three["text"] and "Page" not in three["text"]


def test_answer_sheet_without_a_second_anchor_keeps_both_columns(tmp_path):
    doc = fitz.open()
    page = _sheet(doc)
    _key(page, "①⑤")
    _text(page, 40, 140, "1) ① [Example]")
    _text(page, 40, 750, "Left column.")
    _text(page, 305, 60, "Right continuation.")
    _text(page, 305, 85, "2) Example of an embedded step.")
    page = _sheet(doc)
    _text(page, 40, 60, "2) ⑤ [Example]")
    _text(page, 40, 85, "Next solution.")
    diagram = fitz.Pixmap(fitz.csRGB, (0, 0, 60, 40), False)
    diagram.clear_with(70)
    page.insert_image((40, 120, 160, 200), pixmap=diagram)
    first, second = _read(doc, tmp_path)
    assert len(first["_regions"]) == 2 and len(second["_regions"]) == 1
    assert "Right continuation" in first["text"] and "Next solution" not in first["text"]
    assert second["_regions"][0][4] >= 200


def test_two_column_workbook_excludes_side_folio_and_restarts_by_day(tmp_path):
    doc = fitz.open()
    for day in (2, 3):
        page = _sheet(doc)
        _text(page, 40, 30, f"DAY {day:02}")
        _text(page, 105, 50, "정답 해설")
        _text(page, 579, 185, "9")
        _text(page, 235, 816, "Page 1")
        for n, x, y in ((1, 46, 115), (2, 46, 475), (3, 312, 92)):
            _tab(page, x, y, n, "정답 ④")
            _text(page, x, y + 30, f"Discussion {n}.")
            page.draw_line((x, y + 32), (x + 90, y + 32))
    entries = _read(doc, tmp_path)
    assert [(e["day"], e["question_number"]) for e in entries] == [(d, n) for d in (2, 3) for n in (1, 2, 3)]
    for item in entries:
        assert item["answer"] == "4" and item["section"] == 1
        assert item["text"].count("Discussion") == 1
        assert "Page" not in item["text"] and "DAY" not in item["text"]
        assert len(item["_regions"]) == 1
        _, left, top, right, bottom = item["_regions"][0]
        assert 60 < top < bottom < 800 and 30 < left < right < 560
        assert bottom - top > 44  # retain both the tab and the underline


def test_three_column_vocabulary_restarts_by_section_and_has_no_choice_answer(tmp_path):
    doc = fitz.open()
    _text(_sheet(doc), 45, 30, "DAY 04")
    _text(_sheet(doc), 401, 130, "[주간지 · 해설]", size=15)
    page = _sheet(doc)
    _text(page, 40, 30, "DAY 01")
    _text(page, 105, 50, "정답 해설")
    for x, y, n in ((46, 130, 1), (220, 120, 2), (220, 405, 1), (394, 120, 2)):
        _tab(page, x, y, n, f"{n + 6}강")
        _text(page, x, y + 22, "1) A worked step.")
    _text(page, 216, 372, "2. Second block")
    entries = _read(doc, tmp_path)
    assert [(e["section"], e["question_number"]) for e in entries] == [(1, 1), (1, 2), (2, 1), (2, 2)]
    assert all(e["day"] == 1 and e["answer"] == "" and e["_start_page"] == 1 for e in entries)
    assert all("Second block" not in e["text"] and e["text"].count("worked") == 1 for e in entries)


@pytest.mark.parametrize("second", ["1) ② [Duplicate]", "3) ② [Missing]", "2) ③ [Conflicting]"])
def test_ambiguous_or_conflicting_printed_key_is_not_guessed(tmp_path, second):
    doc = fitz.open()
    page = _sheet(doc)
    _key(page, "①②")
    _text(page, 40, 140, "1) ① [Example]")
    _text(page, 40, 165, "First.")
    _text(page, 305, 60, second)
    _text(page, 305, 85, "Another.")
    assert _read(doc, tmp_path) == []


def test_ordinary_question_or_unstructured_sheet_uses_legacy_detection(tmp_path):
    doc = fitz.open()
    page = _sheet(doc)
    _text(page, 40, 140, "1) ① [A distractor, not a solution.]")
    _text(page, 40, 170, "2) ② [Another option.]")
    _text(page, 40, 220, "3. Choose an answer.")
    assert _read(doc, tmp_path) == []


def test_isolated_answer_labels_without_a_body_are_not_solution_images(tmp_path):
    doc = fitz.open()
    page = _sheet(doc)
    _text(page, 40, 30, "DAY 01")
    _text(page, 105, 50, "정답 해설")
    _tab(page, 46, 115, 1, "정답 ④")
    _tab(page, 312, 115, 2, "정답 ①")
    assert _read(doc, tmp_path) == []


def test_last_solution_can_continue_onto_page_without_a_heading(tmp_path):
    doc = fitz.open()
    p = _sheet(doc)
    _key(p, "①②")
    _text(p, 40, 160, "1) ① [First]")
    _text(p, 40, 185, "Full explanation.")
    _text(p, 310, 156, "2) ② [Second]")
    _text(p, 310, 755, "More on next page.")
    p = _sheet(doc)
    _text(p, 40, 62, "Final paragraph without its own number.")
    _text(p, 30, 824, "Page footer")
    first, second = _read(doc, tmp_path)
    assert [part[0] for part in second["_regions"]] == [0, 1]
    assert "Final paragraph" in second["text"] and "footer" not in second["text"]
    assert "Final paragraph" not in first["text"]


def test_workbook_choice_below_reference_keeps_section_geometry(tmp_path):
    doc = fitz.open()
    page = _sheet(doc)
    _text(page, 40, 30, "DAY 02")
    _text(page, 105, 50, "정답 해설")
    for x, y, n, body in (
        (46, 130, 1, "Work through the sentence."),
        (220, 120, 2, "정답 ①②"),
        (220, 405, 1, "정답 ③"),
        (394, 120, 2, "정답 ⑤"),
    ):
        _tab(page, x, y, n, f"{n + 6}강")
        _text(page, x - 4, y + 17, body)
        _text(page, x, y + 38, "정답 ④" if y == 130 else "Explanation.")
    entries = _read(doc, tmp_path)
    assert [(e["section"], e["question_number"], e["answer"]) for e in entries] == [
        (1, 1, ""), (1, 2, ""), (2, 1, "3"), (2, 2, "5"),
    ]
    assert entries[2]["_regions"][0][3] < 380
