"""Projection and access rules for Jeongseongwon's isolated booklet review."""
import os
from datetime import date

from django.db.models import F, OuterRef, Subquery
from django.http import Http404
from django.utils import timezone

from apps.domains.homework_results.models import Homework, WeeklyOmrResponse
from apps.support.homework_results.weekly_omr_dependencies import weekly_omr_assignments


def weekly_omr_enabled(tenant):
    return getattr(tenant, "code", None) == "jeongseongwon-lab" and os.getenv("ACADEMY_RUNTIME_ENV") == "development"


def require_weekly_omr(request):
    if not weekly_omr_enabled(request.tenant):
        raise Http404


def assignments(tenant):
    return weekly_omr_assignments().filter(
        tenant=tenant, homework__tenant=tenant, homework__homework_type=Homework.HomeworkType.REGULAR,
        session_id=F("homework__session_id"), session__lecture__tenant=tenant, session__lecture__is_active=True,
        enrollment__tenant=tenant, enrollment__lecture_id=F("session__lecture_id"), enrollment__status="ACTIVE",
        enrollment__student__tenant=tenant, enrollment__student__deleted_at__isnull=True,
    ).exclude(homework__meta__removed_from_session_at__isnull=False)


def latest_responses():
    attempts = WeeklyOmrResponse.objects.filter(
        day_id=OuterRef("day_id"), enrollment_id=OuterRef("enrollment_id"),
    )
    return WeeklyOmrResponse.objects.filter(pk=Subquery(attempts.order_by("-attempt").values("pk")[:1])).annotate(
        first_submitted_at=Subquery(attempts.order_by("attempt").values("created_at")[:1]),
    )


def due_date(homework):
    value = (homework.meta or {}).get("due_date")
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def public_day(day):
    deadline = due_date(day.homework)
    return {
        "homework_id": day.homework_id, "title": day.homework.title,
        "week": day.week, "day": day.day, "first_number": day.first_number,
        "count": len(day.answer_key), "threshold": day.threshold, "online": day.online,
        "due_date": deadline, "past_due": bool(deadline and timezone.localdate() > deadline),
        "revision": day.updated_at.isoformat(),
    }


def question_types_for(day, first_number, count):
    """Keep labels bound to printed question numbers when an unanswered day is resized."""
    old = day.question_types or []
    return [
        old[number - day.first_number] if 0 <= number - day.first_number < len(old) else ""
        for number in range(first_number, first_number + count)
    ]


def result(day, entry):
    if not entry:
        return None
    matches = sum(a == b for a, b in zip(entry.choices, day.answer_key)) if entry.choices else None
    deadline = due_date(day.homework)
    first = getattr(entry, "first_submitted_at", entry.created_at)
    return {
        "mode": "photo" if entry.via_photo else "manual", "photo_id": entry.photo_id,
        "choices": entry.choices, "correct": matches, "attempt": entry.attempt,
        "achieved": matches * 100 >= day.threshold * len(day.answer_key) if matches is not None else None,
        "submitted_at": entry.created_at, "first_submitted_at": first, "late": bool(deadline and timezone.localdate(first) > deadline),
        "revision": entry.updated_at.isoformat(),
    }
