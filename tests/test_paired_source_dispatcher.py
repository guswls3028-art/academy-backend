from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from apps.shared.contracts.ai_job import AIJob
from apps.shared.contracts.ai_result import AIResult
from academy.application.use_cases.ai.pipelines.paired_source_pipeline import (
    attach_paired_source_results,
)


def _job() -> AIJob:
    return AIJob.new(
        type="question_segmentation",
        tenant_id="7",
        source_domain="exams",
        source_id="31",
        payload={
            "exam_id": "31",
            "filename": "problems.pdf",
            "download_url": "https://files.test/problems.pdf",
            "answer_filename": "answers.pdf",
            "answer_download_url": "https://files.test/answers.pdf",
            "answer_source_requested": True,
            "explanation_filename": "explanations.png",
            "explanation_download_url": "https://files.test/explanations.png",
            "explanation_source_requested": True,
        },
    )


@patch(
    "academy.application.use_cases.ai.pipelines.paired_source_pipeline."
    "cleanup_tmp_for_path",
)
@patch(
    "academy.application.use_cases.ai.pipelines.paired_source_pipeline."
    "run_pdf_question_pipeline",
)
@patch(
    "academy.application.use_cases.ai.pipelines.paired_source_pipeline."
    "download_to_tmp",
    side_effect=["explanations.png", "answers.pdf"],
)
def test_dispatcher_matches_three_sources_by_original_number_and_reports_partial(
    _download,
    run_pipeline,
    _cleanup,
):
    primary_result = AIResult.done(
        "job",
        {
            "exam_id": "31",
            "questions": [
                {"number": 1, "original_number": 10},
                {"number": 2, "original_number": 11},
            ],
            "explanations": [{"question_number": 10, "text": "본문 해설"}],
        },
    )
    run_pipeline.side_effect = [
        AIResult.done(
            "job",
            {
                "explanations": [
                    {
                        "question_number": 10,
                        "text": "교사 원문 풀이",
                        "image_key": "teacher-page-1.png",
                    },
                    {"question_number": 99, "text": "다른 시험 풀이"},
                ],
                "source_issues": [],
            },
        ),
        AIResult.done(
            "job",
            {
                "answers": [
                    {
                        "question_number": 10,
                        "answer": "4",
                        "source_image_key": "answer-page-1.png",
                    }
                ],
                "source_issues": [],
            },
        ),
    ]

    job = _job()
    result = attach_paired_source_results(
        job=job,
        primary_result=primary_result,
        payload=job.payload,
        tenant_id=job.tenant_id,
        record_progress=lambda *args, **kwargs: None,
    )

    assert result.status == "DONE"
    assert result.result["answers"] == [
        {
            "question_number": 10,
            "answer": "4",
            "source_image_key": "answer-page-1.png",
        }
    ]
    assert result.result["explanations"] == [
        {
            "question_number": 10,
            "text": "교사 원문 풀이",
            "image_key": "teacher-page-1.png",
        }
    ]
    assert result.result["unmatched_teacher_explanation_numbers"] == [99]
    assert result.result["missing_answer_numbers"] == [11]
    assert result.result["missing_explanation_numbers"] == [11]
    assert result.result["paired_source_status"] == "partial"
    assert set(result.result["source_issues"]) == {
        "answer_coverage_incomplete",
        "explanation_coverage_incomplete",
        "unmatched_teacher_explanation_numbers",
    }
    assert _cleanup.call_count == 2


@patch(
    "academy.application.use_cases.ai.pipelines.paired_source_pipeline."
    "cleanup_tmp_for_path",
)
@patch(
    "academy.application.use_cases.ai.pipelines.paired_source_pipeline."
    "run_pdf_question_pipeline",
)
@patch(
    "academy.application.use_cases.ai.pipelines.paired_source_pipeline."
    "download_to_tmp",
)
def test_dispatcher_does_not_erase_primary_explanation_without_paired_source(
    _download,
    run_pipeline,
    _cleanup,
):
    job = AIJob.new(
        type="question_segmentation",
        tenant_id="7",
        payload={
            "exam_id": "31",
            "filename": "problems.pdf",
            "download_url": "https://files.test/problems.pdf",
        },
    )
    primary_result = AIResult.done(
        "job",
        {
            "questions": [{"number": 1, "original_number": 1}],
            "explanations": [
                {"question_number": 1, "text": "문제지 뒤쪽 교사 원문"}
            ],
            "answers": [{"question_number": 1, "answer": "2"}],
            "answer_source_mode": "embedded_numbered_key",
        },
    )

    result = attach_paired_source_results(
        job=job,
        primary_result=primary_result,
        payload=job.payload,
        tenant_id=job.tenant_id,
        record_progress=lambda *args, **kwargs: None,
    )

    assert result.status == "DONE"
    assert result.result["explanations"] == [
        {"question_number": 1, "text": "문제지 뒤쪽 교사 원문"}
    ]
    assert result.result["teacher_explanation_count"] == 1
    assert result.result["answers"] == [{"question_number": 1, "answer": "2"}]
    assert result.result["answer_source_requested"] is True
    assert result.result["missing_answer_numbers"] == []
    _download.assert_not_called()
    run_pipeline.assert_not_called()
    _cleanup.assert_not_called()


