from __future__ import annotations

import json
from unittest.mock import Mock, patch

import pytest

from apps.shared.contracts.ai_job import AIJob
from academy.application.use_cases.ai.pipelines.pdf_question_pipeline import (
    _build_question_list,
    _check_choice_summary,
    _extract_numbered_support_entries,
    _extract_explanations,
    _find_academy_review_cover_pages,
    _find_embedded_choice_key,
    _extract_labelled_choice_explanations,
    _find_solution_tail_start,
    _recover_missing_first_question_from_native_anchors,
    run_pdf_question_pipeline,
)


def _page(page_index: int, number: int | None, bbox: tuple[int, int, int, int]):
    return {
        "page_index": page_index,
        "image_path": f"page-{page_index}.png",
        "boxes": [bbox],
        "numbers": [number],
        "has_embedded_text": True,
        "paper_type": "clean_pdf_dual",
    }


def test_embedded_key_pages_end_before_next_paper_even_when_numbers_do_not_match():
    pages = [{"page_index": 0, "numbers": [1, 2]}]
    texts = {0: "1. 첫 문제\n2. 둘째 문제", 1: "빠른 정답 (2회)\n1. [답] ①\n첫 해설",
             2: "둘째 줄\n2. [답] ④\n두 번째 해설"}
    key_pages, answers = _find_embedded_choice_key(texts, pages)
    assert key_pages == {1, 2}
    assert [entry["answer"] for entry in answers] == ["1", "4"]
    assert _check_choice_summary(answers, "번호1\n2\n정답①\n③") == answers[:1]
    explanations = _extract_labelled_choice_explanations(
        {idx: [{"text": text}] for idx, text in texts.items()}, answers,
    )
    assert explanations[0]["text"] == "첫 해설\n둘째 줄"
    assert explanations[0]["continues_on_next_page"]
    assert _find_embedded_choice_key({**texts, 2: "1. [보기] 새 시험"}, pages)[0] == {1}
    assert _find_embedded_choice_key({**texts, 3: "1. 다음 문제"}, pages)[0] == {1, 2}
    longer = {**texts, 3: "3. [답] ③\n4. [답] ④"}
    assert _find_embedded_choice_key({**longer, 4: "1. 다음 문제"}, pages)[0] == {1, 2, 3}
    assert _find_embedded_choice_key({0: texts[1]}, pages) == (set(), [])


@pytest.mark.parametrize("prefix,continued", [
    ("선생님 풀이", ""),
    ("선생님 풀이\n나머지 계산", "나머지 계산"),
    ("선생님 풀이와 비교한다.", "선생님 풀이와 비교한다."),
])
def test_following_solution_page_header_is_not_a_continuation(prefix, continued):
    explanations = _extract_labelled_choice_explanations(
        {1: [{"text": "8. [답] ③\n여덟째 풀이"}], 2: [{"text": f"{prefix}\n9. [답] ④\n아홉째 풀이"}]},
        [{"page_index": 1}, {"page_index": 2}],
    )
    assert explanations[0]["text"] == f"여덟째 풀이\n{continued}".strip()
    assert bool(explanations[0].get("continues_on_next_page")) == bool(continued)
    assert explanations[1]["text"] == "아홉째 풀이"


@pytest.mark.parametrize("role", ["answer", "explanation"])
def test_support_entries_keep_repeated_numbers_for_pairing_review(role):
    entries = _extract_numbered_support_entries(
        {0: "1. ①\n2. ②", 1: "1. ③\n2. ④"}, source_role=role,
    )
    assert [(e["question_number"], e["page_index"]) for e in entries] == [
        (1, 0), (2, 0), (1, 1), (2, 1),
    ]


