from __future__ import annotations

from decimal import Decimal
from hashlib import sha256
from typing import Any

from academy.domain.omr import OMRQuestionContract, OMRSheetContract
from apps.domains.assets.omr.services.meta_generator import (
    build_essay_score_grid_metadata,
    build_objective_template_meta,
    essay_score_mark_availability,
)


_CHOICE_LABELS = {"1", "2", "3", "4", "5"}
_NOT_LOADED = object()


def build_omr_sheet_contract(*, sheet, exam=None, n_choices: int = 5) -> OMRSheetContract:
    requested_exam = exam or getattr(sheet, "exam", None)
    template_exam = _resolve_template_exam(requested_exam)
    questions = _load_sheet_questions(sheet)
    counts = _resolve_counts(
        sheet=sheet,
        template_exam=template_exam,
        questions=questions,
    )
    return _build_contract(sheet, template_exam, questions, counts, n_choices, requested_exam)


def build_omr_sheet_contract_from_data(
    *, sheet, template_exam, questions: list, answers, n_choices: int = 5, exam=None,
) -> OMRSheetContract:
    """Use the same shape rules with explicitly loaded, request-local inputs."""
    counts = _resolve_counts(
        sheet=sheet, template_exam=template_exam, questions=questions, answers=answers,
    )
    return _build_contract(sheet, template_exam, questions, counts, n_choices, exam or template_exam)


def _build_contract(sheet, template_exam, questions, counts, n_choices, requested_exam):
    total, choice_count, essay_count, source = counts
    question_contracts = _build_question_contracts(
        questions=questions,
        total_questions=total,
        choice_count=choice_count,
        use_explicit_kinds=source == "question_types",
    )
    choice_numbers = [q.number for q in question_contracts if q.kind == "choice"]
    template_meta = build_objective_template_meta(
        question_count=choice_count,
        n_choices=n_choices,
        choice_question_numbers=choice_numbers,
    )
    essay_marks = _essay_score_mark_numbers(
        sheet=sheet,
        exam=requested_exam,
        question_contracts=question_contracts,
        choice_count=choice_count,
    )
    if essay_marks:
        template_meta.update(build_essay_score_grid_metadata(
            choice_numbers=choice_numbers, essay_numbers=essay_marks,
        ))
    return OMRSheetContract(
        sheet_id=getattr(sheet, "id", None),
        exam_id=getattr(getattr(sheet, "exam", None), "id", None),
        template_exam_id=getattr(template_exam, "id", None),
        total_questions=total,
        choice_count=choice_count,
        essay_count=essay_count,
        n_choices=n_choices,
        shape_source=source,
        questions=tuple(question_contracts),
        template_meta=template_meta,
    )


def supports_essay_score_marks(exam) -> bool:
    return getattr(exam, "grading_mode", None) in {"choice", "mixed", "written"}


def essay_score_marks_scan_shape(contract: OMRSheetContract) -> str:
    """Identify print geometry independently of scores and the print setting."""
    return sha256(repr((
        contract.layout_version,
        contract.choice_count,
        contract.objective_question_numbers,
        contract.essay_question_numbers,
    )).encode("ascii")).hexdigest()


def _essay_score_mark_numbers(*, sheet, exam, question_contracts, choice_count) -> list[int] | None:
    """Essay rows that carry a teacher score strip, or None when not printed.

    The strip is printed only when the sheet opted in and every essay row fits;
    otherwise the meta and fingerprint stay exactly as before.
    """
    if not getattr(sheet, "essay_score_marks", False) or not supports_essay_score_marks(exam):
        return None
    essays = [q for q in question_contracts if q.kind == "essay"]
    availability = essay_score_mark_availability(
        question_count=choice_count,
        essay_count=len(essays),
        essay_max_scores=[q.score for q in essays],
    )
    if not availability["available"]:
        return None
    return [q.number for q in essays]


def _resolve_template_exam(exam):
    if exam is None:
        return None
    from apps.domains.exams.services.template_resolver import resolve_template_exam

    return resolve_template_exam(exam)


def _load_sheet_questions(sheet) -> list:
    from apps.domains.exams.models import ExamQuestion

    return list(
        ExamQuestion.objects.filter(sheet=sheet)
        .only("id", "number", "score", "question_kind")
        .order_by("number")
    )


