"""Staff-only, current-attempt scores for tenant-scoped OMR upload progress."""
from hashlib import sha256

from django.db.models import F

from apps.domains.exams.models import ExamQuestion
from apps.domains.results.models import ExamResult, Result
from apps.domains.results.services.omr_subjective_completion import (
    omr_subjective_completion_states,
)


def _reason(read, maximum):
    if not read or read.get("status") == "no_score_area":
        return "unread"
    if read.get("status") == "blank":
        return "blank"
    score = read.get("score")
    if type(score) in (int, float) and not 0 <= score <= maximum:
        return "out_of_range"
    return "check"


def _missing_scores(state, questions, submission):
    required = [questions.get(pk) for pk in state.required_question_ids]
    if any(q is None or not q.score or q.score <= 0 for q in required):
        return []
    # Diagnostics explain why a cell needs review. Never use meta to award points.
    raw = submission.meta or {}
    for key in ("ai_result", "result", "essay_scores"):
        raw = raw.get(key) if isinstance(raw, dict) else None
    reads = {
        str(r.get("question_number")): r for r in raw if isinstance(r, dict)
    } if isinstance(raw, list) else {}
    return [
        {"question_id": q.id, "number": q.number, "essay_index": index,
         "max_score": float(q.score), "reason": _reason(reads.get(str(q.number)), q.score)}
        for index, q in enumerate(sorted(required, key=lambda q: q.number), start=1)
        if q.pk not in state.completed_question_ids
    ]


def omr_batch_results(*, tenant_id: int, submissions: dict) -> dict:
    if not submissions:
        return {}
    results = list(Result.objects.filter(
        target_type="exam", enrollment__tenant_id=tenant_id,
        enrollment__student__tenant_id=tenant_id,
        attempt__submission_id__in=submissions,
    ).annotate(student_name=F("enrollment__student__name"), attempt_status=F("attempt__meta__status")))
    finalized = set(ExamResult.objects.filter(
        submission_id__in=submissions, submission__tenant_id=tenant_id,
        submission__target_type="exam", exam_id=F("submission__target_id"),
        exam__tenant_id=tenant_id, status=ExamResult.Status.FINAL,
    ).values_list("submission_id", flat=True))
    states = omr_subjective_completion_states(results)
    pending_ids = {
        pk for state in states.values() if state.scope_valid and not state.subjective_complete
        for pk in state.required_question_ids
    }
    questions = ExamQuestion.objects.filter(sheet__exam__tenant_id=tenant_id).only(
        "id", "number", "score",
    ).in_bulk(pending_ids) if pending_ids else {}
    scores = {}
    for row in results:
        state = states[row.pk]
        scan = submissions.get(state.submission_id)
        if (not state.is_omr or not state.scope_valid or not scan or scan.status != "done"
                or scan.enrollment_id != row.enrollment_id or scan.target_id != row.target_id
                or row.attempt_status == "NOT_SUBMITTED" or state.objective_pending
                or state.manual_review_required):
            continue
        pending = not state.subjective_complete
        if not pending and state.submission_id not in finalized:
            continue
        missing = _missing_scores(state, questions, scan) if pending else []
        has_essay_score = state.required_question_ids and (
            not pending or state.required_question_ids & state.completed_question_ids
        )
        # Bind corrections to this exact scan, grade and missing question layout.
        version = (scan.id, scan.updated_at.isoformat(), row.id, row.updated_at.isoformat(), missing)
        scores[scan.id] = {
            "student_name": row.student_name, "enrollment_id": row.enrollment_id,
            "grading_status": "subjective_pending" if pending else "completed",
            "objective_score": row.objective_score,
            "subjective_score": round(row.total_score - row.objective_score, 2) if has_essay_score else None,
            "total_score": None if pending else row.total_score,
            "max_score": row.max_score,
            "pending_count": len(state.required_question_ids - state.completed_question_ids) if pending else 0,
            "pending_numbers": [cell["number"] for cell in missing],
            "missing_scores": missing,
            "expected_version": sha256(repr(version).encode()).hexdigest() if missing else None,
        }
    return scores
