"""Deterministic problem/answer/explanation source pairing for exam uploads."""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, Optional

from academy.domain.tools.segmentation_review import (
    NUMBER_WARNINGS, internal_number_gaps, match_numbered_source, review_number,
)
from apps.shared.contracts.ai_job import AIJob
from apps.shared.contracts.ai_result import AIResult
from academy.adapters.ai.storage.downloader import cleanup_tmp_for_path, download_to_tmp
from academy.application.use_cases.ai.pipelines.pdf_question_pipeline import (
    PDF_QUESTION_STEPS,
    run_pdf_question_pipeline,
)


logger = logging.getLogger(__name__)
_IMAGE_OR_PDF_SUFFIXES = (".pdf", ".png", ".jpg", ".jpeg")


def attach_paired_source_results(
    *,
    job: AIJob,
    primary_result: AIResult,
    payload: Dict[str, Any],
    tenant_id: Optional[str],
    record_progress: Callable,
) -> AIResult:
    """Attach source facts by exact original question number.

    Teacher text is copied from deterministic extractors only. Missing,
    unmatched, unsupported, or failed sources remain explicit review issues;
    this boundary never asks a generative model to fill or rewrite content.
    """
    result_payload = dict(primary_result.result or {})
    questions = result_payload.get("questions") or []
    prompts = result_payload.pop("_workbook_prompts", {})
    detected_numbers = {
        review_number(question)
        for question in questions
        if question.get("original_number") or question.get("number")
    }
    source_issues: list[str] = []
    answer_requested = bool(payload.get("answer_source_requested"))
    explanation_requested = bool(payload.get("explanation_source_requested"))

    explanation_download_url = str(
        payload.get("explanation_download_url") or ""
    ).strip()
    explanation_filename = str(payload.get("explanation_filename") or "").lower()
    teacher_explanations: list[dict[str, Any]] = []
    teacher_keys: list[dict[str, Any]] = []
    explanation_local_path = ""
    if explanation_download_url:
        try:
            explanation_local_path = download_to_tmp(
                download_url=explanation_download_url,
                job_id=f"{job.id}-teacher-explanation",
            )
            if explanation_filename.endswith((".hwp", ".hwpx")):
                from academy.application.use_cases.ai.pipelines.hwp_question_pipeline import (
                    extract_and_upload_hwp_explanations,
                )

                _, teacher_explanations = extract_and_upload_hwp_explanations(
                    local_path=explanation_local_path,
                    filename=explanation_filename,
                    tenant_id=str(tenant_id),
                    exam_id=payload["exam_id"],
                )
                result_payload["explanation_source_mode"] = "paired_teacher_hwp"
            else:
                explanation_result = run_pdf_question_pipeline(
                    job=job,
                    local_path=explanation_local_path,
                    payload={**payload, "source_role": "explanation"},
                    tenant_id=tenant_id,
                    record_progress=record_progress,
                )
                teacher_explanations = list(
                    (explanation_result.result or {}).get("explanations") or []
                )
                teacher_keys = list(
                    (explanation_result.result or {}).get("teacher_key_candidates") or []
                )
                source_issues.extend(
                    (explanation_result.result or {}).get("source_issues") or []
                )
                result_payload["explanation_source_mode"] = (
                    "paired_source_document"
                )
        except Exception:
            logger.exception(
                "PAIRED_EXPLANATION_EXTRACTION_FAILED | job_id=%s",
                job.id,
            )
            source_issues.append("explanation_source_processing_failed")
        finally:
            if explanation_local_path:
                cleanup_tmp_for_path(explanation_local_path)
    elif explanation_requested:
        source_issues.append("explanation_source_preserved_manual_review")

    if not (explanation_requested or explanation_download_url):
        teacher_explanations = list(result_payload.get("explanations") or [])
        source_issues.extend(issue for issue in result_payload.get("source_issues") or []
                             if issue.startswith("explanation_"))
    matched_explanations, ambiguous, extra_explanations = match_numbered_source(
        questions, teacher_explanations,
    )
    result_payload["explanations"] = list(matched_explanations.values())
    result_payload["teacher_explanation_count"] = len(matched_explanations)
    embedded_extras = [] if explanation_requested or explanation_download_url else (
        result_payload.get("unmatched_teacher_explanation_numbers") or []
    )
    result_payload["unmatched_teacher_explanation_numbers"] = sorted(set(embedded_extras) | extra_explanations)

    answer_download_url = str(payload.get("answer_download_url") or "").strip()
    answer_filename = str(payload.get("answer_filename") or "").lower()
    answers: list[dict[str, Any]] = []
    answer_local_path = ""
    if answer_download_url:
        try:
            answer_local_path = download_to_tmp(
                download_url=answer_download_url,
                job_id=f"{job.id}-answer-source",
            )
            if answer_filename.endswith(_IMAGE_OR_PDF_SUFFIXES):
                answer_result = run_pdf_question_pipeline(
                    job=job,
                    local_path=answer_local_path,
                    payload={**payload, "source_role": "answer"},
                    tenant_id=tenant_id,
                    record_progress=record_progress,
                )
                answers = list((answer_result.result or {}).get("answers") or [])
                source_issues.extend(
                    (answer_result.result or {}).get("source_issues") or []
                )
                result_payload["answer_source_mode"] = "paired_source_document"
            else:
                source_issues.append("answer_source_preserved_manual_review")
        except Exception:
            logger.exception(
                "PAIRED_ANSWER_EXTRACTION_FAILED | job_id=%s",
                job.id,
            )
            source_issues.append("answer_source_processing_failed")
        finally:
            if answer_local_path:
                cleanup_tmp_for_path(answer_local_path)
    elif answer_requested:
        source_issues.append("answer_source_preserved_manual_review")
    else:
        answers = list(result_payload.get("answers") or [])
        if (payload.get("jsw_workbook") is True and prompts
                and result_payload.get("explanation_source_mode") == "paired_source_document"
                and not extra_explanations and not ambiguous and not answers):
            from academy.adapters.ai.detection.workbook_keys import workbook_candidates

            teacher_keys.extend(workbook_candidates(questions, prompts, matched_explanations, teacher_keys))
        # Use explicit printed choices from the same numbered teacher sheet.
        # Never fill gaps in a supplied or embedded key with another source.
        if (teacher_keys and not answers and not result_payload.get("answer_source_mode")
                and not result_payload.get("unmatched_answer_numbers")):
            answers = [row for row in teacher_keys if row.get("source_image_key")]
            result_payload["answer_source_mode"] = "teacher_numbered_key"
            if len(answers) != len(teacher_keys):
                source_issues.append("answer_source_processing_failed")
        source_issues.extend(issue for issue in result_payload.get("source_issues") or []
                             if not issue.startswith("explanation_"))
        ambiguous.update(result_payload.get("ambiguous_question_numbers") or [])

    matched_answers, ambiguous_answers, extra_answers = match_numbered_source(questions, answers)
    if result_payload.get("answer_source_mode") == "teacher_numbered_key":
        # A surplus complete key may be for another edition. Do not infer
        # answers from ambiguously paired explanations either.
        if extra_answers and len(matched_answers) == len(questions):
            matched_answers = {}
        else:
            matched_answers = {
                n: row for n, row in matched_answers.items() if n in matched_explanations and n not in ambiguous
            }
    result_payload["answers"] = list(matched_answers.values())
    result_payload["ambiguous_question_numbers"] = sorted(ambiguous | ambiguous_answers)
    result_payload["answer_count"] = len(matched_answers)
    embedded_extras = [] if answer_requested or answer_download_url else (
        result_payload.get("unmatched_answer_numbers") or []
    )
    result_payload["unmatched_answer_numbers"] = sorted(set(embedded_extras) | extra_answers)
    # The approval endpoint persists AnswerKey only for an identified answer
    # source. An embedded key has the same review and completeness contract.
    has_answer_source = answer_requested or bool(answer_download_url) or (
        result_payload.get("answer_source_mode") in ("embedded_numbered_key", "teacher_numbered_key")
    )
    result_payload["answer_source_requested"] = has_answer_source
    result_payload["explanation_source_requested"] = explanation_requested
    result_payload["missing_answer_numbers"] = (
        sorted(detected_numbers - matched_answers.keys())
        if has_answer_source
        else []
    )
    result_payload["missing_explanation_numbers"] = (
        sorted(detected_numbers - matched_explanations.keys())
        if explanation_requested
        else []
    )
    if result_payload["missing_answer_numbers"]:
        source_issues.append("answer_coverage_incomplete")
    if result_payload["missing_explanation_numbers"]:
        source_issues.append("explanation_coverage_incomplete")
    result_payload["missing_question_numbers"] = internal_number_gaps(detected_numbers)
    for field in NUMBER_WARNINGS:
        result_payload[field] = sorted({n for n in result_payload[field] if n > 0})
        if result_payload[field]:
            source_issues.append(field)
    if any(q.get("quality_flags") for q in result_payload.get("questions") or []):
        source_issues.append("question_image_quality")
    result_payload["source_issues"] = list(dict.fromkeys(source_issues))
    result_payload["paired_source_status"] = (
        "partial" if result_payload["source_issues"] else "complete"
    )
    # 같은 작업 ID를 쓰는 정답·해설까지 검수 결과에 반영한 뒤 한 번만 완료한다.
    record_progress(
        job.id, "done", 100,
        step_index=PDF_QUESTION_STEPS, step_total=PDF_QUESTION_STEPS,
        step_name_display="완료", step_percent=100,
        tenant_id=tenant_id,
    )
    return AIResult.done(job.id, result_payload)