@pytest.mark.parametrize("layout", ["two_columns", "single_column", "marked_divider"])
@pytest.mark.parametrize("engine", ["opencv", "auto", "ocr"])
def test_raster_exam_proposals_keep_stems_charts_and_choices_in_printed_order(tmp_path, monkeypatch, layout, engine):
    import fitz
    from PIL import Image

    from academy.adapters.ai.detection import segment_dispatcher
    from academy.adapters.ai.detection.segment_opencv import segment_exam_raster_gutters

    source = tmp_path / "exam.jpg"
    columns = 1 if layout == "single_column" else 2
    with fitz.open() as document:
        page = document.new_page(width=595, height=842)
        colors = [(0.9, 0.1, 0.1), (0.1, 0.1, 0.9), (0.1, 0.6, 0.1), (0.6, 0.1, 0.6)]
        for col in range(columns):
            for row in range(2):
                index = col * 2 + row
                x, y = (32, 320)[col], (115, 485)[row]
                page.insert_text((x, y), f"{index + 1}. Compute the total.", fontsize=13)
                page.insert_text((x, y + 34), "Compare the plotted values.", fontsize=11)
                chart_width = 180 if columns == 2 else 410
                page.draw_rect(
                    fitz.Rect(x + 20, y + 55, x + 20 + chart_width, y + 94),
                    color=colors[index], fill=colors[index],
                )
                page.insert_text((x, y + 123), "(1) 7  (2) 11  (3) 18  (4) 23", fontsize=12)
        if layout == "marked_divider":
            page.draw_line((235, 380), (355, 380), color=(0.5, 0.5, 0.5), width=3)
        page.get_pixmap(matrix=fitz.Matrix(2, 2)).pil_save(source, format="JPEG", quality=85)
    bad_ocr_boxes = [(0, 194, 1190, 328), *([(0, 522, 1190, 1162)] * 3)]
    plausible_ocr_boxes = [(61, 200, 605, 340), (61, 940, 605, 340)]
    ocr_boxes = bad_ocr_boxes if layout == "two_columns" else plausible_ocr_boxes
    ocr = Mock(return_value=ocr_boxes)
    monkeypatch.setattr(segment_dispatcher, "is_ocr_available", lambda: True)
    monkeypatch.setattr(segment_dispatcher, "segment_questions_ocr", ocr)
    monkeypatch.setenv("QUESTION_SEGMENTATION_ENGINE", engine)
    if engine == "ocr":
        result = segment_dispatcher.segment_questions_multipage(str(source), prefer_exam_raster=True)
        assert result["pages"][0]["boxes"] == ocr_boxes
        ocr.assert_called_once_with(str(source))
        return
    if layout != "two_columns":
        assert segment_exam_raster_gutters(str(source)) == []
        if engine == "auto":
            result = segment_dispatcher.segment_questions_multipage(str(source), prefer_exam_raster=True)
            assert result["pages"][0]["boxes"] == plausible_ocr_boxes
            ocr.assert_called_once_with(str(source))
            return
        expected = segment_dispatcher.segment_questions_multipage(str(source))
        actual = segment_dispatcher.segment_questions_multipage(str(source), prefer_exam_raster=True)
        assert actual["pages"][0]["boxes"] == expected["pages"][0]["boxes"]
        return
    uploads = {}

    def capture_upload(*, fileobj, key, content_type):
        from io import BytesIO

        assert content_type == "image/png"
        uploads[key] = Image.open(BytesIO(fileobj.read()))

    monkeypatch.setattr("apps.infrastructure.storage.r2.upload_fileobj_to_r2_storage", capture_upload)
    result = run_pdf_question_pipeline(
        job=AIJob.new(type="question_segmentation", payload={}), local_path=str(source),
        payload={"exam_id": "31"}, tenant_id="7", record_progress=lambda *args, **kwargs: None,
    )
    payload = json.loads(json.dumps(result.result))
    assert result.status == "DONE"
    ocr.assert_not_called()
    assert [question["number"] for question in payload["questions"]] == list(range(1, columns * 2 + 1))
    assert len({tuple(question["bbox"]) for question in payload["questions"]}) == 4
    for index, question in enumerate(payload["questions"]):
        x, y, width, height = question["bbox"]
        col, row = divmod(index, 2)
        stem_x, stem_y = (64, 640)[col], (230, 970)[row]
        assert x <= stem_x + 4 < x + width
        assert y <= stem_y - 22 and y + height > stem_y + 246
        if columns == 2:
            if col == 0:
                assert x + width < 600
            else:
                assert x > 600
        with uploads[payload["question_image_keys"][str(question["number"])]] as crop:
            sx, sy = stem_x + 100 - x, stem_y + 150 - y
            actual = crop.getpixel((sx, sy))
            assert actual == pytest.approx(tuple(255 * c for c in colors[index]), abs=12)


