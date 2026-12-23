from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.exceptions import ValidationError

from academy.adapters.ai.omr.engine import AnswerDetectConfig, detect_omr_answers_v7
from academy.adapters.ai.omr.identifier import IdentifierConfigV1, detect_identifier_v1
from academy.adapters.ai.omr.warp import align_to_a4_landscape
from apps.domains.assets.omr.dto.omr_document import OMRDocument
from apps.domains.assets.omr.renderer.html_renderer import OMRHtmlRenderer
from apps.domains.assets.omr.services.meta_generator import build_omr_meta
from apps.domains.assets.omr.services.print_options import apply_print_options
from tests.omr.test_omr_realuse import id_score, render_marked_pdf, score


@pytest.mark.parametrize("symbols,ink,identifier,text", [
    ("latin", "green", "parent", "보호자 전화번호"),
    ("korean", "blue", "student", "학생 전화번호"),
    ("ox", "wine", "code", "OMR 코드 8자리"),
    ("digits", "gray", "auto", "전화번호 뒤 8자리"),
])
def test_printed_symbols_scanned_by_existing_pipeline(symbols, ink, identifier, text):
    options = dict(symbols=symbols, ink=ink, identifier=identifier, note="가형 - 3교시", start=101)
    doc = apply_print_options(OMRDocument(exam_title="과학", mc_count=41), {"print_options": options})
    html = OMRHtmlRenderer().render(doc).decode()
    assert doc.brand_color in html and text in html and doc.print_note in html
    assert doc.display_choice_question_numbers[0] == 101 and doc.resolved_choice_question_numbers[0] == 1
    assert f">{doc.bubble_labels[1]}</span>" in html
    meta = build_omr_meta(question_count=41, n_choices=5)
    digits = dict(enumerate(range(1, 9)))
    count = 2 if symbols == "ox" else 5
    marks = {str(i): str(i % count + 1) for i in range(1, 42) if i % 6}
    with patch("tests.omr.test_omr_realuse.OMRDocument", return_value=doc):
        image = render_marked_pdf(meta, marks, digits, dpi=200, jpeg_quality=88)
    aligned = align_to_a4_landscape(image_bgr=image, meta=meta)
    assert aligned.success
    answers = detect_omr_answers_v7(image_bgr=aligned.image, meta=meta, config=AnswerDetectConfig())
    assert score(answers, marks) == (41, 41, [])
    identifier_read = detect_identifier_v1(image_bgr=aligned.image, meta=meta, cfg=IdentifierConfigV1())
    assert id_score(identifier_read, digits) == (8, 8)


@pytest.mark.parametrize("options", [
    {"start": 999}, {"symbols": "unknown"}, {"note": "<img>"}, {"note": "x" * 15},
    {"ink": "#fff"}, {"identifier": "home"}, {"note": "a\nb"},
])
def test_invalid_print_metadata_fails_closed(options):
    with pytest.raises(ValidationError):
        apply_print_options(OMRDocument(exam_title="짝수형"), {"print_options": options})


def test_essay_display_sequence_and_linked_exam_integrity():
    doc = OMRDocument(exam_title="혼합", mc_count=2, essay_count=2,
                      choice_question_numbers=(2, 4), essay_question_numbers=(1, 3))
    custom = apply_print_options(doc, {"print_options": {"start": 4}})
    assert custom.display_choice_question_numbers == (5, 7)
    assert custom.display_essay_question_numbers == (4, 6)
    assert custom.resolved_essay_question_numbers == (1, 3)
    with pytest.raises(ValidationError):
        apply_print_options(doc, {"print_options": {"start": 4}}, exam=object())


@pytest.mark.parametrize("answers,allowed", [
    ({"5": "1", "7": "2"}, True), ({"5": "1"}, False),
    ({"5": "3", "7": "2"}, False), ({"5": "1,2", "7": "2"}, False),
])
def test_binary_only_for_compatible_saved_keys(answers, allowed):
    doc = OMRDocument(exam_title="진위형", mc_count=2)
    contract = SimpleNamespace(
        objective_question_numbers=(1, 2), essay_question_numbers=(),
        questions=[SimpleNamespace(kind="choice", exam_question_id=k) for k in (5, 7)],
    )
    with (
        patch("apps.support.omr.document_dependencies.resolve_template_exam_for_tenant") as resolve,
        patch("apps.support.omr.contract_builder.build_omr_sheet_contract", return_value=contract),
        patch("apps.domains.exams.models.AnswerKey.objects.filter") as query,
    ):
        resolve.return_value.sheet = object()
        query.return_value.values_list.return_value.first.return_value = answers
        data = {"print_options": {"symbols": "ox"}}
        if allowed:
            assert apply_print_options(doc, data, exam=object()).bubble_labels == ("O", "X", "", "", "")
        else:
            with pytest.raises(ValidationError):
                apply_print_options(doc, data, exam=object())
