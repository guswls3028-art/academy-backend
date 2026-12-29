from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rest_framework.exceptions import ValidationError

from apps.domains.clinic.models import Session
from apps.domains.clinic.services.lifecycle import (
    build_session_change_notification_context,
    session_change_notice_student_ids,
)
from apps.domains.messaging.policy import SCHOOL_REPORT_MEMO, SCHOOL_REPORT_REQUEST_TRIGGER

CLINIC_SESSION_CHANGE_CONTEXT_SOURCE = "clinic_session_change"


class ManualContextSourceError(ValueError):
    pass


@dataclass(frozen=True)
class ManualContextSourceResult:
    student_ids: list[int]
    context: dict[str, Any]
    school_report_term: dict[str, Any] | None = None


def _parse_positive_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _clean_optional_text(value, *, max_length: int = 120) -> str:
    if not isinstance(value, str):
        return ""
    compact = " ".join(value.split())
    return compact[:max_length]


def resolve_manual_notification_context_source(
    *,
    tenant,
    trigger: str,
    context_source,
    actor=None,
) -> ManualContextSourceResult:
    if not isinstance(context_source, dict):
        raise ManualContextSourceError("context_source는 객체여야 합니다.")

    source_type = context_source.get("type")
    if source_type == "assignment_not_submitted":
        if trigger != source_type:
            raise ManualContextSourceError("과제 미제출 알림에만 사용할 수 있습니다.")
        from apps.support.messaging.assignment_not_submitted_dependencies import (
            missing_homework_assignments, missing_homework_target,
        )

        homework_id = context_source.get("homework_id")
        homework = missing_homework_target(tenant, homework_id) if type(homework_id) is int and homework_id > 0 else None
        if homework is None:
            raise ManualContextSourceError("현재 차시의 과제를 다시 선택해 주세요.")
        rows = missing_homework_assignments(tenant=tenant, homework=homework)
        return ManualContextSourceResult(
            sorted({row.enrollment.student_id for row in rows}),
            {"과제명": homework.title, "강의명": homework.session.lecture.title,
             "차시명": homework.session.title or homework.session.display_label},
        )

    if source_type in (SCHOOL_REPORT_REQUEST_TRIGGER, SCHOOL_REPORT_MEMO):
        if trigger != SCHOOL_REPORT_REQUEST_TRIGGER:
            raise ManualContextSourceError("학교 성적 취합 자료는 제출 요청에만 사용할 수 있습니다.")
        from apps.support.messaging.school_report_requests import (
            requested_today, school_report_preview_context, validate_memo,
        )

        try:
            term, student_ids, context = school_report_preview_context(tenant, context_source)
            source = term.as_dict()
            prior = requested_today(tenant, term, student_ids)
            if "reviewed_today_ids" in context_source:
                reviewed = context_source["reviewed_today_ids"]
                if (not isinstance(reviewed, list) or any(type(pk) is not int for pk in reviewed)
                        or {str(pk) for pk in reviewed} != set(prior)):
                    raise ValueError("오늘 알림톡을 요청한 학생이 바뀌었습니다. 명단을 다시 확인해 주세요.")
            source["prior_admissions"] = prior
            if source_type == SCHOOL_REPORT_MEMO:
                source["teacher_memo"] = validate_memo(context_source.get("teacher_memo"))
                if context_source.get("photo_only") is True:
                    source["photo_only"] = True
            elif "teacher_memo" in context_source:
                raise ManualContextSourceError("직접 작성을 선택한 뒤 문구를 입력해 주세요.")
        except ValidationError as exc:
            raise ManualContextSourceError("요청 대상 학생을 다시 선택해 주세요.") from exc
        except ValueError as exc:
            raise ManualContextSourceError(str(exc)) from exc
        return ManualContextSourceResult(student_ids, context, school_report_term=source)

    if source_type != CLINIC_SESSION_CHANGE_CONTEXT_SOURCE:
        raise ManualContextSourceError("지원하지 않는 context_source입니다.")
    if trigger != "clinic_reservation_changed":
        raise ManualContextSourceError("clinic_session_change는 클리닉 변경 알림에만 사용할 수 있습니다.")

    session_id = _parse_positive_int(context_source.get("session_id"))
    if session_id is None:
        raise ManualContextSourceError("context_source.session_id는 양의 정수여야 합니다.")

    try:
        session = Session.objects.get(pk=session_id, tenant=tenant)
    except Session.DoesNotExist as exc:
        raise ManualContextSourceError("클리닉 세션을 찾을 수 없습니다.") from exc

    context = build_session_change_notification_context(session=session, actor=actor)
    old_schedule = _clean_optional_text(context_source.get("old_schedule"))
    if old_schedule:
        context["클리닉기존일정"] = old_schedule

    return ManualContextSourceResult(
        student_ids=session_change_notice_student_ids(tenant=tenant, session=session),
        context=context,
    )