def test_short_dated_academy_review_cover_is_filtered_after_segmentation():
    pages = [
        _page(0, 1, (10, 20, 100, 200)),
        _page(1, 1, (10, 20, 100, 300)),
    ]
    cover_text = "1/8(목) 고1 Hyper\n공통수학2 Remake\n복습 Test\n1. 평면좌표"
    problem_text = cover_text + (" 다음 조건을 만족시키는 좌표를 구하시오." * 20)

    assert _find_academy_review_cover_pages(
        {0: cover_text, 1: problem_text},
        pages,
    ) == {0}


def test_solution_tail_requires_an_earlier_problem_page():
    pages = [
        {**_page(0, None, (0, 0, 0, 0)), "boxes": []},
        _page(1, 1, (10, 20, 100, 200)),
    ]

    assert _find_solution_tail_start({0: "정답 및 해설", 1: "1. 문제"}, pages) is None
    assert _find_solution_tail_start({0: "표지", 1: "정답 및 해설"}, pages) is None

    pages.append(_page(2, 1, (10, 20, 100, 300)))
    assert (
        _find_solution_tail_start(
            {2: "2. 다음 정답 및 해설을 참고하여 물음에 답하시오."},
            pages,
        )
        is None
    )
    assert _find_solution_tail_start({2: "정 답 및 해 설\n1. 풀이"}, pages) == 2


def test_question_list_uses_dispatcher_bbox_and_skips_solution_tail():
    pages = [
        _page(0, 1, (10, 20, 100, 260)),
        _page(1, 2, (10, 20, 100, 420)),
        _page(2, 1, (10, 20, 100, 500)),
    ]

    questions = _build_question_list(
        pages,
        {},
        excluded_page_indexes={2},
    )

    assert [question["number"] for question in questions] == [1, 2]
    assert [question["bbox"] for question in questions] == [
        (10, 20, 100, 260),
        (10, 20, 100, 420),
    ]
    assert [question["meta"]["original_number"] for question in questions] == [1, 2]


def test_missing_first_question_is_recovered_from_aligned_native_pdf_anchors():
    q2_bbox = (108, 1066, 711, 470)
    questions = [
        {
            "number": 2,
            "bbox": q2_bbox,
            "page_index": 2,
            "text": None,
            "meta": {"original_number": 2},
        },
        {
            "number": 3,
            "bbox": (828, 287, 715, 387),
            "page_index": 2,
            "text": None,
            "meta": {"original_number": 3},
        },
    ]
    text_blocks = {
        2: [
            {"text": "1.", "x0": 46.2, "y0": 105.46, "x1": 54.3, "y1": 114.7},
            {"text": "2.", "x0": 46.2, "y0": 386.02, "x1": 54.3, "y1": 395.3},
        ]
    }

    _recover_missing_first_question_from_native_anchors(questions, text_blocks)

    assert [question["number"] for question in questions] == [1, 2, 3]
    assert questions[0]["bbox"] == (108, 291, 711, 775)
    assert questions[0]["meta"] == {
        "original_number": 1,
        "recovered_from_native_pdf_anchor": True,
    }


def test_missing_first_question_is_not_guessed_across_columns():
    questions = [
        {
            "number": 2,
            "bbox": (108, 1066, 711, 470),
            "page_index": 2,
            "text": None,
            "meta": {"original_number": 2},
        },
        {
            "number": 3,
            "bbox": (828, 287, 715, 387),
            "page_index": 2,
            "text": None,
            "meta": {"original_number": 3},
        },
    ]
    text_blocks = {
        2: [
            {"text": "1.", "x0": 305.3, "y0": 105.46, "x1": 313.4, "y1": 114.7},
            {"text": "2.", "x0": 46.2, "y0": 386.02, "x1": 54.3, "y1": 395.3},
        ]
    }

    _recover_missing_first_question_from_native_anchors(questions, text_blocks)

    assert [question["number"] for question in questions] == [2, 3]


def test_explanations_continue_across_tail_pages_without_repeated_heading():
    explanations = _extract_explanations(
        {
            3: "정답 및 해설\n1. 첫 풀이\n2. 둘째 풀이",
            4: "3. 셋째 풀이",
        },
        solution_tail_start=3,
    )

    assert [item["question_number"] for item in explanations] == [1, 2, 3]
    assert [item["page_index"] for item in explanations] == [3, 3, 4]