@pytest.mark.parametrize("attachments", ["none", "complete", "failed_answer", "failed_crop"])
def test_segmentation_reports_progress_once_for_the_entire_job(monkeypatch, attachments):
    from academy.application.use_cases.ai.pipelines import (
        dispatcher, paired_source_pipeline as paired, pdf_question_pipeline as pipeline,
    )

    job = _job()
    if attachments == "none":
        for key in list(job.payload):
            if key.startswith(("answer_", "explanation_")):
                del job.payload[key]
    progress = Mock()
    monkeypatch.setattr(dispatcher, "_record_progress", progress)
    monkeypatch.setattr(dispatcher, "download_to_tmp", lambda **kwargs: "problems.pdf")
    monkeypatch.setattr(dispatcher, "cleanup_tmp_for_path", Mock())
    monkeypatch.setattr(paired, "cleanup_tmp_for_path", Mock())
    downloads = []

    def download(*, download_url, job_id):
        downloads.append((download_url, progress.call_args.args[2]))
        if attachments == "failed_answer" and download_url.endswith("answers.pdf"):
            raise OSError("synthetic download failure")
        return download_url.rsplit("/", 1)[-1]

    monkeypatch.setattr(paired, "download_to_tmp", download)
    monkeypatch.setattr(pipeline, "segment_questions_multipage", lambda path, **kwargs: {
        "is_pdf": path.endswith(".pdf"),
        "pages": [{"page_index": 0, "image_path": path, "boxes": [(1, 2, 30, 40)],
                   "numbers": [1], "has_embedded_text": True}],
    })
    monkeypatch.setattr(pipeline, "_extract_pdf_text", lambda path: (
        {}, {0: "1. ④" if path == "answers.pdf" else "1. First question"},
    ))
    monkeypatch.setattr(pipeline, "_extract_ocr_page_texts", lambda pages: (
        {0: "1. Teacher explanation"} if pages and pages[0]["image_path"] == "explanations.png" else {}
    ))
    monkeypatch.setattr(pipeline, "_attach_preserved_support_pages", Mock())
    saved_keys = {} if attachments == "failed_crop" else {1: "q1.png"}
    monkeypatch.setattr(pipeline, "_crop_and_upload_question_images", Mock(return_value=saved_keys))
    monkeypatch.setattr(pipeline, "_crop_and_upload_explanation_images", Mock(return_value={}))
    build = Mock(wraps=pipeline._build_question_list)
    monkeypatch.setattr(pipeline, "_build_question_list", build)

    result = dispatcher.handle_ai_job(job)
    assert result.status == "DONE", result
    events = progress.call_args_list
    percents = [event.args[2] for event in events]
    assert percents == sorted(percents)
    assert all(event.args[0] == job.id and event.kwargs["tenant_id"] == "7" for event in events)
    assert [e.args[1] for e in events].count("matching") == 1
    assert percents.count(100) == 1 and events[-1].args == (job.id, "done", 100)
    build.assert_called_once()
    if attachments == "none":
        assert not downloads
        assert result.result["paired_source_status"] == "complete"
        return
    assert len(downloads) == 2 and all(percent < 100 for _, percent in downloads)
    assert result.result["teacher_explanation_count"] == 1
    if attachments == "failed_answer":
        assert result.result["paired_source_status"] == "partial"
        assert "answer_source_processing_failed" in result.result["source_issues"]
    elif attachments == "failed_crop":
        assert result.result["paired_source_status"] == "partial"
        assert result.result["source_issues"] == ["question_image_quality"]
        assert result.result["questions"][0]["quality_flags"] == ["image_missing"]
    else:
        assert result.result["paired_source_status"] == "complete"
        assert result.result["answers"][0]["answer"] == "4"


