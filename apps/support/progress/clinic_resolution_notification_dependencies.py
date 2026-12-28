"""Build a notice from the committed assessment, never a clinic booking ID."""
from __future__ import annotations

from apps.core.services.jsw_academy import jsw_enabled
import logging
from decimal import Decimal

from django.db.models import F
from django.utils import timezone

logger = logging.getLogger(__name__)


def _title(value):
    # Keep the result readable even for long, multi-line assessment titles.
    value = " ".join(str(value or "").split()).replace("#{", "# {")
    return value[:119] + "…" if len(value) > 120 else value


def _score(value):
    return format(Decimal(str(value)).normalize(), "f")


def _result_context(link):
    from apps.domains.exams.models import Exam
    from apps.domains.homework_results.models import Homework
    from apps.domains.results.models.exam_attempt import ExamAttempt

    tenant_id = link.enrollment.tenant_id
    evidence = link.resolution_evidence or {}
    kind, source_id = link.source_type, link.source_id
    if not kind:
        meta = link.meta or {}
        for legacy_kind in ("exam", "homework"):
            key = f"{legacy_kind}_id"
            if evidence.get(key) or meta.get(key):
                kind, source_id = legacy_kind, evidence.get(key) or meta[key]
                break

    subject = "차시 보충"
    if kind == "exam":
        exam = Exam.objects.get(pk=source_id, tenant_id=tenant_id, sessions=link.session_id)
        subject = f"시험 · {_title(exam.title) or '제목 없음'}"
    elif kind == "homework":
        hw = Homework.objects.get(pk=source_id, tenant_id=tenant_id, session_id=link.session_id)
        subject = f"과제 · {_title(hw.title) or '제목 없음'}"

    result = {
        "EXAM_PASS": "시험 통과",
        "HOMEWORK_PASS": "과제 통과",
        "MANUAL_OVERRIDE": "선생님 확인으로 보충 완료",
        "WAIVED": "보충 면제",
    }[link.resolution_type]
    if link.resolution_type == "EXAM_PASS" and evidence.get("attempt_id"):
        attempt = ExamAttempt.objects.get(
            pk=evidence["attempt_id"], enrollment_id=link.enrollment_id,
            exam_id=source_id, exam__tenant_id=tenant_id,
        )
        if attempt.is_retake:
            result = "재시험 통과"

    lecture = _title(link.enrollment.lecture.title) or "강좌"
    session = _title(link.session.title) or f"{link.session.order}차시"
    lines = [lecture, session, subject, f"처리 결과 · {result}"]
    if link.resolution_type in {"EXAM_PASS", "HOMEWORK_PASS"}:
        if evidence.get("score") is not None:
            score = _score(evidence["score"])
            if evidence.get("max_score"):
                score += f"/{_score(evidence['max_score'])}"
            lines.append(f"점수 · {score}점")
        lines.append("이 항목의 보충이 완료됐습니다.")

    when = timezone.localtime(link.resolved_at)
    return {
        "강의명": lecture, "차시명": session,
        "클리닉명": lecture, "클리닉합불": result,
        "장소": "방문 일정 안내 아님",
        "날짜": f"처리일 {when:%Y-%m-%d}",
        "시간": f"처리 시각 {when:%H:%M}",
        "_clinic_result": "\n".join(lines),
        "_domain_object_id": f"clinic_link:{link.pk}:{link.resolved_at:%Y%m%d%H%M%S%f}:{link.resolution_type}",
    }


def send_clinic_resolution_notification(
    *, link_id: int, enrollment_id: int, resolved_at, resolution_type: str,
) -> None:
    from apps.domains.messaging.services import send_event_notification
    from apps.domains.progress.models import ClinicLink

    link = (
        ClinicLink.objects.select_related(
            "session", "enrollment__student", "enrollment__tenant", "enrollment__lecture",
        ).filter(
            pk=link_id, enrollment_id=enrollment_id,
            tenant_id=F("enrollment__tenant_id"),
            resolved_at=resolved_at, resolution_type=resolution_type,
            enrollment__student__tenant_id=F("enrollment__tenant_id"),
            enrollment__lecture__tenant_id=F("enrollment__tenant_id"),
            session__lecture_id=F("enrollment__lecture_id"),
        ).first()
    )
    if not link or not link.resolved_at:
        return

    context = _result_context(link)
    targets = ("student",) if jsw_enabled(link.enrollment.tenant) else ("parent", "student")
    for send_to in targets:
        try:
            send_event_notification(
                tenant=link.enrollment.tenant,
                trigger="clinic_result_notification",
                student=link.enrollment.student,
                send_to=send_to,
                context=context,
            )
        except Exception:
            logger.exception("clinic_result_notification failed link=%s recipient=%s", link_id, send_to)
