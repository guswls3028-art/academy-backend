"""First-sitting choice marks, with separate staff and student disclosure rules."""

from apps.domains.results.models import ExamChoicePublication, ResultItem
from apps.domains.results.services.answer_matching import student_answer_set
from apps.domains.results.services.exam_analysis_metrics import load_analysis_scores
from apps.domains.results.services.omr_subjective_completion import pending_omr_result_ids
from apps.domains.results.services.question_stats_service import _current_question_facts
from apps.domains.results.utils.result_queries import latest_results_per_enrollment
from apps.support.omr.score_shape import get_exam_score_shape
from apps.support.results.exam_policy_dependencies import exam_has_linked_lecture
from apps.support.results.review_exam_dependencies import scoped_results


def choice_publication(*, tenant, exam, lecture_id):
    return ExamChoicePublication.objects.filter(
        exam=exam, exam__tenant=tenant, lecture_id=lecture_id,
        lecture__tenant=tenant, lecture__is_system=False,
    ).first()


def _initial_marks(*, tenant, exam, lecture_id, question_ids):
    # The same published first-sitting policy as the lecture analysis. A
    # representative retake snapshot cannot be used as a first-sitting answer.
    latest = latest_results_per_enrollment(target_type="exam", target_id=exam.pk)
    results = list(scoped_results(latest, tenant, lecture_id))
    pending = pending_omr_result_ids(results)
    results = [
        row for row in results if row.pk not in pending and (
            row.attempt_id is None or
            (row.attempt.exam_id == exam.pk and row.attempt.enrollment_id == row.enrollment_id)
        )
    ]
    scores = load_analysis_scores(results=results, tenant=tenant, exam_maxima={exam.pk: exam.max_score})
    initial, legacy, snapshots = [], [], {}
    for row in results:
        score = scores[exam.pk, row.enrollment_id]
        if score.status != "DONE":
            continue
        first_id = score.initial.attempt_id
        if first_id is not None:
            initial.append(first_id)
        elif row.attempt_id is None:
            legacy.append(row.enrollment_id)
        if row.attempt_id == first_id:
            snapshots[row.pk] = row.enrollment_id
    marks = {}
    facts = _current_question_facts(
        exam_id=exam.pk, attempt_ids=initial, legacy_enrollment_ids=legacy,
    ).filter(question_id__in=question_ids, enrollment__tenant=tenant, enrollment__lecture_id=lecture_id)
    for eid, qid, answer, source, meta in facts.values_list(
        "enrollment_id", "question_id", "answer", "source", "meta",
    ):
        marks[eid, qid] = answer, source, meta
    # Some older first results have only a ResultItem snapshot.
    items = ResultItem.objects.filter(result_id__in=snapshots, question_id__in=question_ids)
    for rid, qid, answer, source in items.values_list("result_id", "question_id", "answer", "source"):
        marks.setdefault((snapshots[rid], qid), (answer, source, None))
    return marks


def choice_items(*, tenant, exam, lecture_id):
    if exam.template_exam_id and exam.template_exam.tenant_id != tenant.pk:
        return []
    shape = get_exam_score_shape(exam)
    rows = {
        qid: {
            "question_id": qid, "question_number": number, "respondents": 0,
            "marks": [0, 0, 0, 0, 0], "blank": 0, "multiple": 0, "other": 0,
        }
        for qid, number in shape.question_number_by_id.items()
        if shape.question_kind(qid) == "choice"
    }
    if not rows:
        return []
    marks = _initial_marks(tenant=tenant, exam=exam, lecture_id=lecture_id, question_ids=list(rows))
    for (_, qid), (answer, source, meta) in marks.items():
        if source in {"online_pending", "manual_not_submitted", "excel_import"}:
            continue
        # A correctness-only mark has no evidence of what was selected.
        if not answer.strip() and (
            source == "manual_grid" or
            (source == "manual" and not (isinstance(meta, dict) and "previous_answer" in meta))
        ):
            continue
        row = rows[qid]
        row["respondents"] += 1
        selected = student_answer_set(answer)
        if not answer.strip():
            row["blank"] += 1
        elif not selected or not selected.issubset({"1", "2", "3", "4", "5"}):
            row["other"] += 1
        else:
            if len(selected) > 1:
                row["multiple"] += 1
            for choice in selected:
                row["marks"][int(choice) - 1] += 1
    return sorted(rows.values(), key=lambda row: row["question_number"])


def _safe_for_students(row, cohort_size):
    size = row["respondents"]
    if size < 5 or size > cohort_size:
        return False
    # Hide the entire question, since a missing cell or its complement could
    # otherwise be reconstructed from the denominator and the other counts.
    cells = [*row["marks"], row["blank"], row["multiple"], row["other"]]
    return all(value not in (1, size - 1) for value in cells)


def student_choice_analysis(*, tenant, exam, enrollment, answers_visible, rank_info):
    hidden = {"grade_boundaries": [], "items": []}
    if not (
        answers_visible and exam.student_results_published
        and exam.student_rank_published and exam.student_cohort_size_published
        and enrollment.tenant_id == tenant.pk and enrollment.lecture.tenant_id == tenant.pk
    ):
        return hidden
    publication = choice_publication(tenant=tenant, exam=exam, lecture_id=enrollment.lecture_id)
    if not publication or not publication.published or publication.reviewed_max_score != exam.max_score:
        return hidden
    if not exam_has_linked_lecture(tenant=tenant, exam_id=exam.pk, lecture_id=enrollment.lecture_id):
        return hidden
    size = rank_info.get("cohort_size") or 0
    items = choice_items(tenant=tenant, exam=exam, lecture_id=enrollment.lecture_id) if size >= 5 else []
    return {
        "grade_boundaries": publication.grade_boundaries,
        "items": [row for row in items if _safe_for_students(row, size)],
    }
