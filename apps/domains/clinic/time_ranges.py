from __future__ import annotations

import datetime
import hashlib
import json


def session_window(session) -> tuple[datetime.datetime, datetime.datetime]:
    start = datetime.datetime.combine(session.date, session.start_time)
    end = start + datetime.timedelta(minutes=int(session.duration_minutes))
    return start, end


def is_supported_time_range_values(
    *,
    session_date: datetime.date,
    start_time: datetime.time,
    duration_minutes: int,
) -> bool:
    """A range shorter than one day has unambiguous time-only endpoints."""
    return 0 < int(duration_minutes) < 24 * 60


def ends_after_next_day_midnight_values(
    *, session_date: datetime.date, start_time: datetime.time, duration_minutes: int,
) -> bool:
    start = datetime.datetime.combine(session_date, start_time)
    midnight = datetime.datetime.combine(session_date + datetime.timedelta(days=1), datetime.time.min)
    return start + datetime.timedelta(minutes=int(duration_minutes)) > midnight


def ends_at_next_day_midnight_values(
    *,
    session_date: datetime.date,
    start_time: datetime.time,
    duration_minutes: int,
) -> bool:
    start = datetime.datetime.combine(session_date, start_time)
    end = start + datetime.timedelta(minutes=int(duration_minutes))
    return (
        end.date() == session_date + datetime.timedelta(days=1)
        and end.time() == datetime.time.min
    )


def is_supported_time_range_session(session) -> bool:
    return is_supported_time_range_values(
        session_date=session.date,
        start_time=session.start_time,
        duration_minutes=session.duration_minutes,
    )


def booking_window(
    *,
    session,
    start_time: datetime.time,
    end_time: datetime.time,
) -> tuple[datetime.datetime, datetime.datetime]:
    start = datetime.datetime.combine(session.date, start_time)
    if start_time < session.start_time:
        start += datetime.timedelta(days=1)
    end = datetime.datetime.combine(start.date(), end_time)
    if end_time < start_time:
        end += datetime.timedelta(days=1)
    return start, end


def participant_booking_window(participant) -> tuple[datetime.datetime, datetime.datetime]:
    """Resolve the saved reservation, including after-midnight ranges."""
    session = participant.session
    if participant.booking_start_time is not None and participant.booking_end_time is not None:
        return booking_window(
            session=session,
            start_time=participant.booking_start_time,
            end_time=participant.booking_end_time,
        )
    return session_window(session)


def manual_reminder_until(participant) -> datetime.datetime | None:
    """Last boundary for a reminder tied to a real clinic slot, in the academy's timezone."""
    from django.utils import timezone

    if participant.session_id is None:
        return None
    opening, closing = session_window(participant.session)
    if participant.booking_start_time is not None and participant.booking_end_time is not None:
        start, end = participant_booking_window(participant)
        closing = min(closing, end)
        if start < opening or start >= closing:
            return None
    return timezone.make_aware(closing, timezone.get_default_timezone())


def reminder_booking_evidence(participant):
    """Identify the reservation and schedule represented by a reminder at admission."""
    start, end = participant_booking_window(participant)
    changed_at = participant.status_changed_at
    session = participant.session
    evidence = (
        start.isoformat(), end.isoformat(), *(value.isoformat() for value in session_window(session)),
        session.title, session.location, changed_at.isoformat() if changed_at else "",
    )
    digest = hashlib.sha256(json.dumps(evidence, ensure_ascii=False).encode("utf-8")).hexdigest()
    return f"clinic_reminder_booking:{participant.pk}:{digest}"


def reminder_matches_booking(participant, *, evidence, issued_at):
    if evidence:
        return evidence == reminder_booking_evidence(participant)
    # An old queued message did not record its personal window or presentation.
    return bool(
        issued_at and participant.created_at <= issued_at and participant.session.updated_at <= issued_at
        and (participant.status_changed_at is None or participant.status_changed_at <= issued_at)
    )


def ranges_overlap(
    first_start: datetime.datetime,
    first_end: datetime.datetime,
    second_start: datetime.datetime,
    second_end: datetime.datetime,
) -> bool:
    return first_start < second_end and first_end > second_start
