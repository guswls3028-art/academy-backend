"""Complete just the missing teacher scores of one current OMR."""
from copy import copy
from dataclasses import replace

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.http import Http404

from apps.domains.results.guards.score_edit_lease_guard import require_score_edit_scope_available_for_exam
from apps.domains.results.services.manual_exam_grading import (
    ManualExamGradingError, apply_manual_grading, plan_manual_grading,
)
from apps.support.results.grading_dependencies import lock_exam_submission_regrade_state
from apps.support.submissions.omr_grading_status import omr_batch_results


class PaperScoreConflict(ManualExamGradingError):
    pass


@transaction.atomic
def complete_paper_scores(*, exam, tenant, user_id, submission_id, expected_version, scores):
    require_score_edit_scope_available_for_exam(exam=exam, tenant=tenant)
    exam.refresh_from_db()
    if not exam.is_active or exam.tenant_id != tenant.id:
        raise Http404
    try:
        scan, result, absent = lock_exam_submission_regrade_state(
            submission_id=submission_id, exam_id=exam.id, tenant_id=tenant.id,
        )
    except ObjectDoesNotExist as exc:
        raise Http404 from exc

    def current_grade():
        return omr_batch_results(tenant_id=tenant.id, submissions={scan.id: scan}).get(scan.id)

    current = current_grade()
    if (absent or not result or not current or not current["missing_scores"]
            or current["expected_version"] != expected_version):
        raise PaperScoreConflict("성적이나 답안지가 변경됐습니다. 최신 점수를 다시 확인해 주세요.")
    missing = {str(q["question_id"]): q for q in current["missing_scores"]}
    if scores.keys() != missing.keys():
        raise ManualExamGradingError("비어 있는 문항의 점수만 모두 입력해 주세요.")
    for key, value in scores.items():
        cell = missing[key]
        if (type(value) not in (int, float) or not 0 <= value <= cell["max_score"]
                or round(value, 2) != value):
            raise ManualExamGradingError(
                f'{cell["number"]}번은 0~{cell["max_score"]:g}점까지 소수 둘째 자리로 입력해 주세요.'
            )

    # Reuse the official grid's validation, locks, history and projections.
    # Numeric paper scores are independent of the O/X entry preference.
    grid = copy(exam)
    grid.grading_mode = "mixed"
    grid.manual_grading_method = "score"
    items = list(result.items.all())
    if any(str(i.question_id) in missing for i in items):
        raise PaperScoreConflict("이미 기록된 점수가 있습니다. 채점표에서 확인해 주세요.")
    cells = {str(i.question_id): {"score": i.score} for i in items}
    cells.update({key: {"score": score} for key, score in scores.items()})
    plan = plan_manual_grading(exam=grid, tenant=tenant, payload={"rows": [{
        "enrollment_id": result.enrollment_id, "expected_version": result.updated_at.isoformat(),
        "attendance": "present", "cells": cells,
    }]})
    if not plan.can_apply or len(plan.rows) != 1:
        raise ManualExamGradingError("문항 또는 배점이 변경됐습니다. 채점표에서 답안을 확인해 주세요.")
    row = plan.rows[0]
    # Leave all previously recorded answers, partial credit and review flags untouched.
    plan.rows[0] = replace(row, marks={key: value for key, value in row.marks.items() if str(key) in missing})
    apply_manual_grading(plan=plan, user_id=user_id)
    updated = current_grade()
    if not updated or updated["grading_status"] != "completed":
        raise ManualExamGradingError("성적을 확정할 수 없어 저장을 취소했습니다. 답안지를 확인해 주세요.")
    return updated
