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
