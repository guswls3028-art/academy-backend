"""Student-home suggestions. A prompt grants neither a seat nor permission to book."""

from datetime import time, timedelta

from django.db import transaction
from django.db.models import Max, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import ValidationError

from apps.support.clinic.booking_targets import open_targets

from ..booking_cutoff import booking_window_state, student_booking_status
from ..models import Session, SessionParticipant
from .booking_limits import booking_availability_for_session


def _version(*parts):
    return salted_hmac("clinic.booking-prompt", repr(parts), algorithm="sha256").hexdigest()


def _available(tenant, session):
    if not timezone.localdate() <= session.date <= timezone.localdate() + timedelta(days=60):
        return set()
    if booking_window_state(session) != "open":
        return set()
    targeted = {lecture.pk for lecture in session.target_lectures.all()}
    free = set()
    for row in booking_availability_for_session(tenant=tenant, session=session)["slots"]:
        if not row["remaining_capacity"]:
            continue
        start = end = None
        if session.booking_mode == "time_range":
            start, end = time.fromisoformat(row["start_time"]), time.fromisoformat(row["end_time"])
        try:
            student_booking_status(tenant, session, start, end)
        except ValidationError:
            continue
        if not session.lecture_limits:
            return targeted or None
        free.update(int(pk) for pk, count in row["lecture_remaining"].items() if count)
    return free


def _session(tenant, pk, *, lock=False):
    qs = Session.objects.filter(tenant=tenant, pk=pk if 0 < pk < 2**63 else 0).prefetch_related("target_lectures")
    return qs.select_for_update() if lock else qs


def _rows(tenant, session, *, selected=None, student=None, links=None):
    lectures = _available(tenant, session)
    if lectures == set():
        return []
    if links is None:
        links = open_targets(tenant, selected=selected, lecture_ids=lectures)
    if not links:
        return []
    students = {link.enrollment.student_id for link in links}
    participants = SessionParticipant.objects.filter(tenant=tenant, student_id__in=students)
    active = set(participants.filter(
        Q(session__date__gte=timezone.localdate()) | Q(session__isnull=True, requested_date__gte=timezone.localdate()),
        status__in=["pending", "booked"],
    ).values_list("student_id", flat=True))
    last_booking = {row["student_id"]: row for row in participants.values("student_id").annotate(
        created=Max("created_at"), changed=Max("status_changed_at"),
    )}
    result = []
    for link in links:
        who = link.enrollment.student
        if who.pk in active or (student and student.pk != who.pk):
            continue
        if lectures is not None and link.enrollment.lecture_id not in lectures:
            continue
        if (session.target_grade and who.grade != session.target_grade) or (
            session.target_school_type and who.school_type != session.target_school_type
        ):
            continue
        state = _version(
            tenant.pk, who.pk, who.user_id, link.pk, link.cycle_no, link.enrollment_id, link.session_id,
            link.source_type, link.source_id, link.updated_at, session.pk, session.updated_at, last_booking.get(who.pk),
        )
        prompt = link.booking_prompt if isinstance(link.booking_prompt, dict) else {}
        current = prompt.get("active") is True and prompt.get("state") == state
        result.append((link, {
            "id": link.pk, "student_id": who.pk, "name": who.name, "lecture": link.enrollment.lecture.title,
            "requested": current, "version": _version(state, prompt.get("revision")),
        }, state))
    return result


def preview(tenant, session_id):
    session = get_object_or_404(_session(tenant, session_id))
    return {"items": [row for _, row, _ in _rows(tenant, session)]}


@transaction.atomic
def change(tenant, session_id, *, selections, active, actor):
    session = get_object_or_404(_session(tenant, session_id, lock=True))
    selected = {row["id"]: row["version"] for row in selections}
    if not selected or len(selected) != len(selections):
        raise ValidationError("대상자를 중복 없이 선택해 주세요.")
    rows = _rows(tenant, session, selected=selected)
    applied = unchanged = 0
    now = timezone.now()
    writes = []
    for link, row, state in rows:
        if row["requested"] == active:
            unchanged += 1
            continue
        if selected[link.pk] != row["version"]:
            continue
        # Save a new revision even when a notice is withdrawn to prevent stale replays.
        link.booking_prompt = {
            "active": active, "session_id": session_id, "state": state, "at": now.isoformat(), "actor": actor.pk,
            "revision": _version(state, row["version"], now),
        }
        writes.append(link)
        applied += 1
    if writes:
        # Do not modify the source assessment or reset its resolution/version timestamps.
        type(writes[0]).objects.bulk_update(writes, ["booking_prompt"], batch_size=100)
    return {"applied": applied, "unchanged": unchanged, "skipped": len(selected) - applied - unchanged}


def student_prompt(tenant, student):
    links = open_targets(tenant, student=student)
    by_session = {}
    for link in links:
        value = link.booking_prompt
        if isinstance(value, dict) and value.get("active") is True:
            pk = value.get("session_id")
            if type(pk) is int and 0 < pk < 2**63:
                by_session.setdefault(pk, []).append(link)
    if not by_session:
        return None
    sessions = Session.objects.filter(
        tenant=tenant, pk__in=by_session, date__gte=timezone.localdate(),
    ).prefetch_related("target_lectures").order_by("date", "start_time", "pk")
    for session in sessions:
        rows = _rows(tenant, session, student=student, links=by_session[session.pk])
        if any(row["requested"] for _, row, _ in rows):
            return {"id": session.pk, "date": session.date.isoformat(),
                    "start": session.start_time.strftime("%H:%M"), "title": session.title or "클리닉"}
    return None
