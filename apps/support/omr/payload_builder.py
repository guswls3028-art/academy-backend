"""
OMR worker dispatch payload 빌드 — Sheet/question/file_key/template_meta.

이전: dispatcher.py 의 `_build_ai_payload` 가 모든 source (OMR / HOMEWORK /
        ONLINE) 의 payload 를 한 함수에서 분기 처리했다. OMR-specific 인
        sheet_id 자료, ExamQuestion region_meta, question_count, template_meta
        가 generic dispatcher 안에 박혀 있어서 OMR 부채를 키웠다.

이 모듈은 OMR_SCAN submission 한 종류에 대한 payload 만 책임진다. 다른
source 는 dispatcher 가 직접 처리.

호출: dispatcher.py 의 _build_ai_payload 에서 source==OMR_SCAN 인 경우만.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any, Optional

from apps.core.services.jsw_academy import jsw_enabled
from apps.domains.assets.omr.services.meta_generator import (
    build_essay_score_grid_metadata,
    build_essay_score_marks,
    legacy_essay_score_mark_availability,
)
from apps.domains.exams.models import ExamQuestion
from apps.domains.submissions.models import Submission
from apps.support.omr.contract_builder import (
    build_omr_sheet_contract,
    essay_score_marks_scan_shape,
    supports_essay_score_marks,
)
from apps.support.omr.sheet_resolver import resolve_omr_exam_and_sheet_for_submission
from apps.infrastructure.storage.r2 import generate_presigned_get_url


def _safe_int(v: Any) -> Optional[int]:
    try:
        return int(v) if v is not None else None
    except Exception:
        return None


def build_omr_payload(submission: Submission) -> dict[str, Any]:
    """
    OMR_SCAN submission 에서 AI worker 가 받을 payload 를 빌드.

    Raises:
        ValueError: sheet_id 가 비정수 / 다른 시험 / 없음.
    """
    if submission.source != Submission.Source.OMR_SCAN:
        raise ValueError("build_omr_payload requires source=omr_scan")

    payload = dict(submission.payload or {})

    mode = str(payload.get("mode") or "auto").lower()
    if mode not in ("scan", "photo", "auto"):
        mode = "auto"

    raw_sheet_id = payload.get("sheet_id")
    sheet_id = _safe_int(raw_sheet_id)
    if raw_sheet_id not in (None, "") and sheet_id is None:
        raise ValueError("sheet_id must be integer")

    exam, sheet = resolve_omr_exam_and_sheet_for_submission(submission, sheet_id)
    sheet_id = int(sheet.id)
    contract = build_omr_sheet_contract(sheet=sheet, exam=exam)
    # Recompute the expected markers from the current exam on every retry.
    payload.pop("verified_packet_pages", None)
    if "packet_front" in payload:
        from apps.support.omr.packet import validate_front

        payload["verified_packet_pages"] = validate_front(
            payload.pop("packet_front"), tenant_id=submission.tenant_id, exam_id=exam.pk,
            fingerprint=contract.fingerprint(),
        )
    objective_numbers = set(contract.objective_question_numbers)
    auto_detect_numbers = objective_numbers
    contract_snapshot = contract.to_dict(include_template_meta=False)
    contract_snapshot["auto_detect_count"] = len(auto_detect_numbers)

    questions_payload: list[dict[str, Any]] = []
    qs = ExamQuestion.objects.filter(sheet_id=sheet_id).order_by("number")
    for q in qs:
        number = int(getattr(q, "number", 0) or 0)
        if number not in auto_detect_numbers:
            continue
        region_meta = getattr(q, "region_meta", None) or getattr(q, "meta", None)
        questions_payload.append(
            {
                "exam_question_id": int(q.id),
                "number": number,
                "region_meta": region_meta,
            }
        )

    download_url = None
    if submission.file_key:
        download_url = generate_presigned_get_url(
            key=submission.file_key, expires_in=3600
        )

    payload.update(
        {
            "submission_id": int(submission.id),
            "target_type": submission.target_type,
            "target_id": int(submission.target_id),
            "file_key": submission.file_key,
            "download_url": download_url,
            "omr": {
                "sheet_id": sheet_id,
                "review_faint_marks": jsw_enabled(submission.tenant),
                "shape_source": contract.shape_source,
                "contract_version": contract.schema_version,
                "contract_fingerprint": contract.fingerprint(),
            },
            "omr_contract": contract_snapshot,
            "questions": questions_payload,
            "mode": mode,
        }
    )

    if contract.total_questions > 0 or contract.essay_count > 0:
        payload.update(contract.worker_shape())
        template_meta = deepcopy(contract.template_meta)
        template_meta["questions"] = [
            question
            for question in template_meta.get("questions", [])
            if int(question.get("question_number", 0)) in auto_detect_numbers
        ]
        template_meta["numeric_short_answers"] = []
        template_meta["numeric_short_answer_count"] = 0
        if contract.essay_score_marks or (
            sheet.essay_score_marks_scan_shape
            and supports_essay_score_marks(exam)
            and sheet.essay_score_marks_scan_shape == essay_score_marks_scan_shape(contract)
            and any(q.kind == "essay" and (q.score or 0) > 0 for q in contract.questions)
        ):
            # Keep recognizing prints already in circulation after disabling printing.
            essay_numbers = list(contract.essay_question_numbers)
            if not contract.essay_score_marks:
                template_meta.update(build_essay_score_grid_metadata(
                    choice_numbers=list(contract.objective_question_numbers),
                    essay_numbers=essay_numbers,
                ))
            if legacy_essay_score_mark_availability(
                question_count=contract.choice_count,
                essay_count=contract.essay_count,
            )["available"]:
                template_meta["essay_score_marks"] = build_essay_score_marks(
                    question_count=contract.choice_count,
                    essay_question_numbers=essay_numbers,
                )
        # Independently printed, unsigned paper carries geometry but no question IDs.
        # Keep its evidence apart from the signed/legacy print contract. Only a
        # contiguous mixed form can be mapped by its physical row order.
        if (
            sheet.essay_score_marks
            and contract.choice_count > 0
            and contract.essay_count > 0
            and contract.objective_question_numbers == tuple(range(1, contract.choice_count + 1))
            and contract.essay_question_numbers == tuple(range(contract.choice_count + 1, contract.total_questions + 1))
            and any(q.kind == "essay" and (q.score or 0) > 0 for q in contract.questions)
        ):
            if not template_meta.get("essay_score_questions"):
                template_meta.update(build_essay_score_grid_metadata(
                    choice_numbers=list(contract.objective_question_numbers),
                    essay_numbers=list(contract.essay_question_numbers),
                ))
            if template_meta.get("essay_score_questions"):
                template_meta["allow_unsigned_essay_score_grid"] = True
        payload["template_meta"] = template_meta

    return payload