def test_answer_source_extracts_numbered_facts_without_rewriting():
    answers = _extract_numbered_support_entries(
        {0: "정답표\n1. ④\n2. -25\n3. A/C\n4. x=√3/2 풀이: 원본 참조"},
        source_role="answer",
    )

    assert answers == [
        {
            "question_number": 1,
            "answer": "4",
            "source_text": "④",
            "page_index": 0,
            "match_confidence": 1.0,
            "source": "source_file",
        },
        {
            "question_number": 2,
            "answer": "-25",
            "source_text": "-25",
            "page_index": 0,
            "match_confidence": 1.0,
            "source": "source_file",
        },
        {
            "question_number": 3,
            "answer": "A/C",
            "source_text": "A/C",
            "page_index": 0,
            "match_confidence": 1.0,
            "source": "source_file",
        },
        {
            "question_number": 4,
            "answer": "x=√3/2",
            "source_text": "x=√3/2 풀이: 원본 참조",
            "page_index": 0,
            "match_confidence": 1.0,
            "source": "source_file",
        },
    ]


def test_answer_source_accepts_common_korean_and_bare_line_markers():
    answers = _extract_numbered_support_entries(
        {0: "정답표\n1번 ②\n2 A\n3번: x=7"},
        source_role="answer",
    )

    assert [item["question_number"] for item in answers] == [1, 2, 3]
    assert [item["answer"] for item in answers] == ["2", "A", "x=7"]


def test_explanation_source_preserves_teacher_text_for_review():
    explanations = _extract_numbered_support_entries(
        {
            0: (
                "1. 교사가 쓴 식 x²+2x+1=(x+1)²을 그대로 사용한다.\n"
                "2. 손글씨 도형은 원본 페이지에서 확인한다."
            )
        },
        source_role="explanation",
    )

    assert [item["question_number"] for item in explanations] == [1, 2]
    assert explanations[0]["text"] == (
        "교사가 쓴 식 x²+2x+1=(x+1)²을 그대로 사용한다."
    )
    assert explanations[1]["text"] == "손글씨 도형은 원본 페이지에서 확인한다."
    assert all(
        item["source_render_mode"] == "source_page_preserved"
        and item["source_attachment_requires_review"] is True
        for item in explanations
    )


@patch(
    "academy.application.use_cases.ai.pipelines.pdf_question_pipeline."
    "_extract_ocr_page_texts",
    return_value={},
)
@patch(
    "academy.application.use_cases.ai.pipelines.pdf_question_pipeline."
    "_extract_pdf_text",
    return_value=({}, {0: "정답\n1. ⑤\n2. 13"}),
)
@patch(
    "academy.application.use_cases.ai.pipelines.pdf_question_pipeline."
    "register_pdf_seg_tmp_dirs",
)
@patch(
    "academy.application.use_cases.ai.pipelines.pdf_question_pipeline."
    "segment_questions_multipage",
    return_value={
        "is_pdf": True,
        "tmp_dirs": ["paired-source-fixture"],
        "pages": [
            {
                "page_index": 0,
                "image_path": "",
                "boxes": [],
                "numbers": [],
                "has_embedded_text": True,
            }
        ],
    },
)
def test_real_support_pipeline_returns_reviewable_answer_entries(
    _segment,
    register_tmp,
    _extract_pdf,
    _extract_ocr,
):
    job = AIJob.new(type="question_segmentation", payload={})

    result = run_pdf_question_pipeline(
        job=job,
        local_path="answers.pdf",
        payload={"exam_id": "31", "source_role": "answer"},
        tenant_id="7",
        record_progress=lambda *args, **kwargs: None,
    )

    assert result.status == "DONE"
    assert [entry["answer"] for entry in result.result["answers"]] == ["5", "13"]
    assert result.result["recognition_status"] == "recognized"
    assert result.result["ocr_augmented"] is False
    register_tmp.assert_called_once_with(["paired-source-fixture"])


