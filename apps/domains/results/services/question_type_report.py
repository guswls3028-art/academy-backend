"""Staff-only item accuracy by catalog ID within a single assigned lecture roster."""

from rest_framework.exceptions import NotFound

from apps.domains.results.models import ResultItem
from apps.domains.results.services.exam_analysis_metrics import load_analysis_scores
from apps.domains.results.services.omr_subjective_completion import pending_omr_result_ids
from apps.domains.results.services.question_stats_service import _current_question_facts
from apps.domains.results.services.question_types import assignments
from apps.domains.results.utils.result_queries import latest_results_per_enrollment
from apps.support.results.question_type_dependencies import type_exam, type_questions, type_roster


_GRADED_SOURCES = {"manual", "manual_grid", "excel_import", "online", "omr", "omr_scan", "omr_manual"}


def is_graded_mark(source, status=None):
    return source in _GRADED_SOURCES and status != "NOT_SUBMITTED"


def _confirmed_marks(tenant, exam, roster, question_ids):
    latest = latest_results_per_enrollment(target_type="exam", target_id=exam.pk)
    rows = list(latest.filter(enrollment_id__in=roster.values("id")).select_related("attempt"))
    pending = pending_omr_result_ids(rows)
    rows = [
        row for row in rows if row.pk not in pending and (
            row.attempt_id is None or (
                row.attempt.exam_id == exam.pk and row.attempt.enrollment_id == row.enrollment_id
            )
        )
    ]
    scores = load_analysis_scores(results=rows, tenant=tenant, exam_maxima={exam.pk: exam.max_score})
    snapshots, attempts, legacy = {}, [], []
    for row in rows:
        score = scores[exam.pk, row.enrollment_id]
        if score.status != "DONE":
            continue
        first = score.initial.attempt_id
        if first is not None:
            attempts.append(first)
        elif row.attempt_id is None:
            legacy.append(row.enrollment_id)
        if row.attempt_id == first:
            snapshots[row.pk] = row.enrollment_id

    # Use only attributable first-sitting facts when the current snapshot is a retake.
    facts = _current_question_facts(
        exam_id=exam.pk, attempt_ids=attempts, legacy_enrollment_ids=legacy,
    ).filter(enrollment__tenant=tenant, question_id__in=question_ids)
    marks = {}
    for eid, qid, correct, source, status in facts.values_list(
        "enrollment_id", "question_id", "is_correct", "source", "meta__status",
    ):
        if is_graded_mark(source, status):
            marks[eid, qid] = correct
    # A pending written response must also suppress any older fact for that question.
    items = ResultItem.objects.filter(result_id__in=snapshots, question_id__in=question_ids)
    for rid, qid, correct, source in items.values_list("result_id", "question_id", "is_correct", "source"):
        key = snapshots[rid], qid
        if is_graded_mark(source):
            marks[key] = correct
        else:
            marks.pop(key, None)
    return marks


def _counts():
    return {"correct": 0, "wrong": 0, "graded": 0, "rate": None}


def type_report(tenant, exam_id, lecture_id, enrollment_id):
    exam = type_exam(tenant, exam_id, lecture_id=lecture_id)
    roster = type_roster(tenant, exam, lecture_id)
    if enrollment_id is not None and not roster.filter(pk=enrollment_id).exists():
        raise NotFound("이 시험과 강의에 배정된 수강생을 찾을 수 없습니다.")
    questions = type_questions(exam)
    definitions = {
        row.question_id: row.definition for row in assignments(exam).select_related("definition")
    }
    groups, question_types = {}, {}
    for q in questions:
        definition = definitions.get(q["id"])
        if definition is None:
            continue
        question_types[q["id"]] = definition.pk
        group = groups.setdefault(definition.pk, {
            "type_id": definition.pk, "subject": definition.subject, "unit": definition.unit,
            "name": definition.name, "question_numbers": [], "group": _counts(),
            "student": _counts() if enrollment_id is not None else None,
        })
        group["question_numbers"].append(q["number"])

    if question_types:
        marks = _confirmed_marks(tenant, exam, roster, list(question_types))
        for (eid, qid), correct in marks.items():
            row = groups[question_types[qid]]
            for scope in ("group", "student") if eid == enrollment_id else ("group",):
                counts = row[scope]
                counts["correct" if correct else "wrong"] += 1
                counts["graded"] += 1
        for row in groups.values():
            for counts in (row["group"], row["student"]):
                if counts and counts["graded"]:
                    counts["rate"] = round(100 * counts["correct"] / counts["graded"], 1)
    return {
        "lecture_id": lecture_id, "enrollment_id": enrollment_id,
        "unclassified_count": len(questions) - len(question_types), "items": list(groups.values()),
    }
