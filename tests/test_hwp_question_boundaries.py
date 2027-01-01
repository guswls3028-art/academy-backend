"""Exercise the source format boundaries with synthetic documents only."""
import struct
from xml.etree import ElementTree

import pytest

from academy.adapters.tools import hwp_endnote_images as h


def para(value, level=1):
    return 67, level, value.encode("utf-16le")


def mark(number):
    return 71, 1, b"  ne" + struct.pack("<I", number)


def test_endnote_host_precedes_control_and_note_descendants_are_excluded():
    note = b"\x11\x00  ne" + bytes(8) + b"\x11\x00"
    records = [
        para("Header"),
        (67, 1, note + para("First stem")[2]),
        (68, 1, struct.pack("<II", 8, 1)),
        mark(1), para("First solution", 4), para("Choice 1"),
        (67, 1, para("Second stem")[2] + note),
        mark(2), para("Second solution", 4), para("Choice 2"),
        para("* 확인사항"), para("답안지의 해당란을 확인하시오."),
        para("기말 모의고사 3회차 정답과 해설"), para("Key"),
        (85, 3, bytes(71) + struct.pack("<H", 3)),
    ]
    first, second = h._collect_hwp_question_contents(iter(records), styles={1: 2})
    assert first.paragraphs == ("\ufff62First stem", "Choice 1")
    assert second.paragraphs == ("Second stem", "Choice 2")
    assert not second.picture_refs
    notes = h._collect_endnote_contents(records)
    assert [entry.paragraphs for entry in notes] == [("First solution",), ("Second solution",)]


def test_unmarked_paragraph_and_standalone_checklist_are_not_boundaries():
    first, second = h._collect_hwp_question_contents([
        mark(1), para("Explanation", 4), para("Real last choice"),
        mark(2), para("Second solution", 4), para("※ 확인 사항"),
        para("정답 및 해설을 확인하시오."), para("Last choice"),
    ])
    assert first.paragraphs == ("Real last choice",)
    assert second.paragraphs == ("※ 확인 사항", "정답 및 해설을 확인하시오.", "Last choice")


def test_table_rows_preserve_label_value_pairs_and_reset_paragraph_style():
    def cell(col, row):
        return 72, 2, bytes(8) + struct.pack("<HH", col, row) + bytes(20)

    [entry] = h._collect_hwp_question_contents([
        mark(1), para("Before"), (77, 2, b""), cell(0, 0), para("Name", 4),
        (68, 4, struct.pack("<II", 0, 1)), cell(1, 0), para("Value", 4),
        cell(0, 1), para("One", 4), cell(1, 1), para("Two", 4), para("Three", 4),
        para("After"),
    ], styles={1: 2})
    assert entry.paragraphs == ("Before", "\ufff62Name\ufff60 | Value", "One | Two Three", "After")


def test_underlined_spaces_survive_text_normalization():
    text, _ = h._decode_hwp_paragraph_template(para("A    B    C")[2], [(1, 4), (5, 0)])
    assert text == "A\ufff64    \ufff60B C"


@pytest.mark.parametrize(("width", "choice", "page_break", "keep"), [
    (500, "⑤", 1, False), (200, "⑤", 1, True), (500, "④", 1, True), (500, "⑤", 0, True),
])
def test_hwpx_answer_appendix_never_swallows_inline_illustrations(width, choice, page_break, keep):
    root = ElementTree.fromstring(f"""
        <s><pagePr width="500" height="600"/>
        <p><endNote number="1"/><t>Read the chart</t></p>
        <p><t>① A ② B ③ C ④ D {choice} E</t></p>
        <p pageBreak="{page_break}"><pic><sz width="{width}" height="600"/>
        <pos vertRelTo="PAPER" horzRelTo="PAPER" treatAsChar="0"/>
        <img binaryItemIDRef="sheet"/></pic></p>
        <p pageBreak="1"><t>DAY 2 | 정답과 해설 | 39문항</t></p>
        <p><t>Key</t><pic><img binaryItemIDRef="answer"/></pic></p></s>""")
    [entry] = h._collect_hwpx_question_contents([root])
    assert entry.paragraphs[:2] == ("Read the chart", f"① A ② B ③ C ④ D {choice} E")
    assert entry.picture_refs == (("sheet",) if keep else ())
    assert len(entry.paragraphs) == 2 + int(keep)


def test_checklist_inside_last_problem_does_not_truncate_choices():
    [entry] = h._collect_hwp_question_contents([
        mark(1), para("다음 확인 사항을 읽고 답하시오."), para("※ 확인 사항"),
        para("답안지를 확인하시오."), para("① A ② B ③ C ④ D ⑤ E"), para("정답과 해설"),
    ])
    assert entry.paragraphs[-1].endswith("⑤ E")


@pytest.mark.parametrize("ending", ["", "\r", "\n"])
def test_unclosed_underlined_blank_at_end_of_paragraph(ending):
    text, _ = h._decode_hwp_paragraph_template(para("Fill:       " + ending)[2], [(5, 4)])
    assert text == "Fill:\ufff64       \ufff60"