@patch(
    "academy.application.use_cases.ai.pipelines.pdf_question_pipeline."
    "_extract_ocr_page_texts",
    side_effect=[{}, {0: "정답표\n1. ④\n2. x=√3/2"}],
)
@patch(
    "academy.application.use_cases.ai.pipelines.pdf_question_pipeline."
    "_extract_pdf_text",
    return_value=({}, {0: "학원명 워터마크"}),
)
@patch(
    "academy.application.use_cases.ai.pipelines.pdf_question_pipeline."
    "register_pdf_seg_tmp_dirs",
)
@patch(
    "academy.application.use_cases.ai.pipelines.pdf_question_pipeline."
    "segment_questions_multipage",
    return_value={
        "is_pdf": True,
        "tmp_dirs": ["hybrid-support-fixture"],
        "pages": [
            {
                "page_index": 0,
                "image_path": "answer-scan.png",
                "boxes": [],
                "numbers": [],
                "has_embedded_text": True,
            }
        ],
    },
)
def test_support_pdf_ocr_recovers_numbered_facts_behind_embedded_header(
    _segment,
    _register_tmp,
    _extract_pdf,
    extract_ocr,
):
    job = AIJob.new(type="question_segmentation", payload={})

    result = run_pdf_question_pipeline(
        job=job,
        local_path="hybrid-answers.pdf",
        payload={"exam_id": "31", "source_role": "answer"},
        tenant_id="7",
        record_progress=lambda *args, **kwargs: None,
    )

    assert result.status == "DONE"
    assert [entry["answer"] for entry in result.result["answers"]] == [
        "4",
        "x=√3/2",
    ]
    assert result.result["recognition_status"] == "recognized"
    assert result.result["ocr_augmented"] is True
    assert extract_ocr.call_count == 2


@patch(
    "academy.application.use_cases.ai.pipelines.pdf_question_pipeline."
    "_crop_and_upload_explanation_images",
    return_value={1: "explanations/q001.png"},
)
@patch(
    "academy.application.use_cases.ai.pipelines.pdf_question_pipeline."
    "_crop_and_upload_question_images",
    return_value={1: "questions/q001.png"},
)
@patch(
    "academy.application.use_cases.ai.pipelines.pdf_question_pipeline."
    "_extract_pdf_text",
)
@patch(
    "academy.application.use_cases.ai.pipelines.pdf_question_pipeline."
    "register_pdf_seg_tmp_dirs",
)
@patch(
    "academy.application.use_cases.ai.pipelines.pdf_question_pipeline."
    "segment_questions_multipage",
)
def test_pipeline_reuses_dispatcher_crops_and_drops_solution_questions(
    segment_multipage,
    register_tmp,
    extract_pdf_text,
    crop_images,
    crop_explanations,
):
    problem_bbox = (10, 20, 100, 260)
    solution_bbox = (10, 20, 100, 500)
    segment_multipage.return_value = {
        "is_pdf": True,
        "tmp_dirs": ["pdf-seg-test"],
        "pages": [
            _page(0, 5, solution_bbox),
            _page(1, 1, problem_bbox),
            _page(2, 1, solution_bbox),
            _page(3, 2, solution_bbox),
        ],
    }
    extract_pdf_text.return_value = (
        {},
        {
            0: "1/22(목) 고1 Hyper\n공통수학2 Remake\n복습 Test\n5. 범위",
            1: "1. 문제",
            2: "정답 및 해설\n1. 첫 풀이",
            3: "2. 문항에 없는 풀이",
        },
    )
    job = AIJob.new(type="question_segmentation", payload={})

    result = run_pdf_question_pipeline(
        job=job,
        local_path="source.pdf",
        payload={"exam_id": "10"},
        tenant_id="tenant-1",
        record_progress=lambda *args, **kwargs: None,
    )

    assert result.status == "DONE"
    assert result.result["total_questions"] == 1
    assert result.result["boxes"] == [problem_bbox]
    assert result.result["questions"] == [
        {
            "number": 1,
            "bbox": list(problem_bbox),
            "page_index": 1,
            "text": None,
            "original_number": 1,
        }
    ]
    assert [item["question_number"] for item in result.result["explanations"]] == [1]
    assert result.result["explanations"][0]["image_key"] == "explanations/q001.png"
    crop_explanations.assert_called_once()
    passed_questions = crop_images.call_args.kwargs["questions"]
    assert [item["bbox"] for item in passed_questions] == [problem_bbox]
    register_tmp.assert_called_once_with(["pdf-seg-test"])