def _resolve_counts(*, sheet, template_exam, questions: list, answers=_NOT_LOADED) -> tuple[int, int, int, str]:
    max_question_number = max((int(getattr(q, "number", 0) or 0) for q in questions), default=0)
    total = max(int(getattr(sheet, "total_questions", 0) or 0), max_question_number)
    explicit_kinds = {
        int(question.number): question.question_kind
        for question in questions
        if getattr(question, "question_kind", None) in {"choice", "essay"}
    }
    if total > 0 and set(explicit_kinds) == set(range(1, total + 1)):
        choice_count = sum(kind == "choice" for kind in explicit_kinds.values())
        return total, choice_count, total - choice_count, "question_types"

    stored_choice = int(getattr(sheet, "choice_count", 0) or 0)
    stored_essay = int(getattr(sheet, "essay_count", 0) or 0)

    if stored_choice or stored_essay:
        choice_count = stored_choice
        essay_count = stored_essay
        if total == 0:
            total = choice_count + essay_count
        if choice_count and not essay_count:
            essay_count = max(0, total - choice_count)
        elif essay_count and not choice_count:
            choice_count = max(0, total - essay_count)
        total, choice_count, essay_count = _normalize_counts(
            total=total,
            choice_count=choice_count,
            essay_count=essay_count,
            prefer_unknown_as_essay=True,
        )
        return total, choice_count, essay_count, "sheet"

    inferred = _infer_choice_count_from_answer_key(
        sheet=sheet,
        template_exam=template_exam,
        questions=questions,
        answers=answers,
    )
    if inferred is not None:
        total, choice_count, essay_count = _normalize_counts(
            total=total,
            choice_count=inferred,
            essay_count=max(0, total - inferred),
            prefer_unknown_as_essay=True,
        )
        return total, choice_count, essay_count, "answer_key"

    total, choice_count, essay_count = _normalize_counts(
        total=total,
        choice_count=total,
        essay_count=0,
        prefer_unknown_as_essay=False,
    )
    return total, choice_count, essay_count, "legacy_total"


def _normalize_counts(
    *,
    total: int,
    choice_count: int,
    essay_count: int,
    prefer_unknown_as_essay: bool,
) -> tuple[int, int, int]:
    total = max(0, int(total or 0))
    choice_count = max(0, int(choice_count or 0))
    essay_count = max(0, int(essay_count or 0))

    if total == 0:
        total = choice_count + essay_count
    if total == 0:
        return 0, 0, 0

    if choice_count + essay_count > total:
        essay_count = max(0, total - choice_count)
    if choice_count + essay_count < total:
        remainder = total - (choice_count + essay_count)
        if prefer_unknown_as_essay:
            essay_count += remainder
        else:
            choice_count += remainder
    return total, choice_count, essay_count


def _infer_choice_count_from_answer_key(*, sheet, template_exam, questions: list, answers=_NOT_LOADED) -> int | None:
    try:
        from apps.domains.exams.models import AnswerKey

        if answers is _NOT_LOADED:
            answer_key = AnswerKey.objects.filter(exam=template_exam).order_by("id").first()
            answers = answer_key.answers if answer_key else None
        if not isinstance(answers, dict) or not questions:
            return None

        last_choice_number = 0
        seen_non_choice = False
        for question in questions:
            raw = answers.get(str(question.id))
            if raw is None or str(raw).strip() == "":
                return None
            if _is_choice_answer(raw):
                if seen_non_choice:
                    return None
                last_choice_number = int(question.number)
                continue
            seen_non_choice = True

        if seen_non_choice:
            return last_choice_number
    except Exception:
        return None
    return None


def permits_binary_sheet(*, exam, tenant, choices, essays) -> bool:
    """Reduced symbols must still express every saved answer."""
    from apps.domains.exams.models import AnswerKey
    from apps.domains.results.services.answer_matching import correct_answer_sets
    from apps.support.omr.document_dependencies import resolve_template_exam_for_tenant

    try:
        template = resolve_template_exam_for_tenant(exam, tenant)
    except ValueError:
        return False
    sheet = getattr(template, "sheet", None)
    if not sheet or not choices:
        return False
    contract = build_omr_sheet_contract(sheet=sheet, exam=exam)
    if (
        tuple(contract.objective_question_numbers) != choices
        or tuple(contract.essay_question_numbers) != essays
    ):
        return False
    answers = AnswerKey.objects.filter(exam=template).values_list("answers", flat=True).first()
    if not isinstance(answers, dict):
        return False
    for question in contract.questions:
        if question.kind != "choice":
            continue
        key = str(question.exam_question_id)
        if not question.exam_question_id or key not in answers:
            return False
        allowed = correct_answer_sets(answers[key])
        if not allowed or any(group not in ({"1"}, {"2"}) for group in allowed):
            return False
    return True


def _is_choice_answer(value: Any) -> bool:
    from apps.domains.results.services.answer_matching import correct_answer_sets

    answer_sets = correct_answer_sets(value)
    if not answer_sets:
        return False
    return all(token in _CHOICE_LABELS for answer_set in answer_sets for token in answer_set)


def _build_question_contracts(
    *,
    questions: list,
    total_questions: int,
    choice_count: int,
    use_explicit_kinds: bool,
) -> list[OMRQuestionContract]:
    by_number = {int(getattr(question, "number", 0) or 0): question for question in questions}
    contracts: list[OMRQuestionContract] = []
    for number in range(1, total_questions + 1):
        question = by_number.get(number)
        contracts.append(
            OMRQuestionContract(
                number=number,
                exam_question_id=getattr(question, "id", None) if question is not None else None,
                kind=(
                    question.question_kind
                    if use_explicit_kinds and question is not None
                    else ("choice" if number <= choice_count else "essay")
                ),
                score=_score_to_float(getattr(question, "score", None)),
            )
        )
    return contracts


def _score_to_float(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
