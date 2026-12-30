"""Build unsaved, tenant-bound review candidates for new and existing source jobs."""


def build_proposals(exam, job_id, result_payload, proposal_model):
    questions_data = result_payload.get("questions") or []
    explanations_data = result_payload.get("explanations") or []
    answers_data = result_payload.get("answers") or []
    question_image_keys = result_payload.get("question_image_keys") or {}

    # Older workers can send duplicate printed numbers without
    # warning metadata. Never reuse the first or last fact silently.
    from academy.domain.tools.segmentation_review import (
        NUMBER_WARNINGS, match_numbered_source, review_number, workbook_ref,
    )

    explanation_by_number, ambiguous_explanations, extra_explanations = match_numbered_source(
        questions_data or [], explanations_data or [],
    )
    answer_by_number, ambiguous_answers, extra_answers = match_numbered_source(
        questions_data or [], answers_data or [],
    )
    answer_source_requested = bool(
        result_payload.get("answer_source_requested")
    )
    explanation_source_requested = bool(
        result_payload.get("explanation_source_requested")
    )
    paired_source_status = str(
        result_payload.get("paired_source_status") or ""
    )
    source_issues = list(result_payload.get("source_issues") or [])
    local_warnings = {
        "ambiguous_question_numbers": ambiguous_answers | ambiguous_explanations,
        "unmatched_answer_numbers": extra_answers,
        "unmatched_teacher_explanation_numbers": extra_explanations,
    }
    number_warnings = {}
    for field in NUMBER_WARNINGS:
        numbers = {n for n in result_payload.get(field) or [] if type(n) is int and n > 0}
        numbers.update(local_warnings.get(field, ()))
        if numbers:
            number_warnings[field] = sorted(numbers)
    source_issues.extend(field for field in number_warnings if field not in source_issues)
    if number_warnings:
        paired_source_status = "partial"
    missing_answer_numbers = {
        int(number)
        for number in result_payload.get("missing_answer_numbers") or []
    }
    missing_explanation_numbers = {
        int(number)
        for number in result_payload.get("missing_explanation_numbers") or []
    }
    if answer_source_requested:
        missing_answer_numbers.update(ambiguous_answers)
    if explanation_source_requested:
        missing_explanation_numbers.update(ambiguous_explanations)
    proposals = []
    for position, q_data in enumerate(questions_data or [], start=1):
        detected_number = review_number(q_data) or position
        ref = workbook_ref(q_data)
        proposed_number = int(q_data.get("number") or position)
        bbox = list(q_data.get("bbox") or [0, 0, 0, 0])
        explanation = explanation_by_number.get(detected_number, {})
        answer = answer_by_number.get(detected_number, {})
        image_key = (
            question_image_keys.get(proposed_number)
            or question_image_keys.get(str(proposed_number))
            or ""
        )
        explanation_page = explanation.get("page_index")
        proposals.append(
            proposal_model(
                exam=exam,
                position=position,
                number=proposed_number,
                detected_number=ref[2] if ref else detected_number,
                page_index=max(int(q_data.get("page_index") or 0), 0),
                region_meta={
                    **({"workbook_ref": list(ref)} if ref else {}),
                    "x": int(bbox[0]) if len(bbox) > 0 else 0,
                    "y": int(bbox[1]) if len(bbox) > 1 else 0,
                    "w": int(bbox[2]) if len(bbox) > 2 else 0,
                    "h": int(bbox[3]) if len(bbox) > 3 else 0,
                    "explanation_page_index": (
                        explanation_page if type(explanation_page) is int and explanation_page >= 0 else None
                    ),
                    "source_render_mode": str(
                        explanation.get("source_render_mode") or ""
                    ),
                    "source_attachment_image_key": str(
                        explanation.get("source_attachment_image_key") or ""
                    ),
                    "source_attachment_requires_review": bool(
                        explanation.get("source_attachment_requires_review")
                    ),
                    "answer_candidate": str(
                        answer.get("answer") or ""
                    )[:500],
                    "answer_source_image_key": str(
                        answer.get("source_image_key") or ""
                    ),
                    "answer_source_requested": answer_source_requested,
                    "explanation_source_requested": (
                        explanation_source_requested
                    ),
                    # Document-level lists are stored once, not once per crop.
                    **(number_warnings if position == 1 else {}),
                    "quality_flags": list(q_data.get("quality_flags") or []),
                    **({"shared_passage_v1": q_data["shared_passage_v1"]}
                       if image_key and isinstance(q_data.get("shared_passage_v1"), dict) else {}),
                    "paired_source_status": paired_source_status,
                    "source_issues": source_issues,
                    "answer_missing": (
                        detected_number in missing_answer_numbers
                    ),
                    "explanation_missing": (
                        detected_number in missing_explanation_numbers
                    ),
                },
                problem_image_key=str(image_key),
                explanation_text=str(explanation.get("text") or "")[:2000],
                explanation_image_key=str(explanation.get("image_key") or ""),
                match_confidence=explanation.get("match_confidence"),
                problem_crop_ratio=float(q_data.get("problem_crop_ratio") or 1.0),
                source_job_id=str(job_id or "")[:64],
                engine=str(result_payload.get("segmentation_method") or "")[:32],
            )
        )
    return proposals
