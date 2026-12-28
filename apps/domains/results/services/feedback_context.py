"""Prepare editable context locally. Never call the model or return a student's answers here."""
from collections import defaultdict

from apps.core.services.jsw_academy import jsw_enabled, question_fields
from apps.domains.results.models import (
    ExamQuestionTypeAssignment, Result, ResultItem, ReviewExamReportProfile,
)
from apps.domains.results.services.exam_analysis_metrics import load_analysis_scores
from apps.domains.results.services.omr_subjective_completion import pending_omr_result_ids
from apps.domains.results.services.question_type_report import _GRADED_SOURCES
from apps.shared.contracts.teacher_draft import contains_contact
from apps.support.results.question_type_dependencies import feedback_exams, type_exam


def _confirmed(tenant, enrollment_id, exams):
    rows = list(Result.objects.filter(
        target_type="exam", target_id__in=exams, enrollment_id=enrollment_id, enrollment__tenant=tenant,
    ).select_related("attempt"))
    pending = pending_omr_result_ids(rows)
    scores = load_analysis_scores(results=rows, tenant=tenant, exam_maxima={k: e.max_score for k, e in exams.items()})
    return {
        r.pk: r.target_id for r in rows
        if r.pk not in pending and scores[r.target_id, enrollment_id].status == "DONE"
        and scores[r.target_id, enrollment_id].initial.attempt_id == r.attempt_id
        and (not r.attempt_id or (r.attempt.exam_id == r.target_id and r.attempt.enrollment_id == enrollment_id))
    }


def feedback_context(tenant, exam_id, enrollment_id):
    exam = type_exam(tenant, exam_id)
    earlier = feedback_exams(tenant, exam, enrollment_id)
    exams = {e.pk: e for e in [exam, *earlier]}
    confirmed = _confirmed(tenant, enrollment_id, exams)
    empty = {"history": [], "references": []}
    if exam_id not in confirmed.values():
        return empty
    structures = {k: e.effective_structure_exam_id for k, e in exams.items()}
    by_type = {(e, q): ("catalog", kind) for e, q, kind in ExamQuestionTypeAssignment.objects.filter(
        exam_id__in=exams, definition__tenant=tenant, question__sheet__exam__tenant=tenant,
    ).values_list("exam_id", "question_id", "definition_id")}
    if jsw_enabled(tenant):
        for eid, labels in ReviewExamReportProfile.objects.filter(
            exam_id__in=exams, enabled=True,
        ).values_list("exam_id", "question_types"):
            if not isinstance(labels, dict):
                continue
            for qid, label in labels.items():
                if isinstance(label, str) and len(qid) <= 20 and qid.isdecimal() and question_fields(label)[0].strip():
                    by_type.setdefault((eid, int(qid)), ("review", question_fields(label)[0].strip()))

    current = defaultdict(list)
    previous = defaultdict(list)
    review = {}
    items = ResultItem.objects.filter(
        result_id__in=confirmed, question__sheet__exam__tenant=tenant, source__in=_GRADED_SOURCES,
        max_score__gt=0,
    ).values_list("result_id", "question_id", "question__number", "question__sheet__exam_id",
                  "is_correct", "score", "max_score").order_by("question__number")
    for rid, qid, number, sheet_exam, correct, earned, maximum in items:
        eid = confirmed[rid]
        if sheet_exam != structures[eid] or not 0 <= earned <= maximum:
            continue
        kind = by_type.get((eid, qid))
        status = "partial" if 0 < earned < maximum else "correct" if correct else "wrong"
        if eid == exam_id:
            if kind:
                current[kind].append(number)
            if status != "correct":
                review[qid] = number
        elif kind:
            previous[kind].append((eid, status))
    history = []
    for kind, numbers in current.items():
        matches = previous[kind]
        if matches:
            history.append({
                "numbers": numbers, "exams": len({e for e, _ in matches}),
                **{s: sum(status == s for _, status in matches) for s in ("correct", "partial", "wrong")},
            })
    # Pull only teacher-authored text attached to an exact missed question, never other uploads.
    references = []
    budget = 1800
    for qid, value in ResultItem.objects.filter(
        result_id__in=[rid for rid, eid in confirmed.items() if eid == exam_id],
        question_id__in=review, question__explanation__source="manual",
    ).order_by("question__number").values_list("question_id", "question__explanation__text"):
        text = value.strip()
        if not text or contains_contact(text) or "://" in text:
            continue
        line = f"{review[qid]}번 · {text}"
        if len(line) <= budget:
            references.append(line)
            budget -= len(line) + 1
    return {"history": history, "references": references}