@pytest.mark.parametrize("numbers,answers,issues", [
    ([1, 2], [1, 2, 3, 4], ["unmatched_answer_numbers"]),
    ([7, 9], [], ["missing_question_numbers"]),
    ([7, 8], [], ["question_image_quality"]),
])
def test_unmatched_key_gap_or_bad_image_cannot_look_complete(numbers, answers, issues):
    questions = [{"number": index, "original_number": n} for index, n in enumerate(numbers, 1)]
    if "question_image_quality" in issues:
        questions[1]["quality_flags"] = ["image_missing"]
    primary = AIResult.done("job", {
        "questions": questions,
        "answers": [{"question_number": n, "answer": "1"} for n in answers],
        "answer_source_mode": "embedded_numbered_key" if answers else None,
    })
    result = attach_paired_source_results(
        job=_job(), primary_result=primary, payload={}, tenant_id="7", record_progress=Mock(),
    ).result
    assert result["source_issues"] == issues
    assert result["paired_source_status"] == "partial"
    assert result["unmatched_answer_numbers"] == ([3, 4] if answers else [])
    assert result["missing_question_numbers"] == ([8] if numbers == [7, 9] else [])
    assert not result["missing_answer_numbers"]
    assert all(key["question_number"] in numbers for key in result["answers"])


def _pair_documents(monkeypatch, problem_pages, *, answer_pages=None, explanation_pages=None):
    """Run the PDF and pairing paths; stop at local extraction and storage adapters."""
    from academy.application.use_cases.ai.pipelines import (
        paired_source_pipeline as paired, pdf_question_pipeline as pdf,
    )

    documents = {"problems.pdf": problem_pages}
    payload = {"exam_id": "31"}
    for role, pages in (("answer", answer_pages), ("explanation", explanation_pages)):
        if pages:
            filename = f"{role}.pdf"
            documents[filename] = [([], text) for text in pages]
            payload.update({
                f"{role}_source_requested": True, f"{role}_filename": filename,
                f"{role}_download_url": filename,
            })

    def segment(path, **kwargs):
        return {"is_pdf": True, "pages": [
            {"page_index": idx, "numbers": numbers, "has_embedded_text": True,
             "boxes": [(10, 20 + i * 100, 70, 80) for i in range(len(numbers))]}
            for idx, (numbers, _) in enumerate(documents[path])
        ]}

    def extract(path):
        texts = {idx: text for idx, (_, text) in enumerate(documents[path])}
        return {idx: [{"text": text}] for idx, text in texts.items()}, texts

    monkeypatch.setattr(pdf, "segment_questions_multipage", segment)
    monkeypatch.setattr(pdf, "_extract_pdf_text", extract)
    monkeypatch.setattr(pdf, "_extract_ocr_page_texts", lambda pages: {})
    monkeypatch.setattr(pdf, "_attach_preserved_support_pages", Mock())
    monkeypatch.setattr(pdf, "_crop_and_upload_question_images", lambda questions, **kwargs: {
        q["number"]: f'q{q["number"]}.png' for q in questions
    })
    monkeypatch.setattr(pdf, "_crop_and_upload_explanation_images", Mock(return_value={}))
    monkeypatch.setattr(paired, "download_to_tmp", lambda download_url, **kwargs: download_url)
    monkeypatch.setattr(paired, "cleanup_tmp_for_path", Mock())
    context = dict(job=_job(), payload=payload, tenant_id="7", record_progress=Mock())
    primary = pdf.run_pdf_question_pipeline(local_path="problems.pdf", **context)
    return attach_paired_source_results(primary_result=primary, **context).result


def test_restarted_sections_do_not_copy_first_or_last_teacher_fact_to_every_question(monkeypatch):
    result = _pair_documents(
        monkeypatch, [([1, 2], "1. 첫 문제\n2. 다음 문제")] * 5,
        answer_pages=[f"1. {i}\n2. {6-i}" for i in range(1, 6)],
        explanation_pages=[f"1. 단원 {i} 풀이\n2. 다른 풀이" for i in range(1, 6)],
    )
    assert [q["number"] for q in result["questions"]] == list(range(1, 11))
    assert [q["original_number"] for q in result["questions"]] == [1, 2] * 5
    assert result["ambiguous_question_numbers"] == [1, 2]
    assert result["missing_answer_numbers"] == result["missing_explanation_numbers"] == [1, 2]
    assert result["answers"] == result["explanations"] == []
    assert "ambiguous_question_numbers" in result["source_issues"]
    assert result["paired_source_status"] == "partial"


