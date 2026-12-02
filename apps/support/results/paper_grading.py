"""Teacher-entered scores from a confirmed, current OMR recognition fact."""
from __future__ import annotations

from copy import copy
from math import isfinite

from apps.support.results.grading_dependencies import (
    has_confirmed_current_omr_identity,
    is_omr_manual_review_required,
)


def effective_grid_exam(exam, *, has_choices, has_essays):
    """An OMR-only setting must not hide real essay rows. Never persist this view."""
    if exam.grading_mode != "choice" or not has_essays:
        return exam
    effective = copy(exam)
    effective.grading_mode = "mixed" if has_choices else "written"
    effective.manual_grading_method = "score"
    return effective


def confirmed_paper_scores(*, submission, sheet, questions, score_shape):
    from apps.domains.submissions.models import OMRRecognitionRun

    if is_omr_manual_review_required(submission) or not has_confirmed_current_omr_identity(
        tenant_id=submission.tenant_id, exam_id=submission.target_id,
        enrollment_id=submission.enrollment_id, submission_id=submission.id,
    ):
        return []
    run = OMRRecognitionRun.objects.filter(
        tenant_id=submission.tenant_id, submission_id=submission.id,
    ).order_by("-received_at", "-id").first()
    if not run or run.status != "DONE" or not run.aligned or not run.job_id:
        return []
    snapshot, raw = run.contract_snapshot, run.raw_result
    if not isinstance(snapshot, dict) or not isinstance(raw, dict):
        return []
    if (
        snapshot.get("exam_id") != submission.target_id
        or snapshot.get("sheet_id") != sheet.pk
        or not snapshot.get("fingerprint")
        or raw.get("omr_contract_fingerprint") != snapshot["fingerprint"]
        or raw.get("job_id") != run.job_id
    ):
        return []
    expected = [
        {"number": q.number, "exam_question_id": q.pk,
         "kind": score_shape.question_kind(q.pk), "score": float(q.score or 0)}
        for q in questions
    ]
    if snapshot.get("questions") != expected:
        return []
    essays = {q["number"]: q for q in expected if q["kind"] == "essay"}
    reads = raw.get("essay_scores")
    if not isinstance(reads, list) or len(reads) != len(essays):
        return []
    items = []
    for read in reads:
        if not isinstance(read, dict) or type(read.get("question_number")) is not int:
            return []
        question = essays.pop(read["question_number"], None)
        version, score = read.get("version"), read.get("score")
        if not question or version not in ("essay_score_marks.v1", "essay_score_marks.v2", "essay_score_marks.paper.v1"):
            return []
        # The page identity and complete row mapping must hold, but a
        # blank or uncertain mark does not invalidate another row's score.
        if read.get("status") != "ok" or type(score) not in (int, float):
            continue
        maximum = question["score"]
        if not (isfinite(maximum) and maximum > 0 and 0 <= score <= maximum):
            continue
        if version != "essay_score_marks.v1" and (score > 36 or score != int(score)):
            continue
        if round(score, 1) != score:
            continue
        items.append({
            "question_id": question["exam_question_id"], "answer": "",
            "score": score, "max_score": maximum, "is_correct": score == maximum,
            "source": "manual_grid",
            "meta": {"via": "omr_teacher_marks", "recognition_run_id": run.pk, "version": version},
        })
    return items
