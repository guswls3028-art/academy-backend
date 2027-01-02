"""Resolve the workbook policy once per grading operation, never per slot."""
from django.core.exceptions import ValidationError

from academy.domain.tools.workbook_answers import WorkbookKey, has_workbook_label, parse_workbook_key
from apps.core.services.jsw_academy import jsw_enabled


def workbook_keys(exam, answers) -> dict[int, WorkbookKey]:
    if not isinstance(answers, dict):
        return {}
    labeled = {int(k): v for k, v in answers.items()
               if str(k).isdigit() and has_workbook_label(v)}
    if not labeled or not jsw_enabled(exam.tenant):
        return {}
    parsed = {}
    for qid, value in labeled.items():
        key = parse_workbook_key(value)
        if not key:
            raise ValidationError("주간지 정답 형식을 확인해 주세요.", code="answer_key")
        parsed[qid] = key
    return parsed


def validate_key_edit(exam, previous, answers, *, reviewed_choice_count=None):
    """An edit may change accepted terms but cannot silently reassign existing slots."""
    from rest_framework.exceptions import ValidationError as RequestError

    previous = previous or {}
    candidates = {str(k) for data in (previous, answers) for k, v in data.items()
                  if has_workbook_label(v)}
    if not candidates or not jsw_enabled(exam.tenant):
        return
    # Review uses confirmed numbers before questions exist. Later edits use persisted IDs.
    if reviewed_choice_count is not None:
        allowed = {str(n) for n in range(1, reviewed_choice_count + 1)}
    else:
        from apps.support.omr.score_shape import get_exam_score_shape

        shape = get_exam_score_shape(exam)
        allowed = {str(qid) for qid, kind in shape.question_kind_by_id.items() if kind == "choice"}
    if not candidates <= allowed:
        raise RequestError({"answers": "주간지 자동 채점 문항은 현재 시험의 선택형 범위에 포함해 주세요."})
    for qid in candidates:
        old = parse_workbook_key(previous.get(qid))
        new = parse_workbook_key(answers.get(qid))
        if not new or (old and old.answer_format != new.answer_format):
            raise RequestError({"answers": "주간지 정답의 유형, 순서와 칸 수를 확인해 주세요."})