def test_ambiguous_support_is_local_to_its_number_and_role(monkeypatch):
    result = _pair_documents(
        monkeypatch, [([1, 2, 3], "1. 하나\n2. 둘\n3. 셋")],
        answer_pages=["3. ②\n1. ④\n2. ①", "1. ③"],
        explanation_pages=["3. 셋\n1. 하나\n2. 둘\n2. 중복"],
    )
    assert result["ambiguous_question_numbers"] == [1, 2]
    assert result["missing_answer_numbers"] == [1]
    assert result["missing_explanation_numbers"] == [2]
    assert {a["question_number"]: a["answer"] for a in result["answers"]} == {2: "1", 3: "2"}
    assert {e["question_number"]: e["text"] for e in result["explanations"]} == {1: "하나", 3: "셋"}


def test_inferred_number_is_not_evidence_of_teacher_answer_or_explanation():
    primary = AIResult.done("job", {
        "questions": [{"number": 1, "quality_flags": ["number_unverified"]}, {"number": 2}],
        "answers": [{"question_number": n, "answer": str(n)} for n in (2, 1)],
        "explanations": [{"question_number": n, "text": str(n)} for n in (1, 2)],
        "answer_source_mode": "embedded_numbered_key",
    })
    result = attach_paired_source_results(
        job=_job(), primary_result=primary, payload={}, tenant_id="7", record_progress=Mock(),
    ).result
    assert result["ambiguous_question_numbers"] == result["missing_answer_numbers"] == [1]
    assert result["answers"] == [{"question_number": 2, "answer": "2"}]
    assert result["explanations"] == [{"question_number": 2, "text": "2"}]


def test_legacy_callback_rechecks_printed_numbers_and_replay_preserves_review(monkeypatch):
    from apps.domains.ai import callbacks

    exam_model, question_model = Mock(), Mock()
    proposals = Mock(side_effect=SimpleNamespace)
    exam = Mock(id=31, tenant_id=7, exam_type=exam_model.ExamType.REGULAR,
                segmentation_status=exam_model.SegmentationStatus.PROCESSING)
    exam_model.objects.select_for_update.return_value.get.return_value = exam
    question_model.objects.filter.return_value.exists.return_value = False
    monkeypatch.setattr("django.db.transaction.atomic", nullcontext)
    monkeypatch.setattr(callbacks, "get_exam_segmentation_models", lambda: (
        exam_model, None, question_model, None,
    ))
    monkeypatch.setattr(callbacks, "get_exam_question_proposal_model", lambda: proposals)
    payload = {
        "exam_id": 31, "answer_source_requested": True, "explanation_source_requested": True,
        "paired_source_status": "complete",
        "questions": [{"number": 1}, {"number": 2, "original_number": 1}, {"number": 3},
                      {"number": 4, "quality_flags": ["number_unverified"]}],
        "answers": [{"question_number": n, "answer": str(i)} for i, n in enumerate((1, 3, 3, 4), 1)],
        "explanations": [{"question_number": n, "text": f"풀이 {n}"} for n in (1, 3, 4)],
    }
    payload["explanations"][1].update(
        image_key="tenants/7/exams/explanations/31/crop/q003.png",
        source_render_mode="source_region_preserved",
        source_attachment_image_key="tenants/7/exams/explanation-sources/31/source/page-001.png",
        source_attachment_requires_review=True,
    )

    scope = Mock()
    scope.filter.return_value.values_list.return_value.first.return_value = "7"
    scope.filter.return_value.order_by.return_value.values_list.return_value.first.return_value = "exam-31"
    monkeypatch.setattr("apps.domains.ai.models.AIJobModel.objects.filter", lambda **_: scope)

    def complete():
        callbacks._handle_exam_ai_result(
            job_id="exam-31", source_id="31", status="DONE", result_payload=payload, error=None,
        )

    complete()
    rows = proposals.objects.bulk_create.call_args.args[0]
    assert rows[0].region_meta["ambiguous_question_numbers"] == [1, 3, 4]
    assert rows[0].region_meta["paired_source_status"] == "partial"
    assert all(row.region_meta["answer_missing"] and not row.region_meta["answer_candidate"] for row in rows)
    assert [row.explanation_text for row in rows] == ["", "", "풀이 3", ""]
    assert rows[2].explanation_image_key == payload["explanations"][1]["image_key"]
    for field in ("source_render_mode", "source_attachment_image_key", "source_attachment_requires_review"):
        assert rows[2].region_meta[field] == payload["explanations"][1][field]
    rows[0].region_meta["answer_candidate"] = "teacher edit"
    complete()
    proposals.objects.bulk_create.assert_called_once()
    proposals.objects.filter.return_value.delete.assert_called_once()
    assert rows[0].region_meta["answer_candidate"] == "teacher edit"
    exam.segmentation_status = exam_model.SegmentationStatus.PROCESSING
    question_model.objects.filter.return_value.exists.return_value = True
    complete()
    proposals.objects.filter.return_value.delete.assert_called_once()
    question_model.objects.create.assert_not_called()


@pytest.mark.parametrize("numbers,missing,extras,ambiguous", [
    ([3, 2, 1, 4], [], [], []),
    ([1, 2, 3], [4], [], []),
    ([1, 2, 3, 5], [4], [5], []),
    ([1, 2, 3, 3, 4], [3], [], [3]),
    ([1, 2, 3, 4, 5], [1, 2, 3, 4], [5], []),
])
def test_embedded_key_coverage_and_answer_order(monkeypatch, numbers, missing, extras, ambiguous):
    key = "빠른 정답\n" + "\n".join(f"{n}. [답] {n}" for n in numbers)
    result = _pair_documents(monkeypatch, [([1, 2, 3, 4], "문제"), (numbers, key)])
    assert [q["number"] for q in result["questions"]] == [1, 2, 3, 4]
    assert result["answer_source_requested"] is True
    assert result["missing_answer_numbers"] == missing
    assert result["unmatched_answer_numbers"] == extras
    assert result["ambiguous_question_numbers"] == ambiguous
    assert result["paired_source_status"] == ("partial" if missing or extras else "complete")
    assert {a["question_number"]: a["answer"] for a in result["answers"]} == {
        n: str(n) for n in range(1, 5) if n not in missing
    }


def test_explicit_teacher_key_overrides_embedded_ambiguity(monkeypatch):
    result = _pair_documents(
        monkeypatch, [([1, 2], "문제"), ([1, 1, 3], "빠른 정답\n1. [답] ①\n1. [답] ③\n3. [답] ⑤")],
        answer_pages=["2. [답] ③\n1. [정답] ④"],
    )
    assert result["ambiguous_question_numbers"] == result["unmatched_answer_numbers"] == []
    assert result["paired_source_status"] == "complete"
    assert {a["question_number"]: a["answer"] for a in result["answers"]} == {1: "4", 2: "3"}


@pytest.mark.parametrize("mode", [
    "inferred", "embedded", "explicit", "unavailable", "duplicate", "unreadable", "surplus", "ambiguous",
])
def test_teacher_sheet_never_fills_gaps_in_other_keys(monkeypatch, mode):
    from academy.application.use_cases.ai.pipelines import paired_source_pipeline as paired

    job = _job()
    keys = [{"question_number": 1, "answer": "3", "source_image_key": "original"}]
    if mode == "unreadable":
        keys[0]["source_image_key"] = ""
    if mode == "surplus":
        keys.extend({**keys[0], "question_number": n} for n in (2, 3))
    primary = {"questions": [{"number": 1}, {"number": 2}]}
    payload = dict(explanation_filename="teacher.pdf", explanation_download_url="offline",
                   explanation_source_requested=True)
    if mode == "embedded":
        primary.update(answer_source_mode="embedded_numbered_key", answers=[{"question_number": 2, "answer": "4"}])
    if mode in ("explicit", "unavailable"):
        payload.update(answer_source_requested=True)
    if mode == "explicit":
        payload.update(answer_filename="answers.pdf", answer_download_url="explicit")
    explanations = [{"question_number": 1}, {"question_number": 2}]
    if mode == "ambiguous":
        explanations.append({"question_number": 1})
    responses = [
        AIResult.done(job.id, {"explanations": explanations,
                              "teacher_key_candidates": keys * (2 if mode == "duplicate" else 1)}),
        AIResult.done(job.id, {"answers": [{"question_number": 2, "answer": "4"}]}),
    ]
    monkeypatch.setattr(paired, "download_to_tmp", Mock(return_value="test.pdf"))
    monkeypatch.setattr(paired, "cleanup_tmp_for_path", Mock())
    monkeypatch.setattr(paired, "run_pdf_question_pipeline", Mock(side_effect=responses))
    result = attach_paired_source_results(job=job, primary_result=AIResult.done(job.id, primary),
                                          payload=payload, tenant_id="7", record_progress=Mock()).result
    assert result["paired_source_status"] == "partial" and result["answer_source_requested"]
    if mode == "inferred":
        assert result["answers"] == keys and result["missing_answer_numbers"] == [2]
    elif mode in ("explicit", "embedded"):
        assert result["answers"] == [{"question_number": 2, "answer": "4"}]
        assert result["missing_answer_numbers"] == [1]
    else:
        assert not result["answers"] and result["missing_answer_numbers"] == [1, 2]


@pytest.mark.parametrize("heading", ["빠른 정답", "정답 및 해설"])
def test_key_is_not_a_problem_and_later_real_paper_survives(monkeypatch, heading):
    result = _pair_documents(monkeypatch, [
        ([1], "1. 첫 시험"), ([1], f"{heading}\n1. [답] ①\n첫 시험 해설"), ([1], "1. 다음 시험"),
    ])
    assert [q["page_index"] for q in result["questions"]] == [0, 2]
    assert result["ambiguous_question_numbers"] == [1]
    assert result["answers"] == result["explanations"] == []


def test_distinct_papers_use_their_own_keys_but_not_another_papers_answer(monkeypatch):
    result = _pair_documents(monkeypatch, [
        ([1, 2], "1. 첫 시험\n2. 다음 문제"),
        ([2, 1], "빠른 정답\n2. [답] ②\n1. [답] ①"),
        ([3, 4], "3. 둘째 시험\n4. 다음 문제"),
        ([4], "빠른 정답\n4. [답] ⑤"),
    ])
    assert [q["page_index"] for q in result["questions"]] == [0, 0, 2, 2]
    assert result["missing_answer_numbers"] == [3]
    assert {a["question_number"]: a["answer"] for a in result["answers"]} == {1: "1", 2: "2", 4: "5"}


def test_mixed_key_page_keeps_real_question_but_not_key_boxes(monkeypatch):
    result = _pair_documents(monkeypatch, [
        ([1, 2], "1. 첫 문제\n2. 둘째 문제"),
        ([1, 2, 3], "정답 및 해설\n1. [답] ③\n2. [답] ④\n3. 다음 문제"),
        ([4], "4. 마지막 문제"),
    ])
    assert [q["number"] for q in result["questions"]] == [1, 2, 3, 4]
    assert result["questions"][2]["bbox"] == [10, 220, 70, 80]
    assert result["ambiguous_question_numbers"] == [1, 2]
    assert result["answers"] == result["explanations"] == []


def test_conflicting_teacher_summary_never_prefills_the_disputed_answer(monkeypatch):
    result = _pair_documents(monkeypatch, [
        ([1, 2], "1. 첫 문제\n2. 둘째 문제"),
        ([1, 2], "빠른 정답\n번호1\n2\n정답①\n③\n1. [답] ①\n2. [답] ②"),
    ])
    assert result["missing_answer_numbers"] == result["ambiguous_question_numbers"] == [2]
    assert [item["question_number"] for item in result["answers"]] == [1]


def test_partial_table_key_excludes_only_the_key_page_and_pairs_labels_not_positions(monkeypatch):
    result = _pair_documents(monkeypatch, [
        ([1, 2, 3, 4], "문제"),
        ([3, 1, 2, 5], "빠른 정답표\n번호 3 1 2 5\n정답 ② ④ ① ③"),
    ])
    assert [q["number"] for q in result["questions"]] == [1, 2, 3, 4]
    assert result["missing_answer_numbers"] == [4]
    assert result["unmatched_answer_numbers"] == [5]
    assert {a["question_number"]: a["answer"] for a in result["answers"]} == {1: "4", 2: "1", 3: "2"}


def test_separate_summary_and_label_pages_cross_check_answers_instead_of_counting_twice(monkeypatch):
    result = _pair_documents(monkeypatch, [
        ([1, 2], "문제"),
        ([1, 2], "빠른 정답표\n번호 1 2\n정답 ④ ③"),
        ([1, 2], "1. [정답] ④\n첫 풀이\n2. [정답] ②\n다른 풀이"),
    ])
    assert len(result["questions"]) == 2
    assert result["missing_answer_numbers"] == result["ambiguous_question_numbers"] == [2]
    assert [item["answer"] for item in result["answers"]] == ["4"]
    assert [item["text"] for item in result["explanations"]] == ["첫 풀이"]
