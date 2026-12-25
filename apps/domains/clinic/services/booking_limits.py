"""Session-specific capacity. Every capacity mutation holds the session lock."""

from collections import Counter
from datetime import datetime, timedelta

from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from apps.domains.clinic.booking_cutoff import booking_cutoff_at, booking_window_state
from apps.domains.clinic.models import SessionParticipant
from apps.domains.clinic.time_ranges import booking_window, ranges_overlap, session_window
from apps.support.clinic.session_dependencies import clinic_seat_enrollments, lectures_for_tenant


class Conflict(APIException):
    status_code = 409
    default_detail = "요청이 현재 데이터 상태와 충돌합니다."
    default_code = "conflict"


def _validate_opening(attrs, instance, tenant, opens):
    timed_fields = (
        "date", "start_time", "duration_minutes", "booking_mode",
        "booking_interval_minutes", "booking_opens_at",
    )
    if instance and not any(
        key in attrs and attrs[key] != getattr(instance, key) for key in timed_fields
    ):
        # A changed academy policy must not freeze edits to existing staff records.
        return

    def value(key, fallback):
        return attrs.get(key, getattr(instance, key, fallback))

    dates = attrs.get("dates") or [value("date", None)]
    start = value("start_time", None)
    duration = value("duration_minutes", 60)
    mode = value("booking_mode", getattr(tenant, "clinic_booking_mode", "fixed_slot"))
    step = value("booking_interval_minutes", getattr(tenant, "clinic_booking_interval_minutes", 60))
    zone = timezone.get_default_timezone()
    for date in dates:
        if not date or not start:
            continue
        first = datetime.combine(date, start)
        end = first + timedelta(minutes=duration)
        last = end - timedelta(minutes=step) if mode == "time_range" else first
        deadline = timezone.make_aware(end, zone)
        if tenant and tenant.clinic_booking_cutoff_mode != "none":
            deadline = (
                timezone.make_aware(last, zone) if tenant.clinic_allow_late_requests
                else booking_cutoff_at(tenant, last)
            )
        if opens >= deadline:
            raise ValidationError({"booking_opens_at": (
                f"{date:%m/%d} 회차에 학생이 신청할 수 있는 시간이 없습니다. "
                f"접수 시작을 {deadline:%Y-%m-%d %H:%M} 전으로 앞당기거나 비워 주세요."
            )})


def validate_booking_limits(attrs, *, instance=None, tenant=None):
    expected = attrs.pop("expected_updated_at", None)
    if "lecture_limits" in attrs and not attrs["lecture_limits"]:
        attrs["lecture_limits"] = None
    if instance and (
        any(key in attrs and attrs[key] != getattr(instance, key)
            for key in ("booking_opens_at", "booking_closes_at", "lecture_limits"))
        or (instance.lecture_limits and "max_participants" in attrs
            and attrs["max_participants"] != instance.max_participants)
    ) and expected != instance.updated_at:
        raise Conflict("회차 설정이 바뀌었습니다. 새로고침 후 다시 확인해 주세요.")
    opens = attrs.get("booking_opens_at", getattr(instance, "booking_opens_at", None))
    closes = attrs.get("booking_closes_at", getattr(instance, "booking_closes_at", None))
    if opens and closes and opens >= closes:
        raise ValidationError({"booking_closes_at": "접수 마감은 접수 시작보다 늦어야 합니다."})
    if opens:
        _validate_opening(attrs, instance, tenant, opens)
    limits = attrs.get("lecture_limits", getattr(instance, "lecture_limits", None))
    if not limits:
        return
    if "target_lectures" in attrs:
        target = {lecture.pk for lecture in attrs["target_lectures"]}
    elif "target_lecture_ids" in attrs:
        target = set(attrs["target_lecture_ids"])
    else:
        target = set(instance.target_lectures.values_list("pk", flat=True)) if instance else set()
    ids = {row["lecture_id"] for row in limits}
    if len(ids) != len(limits) or ids != target:
        raise ValidationError({"lecture_limits": "대상 강의마다 정원을 한 번씩 입력해 주세요."})
    if sum(row["max_participants"] for row in limits) != attrs.get(
        "max_participants", getattr(instance, "max_participants", None),
    ):
        raise ValidationError({"lecture_limits": "각 강의 정원의 합이 전체 정원과 같아야 합니다."})
    if lectures_for_tenant(tenant).filter(pk__in=ids, is_system=False, is_active=True).count() != len(ids):
        raise ValidationError({"lecture_limits": "운영 중인 대상 강의를 확인해 주세요."})


def resolve_seat(*, tenant, session, student, enrollment_id=None):
    """Never switch a reservation to an unrelated course with more free seats."""
    limits = {r["lecture_id"] for r in session.lecture_limits}
    target_ids = {row.id for row in session.target_lectures.all() if row.tenant_id == tenant.pk}
    options = {
        eid: lid for lid, eid in clinic_seat_enrollments(tenant, student).items()
        if lid in limits and lid in target_ids
    }
    if enrollment_id is None and len(options) > 1:
        raise ValidationError({"enrollment_id": "예약할 강의를 선택해 주세요."})
    if enrollment_id is None and len(options) == 1:
        enrollment_id = next(iter(options))
    if enrollment_id not in options:
        raise PermissionDenied("이 회차의 대상 강의에 등록된 수강을 선택해 주세요.")
    return enrollment_id, options[enrollment_id]


def occupied_statuses(session):
    statuses = {SessionParticipant.Status.PENDING, SessionParticipant.Status.BOOKED}
    if session.booking_mode == "time_range":
        statuses.add(SessionParticipant.Status.ATTENDED)
    return statuses


def _occupants(tenant, session):
    return SessionParticipant.objects.filter(
        tenant=tenant, session=session, status__in=occupied_statuses(session),
    )


def _intervals(session, start=None, end=None):
    if start is None:
        start, end = session_window(session)
    step = timedelta(minutes=int(session.booking_interval_minutes))
    while start < end:
        if session.booking_mode == "time_range" and end - start < step:
            # Historical partial tails cannot be selected on the booking grid.
            return
        stop = min(start + step, end)
        yield start, stop
        start = stop


def _occupancy(session, participants, start, end):
    counts = Counter()
    for participant in participants:
        if (
            session.booking_mode == "time_range"
            and participant.booking_start_time is not None and participant.booking_end_time is not None
        ):
            window = booking_window(session=session, start_time=participant.booking_start_time,
                                    end_time=participant.booking_end_time)
            if not ranges_overlap(*window, start, end):
                continue
        counts[participant.seat_lecture_id] += 1
    return counts


def protect_existing_seats(session):
    """Called inside the locked session update. Capture only verified legacy enrollment ownership."""
    active = list(_occupants(session.tenant_id, session).select_related("enrollment"))
    limits = {row["lecture_id"]: row["max_participants"] for row in session.lecture_limits or []}
    attributed = []
    if limits:
        for participant in active:
            enrollment = participant.enrollment
            if (
                participant.seat_lecture_id is None and enrollment
                and enrollment.tenant_id == session.tenant_id and enrollment.student_id == participant.student_id
            ):
                participant.seat_lecture_id = enrollment.lecture_id
                attributed.append(participant)
            if participant.seat_lecture_id not in limits:
                raise Conflict("기존 예약에 배정할 수 없는 강의가 있습니다. 참가자의 수강을 확인해 주세요.")
    for start, end in _intervals(session):
        counts = _occupancy(session, active, start, end)
        if sum(counts.values()) > session.max_participants or any(counts[lid] > n for lid, n in limits.items()):
            raise Conflict("이미 예약된 인원보다 정원을 줄일 수 없습니다.")
    if attributed:
        SessionParticipant.objects.bulk_update(attributed, ["seat_lecture_id"])


def assert_session_capacity(
    *, tenant, session, booking_start_time=None, booking_end_time=None,
    seat_lecture_id=None, exclude_participant_id=None,
):
    if not session or session.max_participants is None:
        return
    active = _occupants(tenant, session)
    if exclude_participant_id:
        active = active.exclude(pk=exclude_participant_id)
    limits = {row["lecture_id"]: row["max_participants"] for row in session.lecture_limits or []}
    if session.booking_mode == "fixed_slot":
        if not limits:
            if active.count() >= session.max_participants:
                raise Conflict("해당 클리닉은 정원이 마감되었습니다.")
            return
        intervals = [session_window(session)]
    else:
        if booking_start_time is None or booking_end_time is None:
            raise ValidationError({"booking_time": "예약 시작과 종료 시간을 입력해 주세요."})
        intervals = _intervals(session, *booking_window(
            session=session, start_time=booking_start_time, end_time=booking_end_time,
        ))
    participants = list(active.only("seat_lecture_id", "booking_start_time", "booking_end_time"))
    for start, end in intervals:
        counts = _occupancy(session, participants, start, end)
        if limits and (counts.keys() - limits.keys() or seat_lecture_id not in limits):
            raise Conflict("예약 강의 정보를 확인해 주세요.")
        if limits and counts[seat_lecture_id] >= limits[seat_lecture_id]:
            raise Conflict("선택한 강의의 정원이 마감되었습니다.")
        if sum(counts.values()) >= session.max_participants:
            raise Conflict("해당 클리닉은 선택한 시간의 정원이 마감되었습니다.")


def booking_availability_for_session(*, tenant, session, enrollments=None):
    """Expose only this student's eligible courses when enrollments is supplied."""
    start, end = session_window(session)
    limits = {row["lecture_id"]: row["max_participants"] for row in session.lecture_limits or []}
    active = getattr(session, "booking_capacity_participants", None)
    if active is None or (session.booking_mode == "fixed_slot" and not limits):
        active = list(_occupants(tenant, session).only("seat_lecture_id", "booking_start_time", "booking_end_time"))
    visible = {}
    if limits:
        for lecture in session.target_lectures.all():
            if lecture.tenant_id != session.tenant_id or lecture.pk not in limits:
                continue
            if enrollments is not None and lecture.pk not in enrollments:
                continue
            visible[lecture.pk] = {
                "lecture_id": lecture.pk, "lecture_title": lecture.title,
                "enrollment_id": enrollments[lecture.pk] if enrollments is not None else None,
                "max_participants": limits[lecture.pk], "remaining_capacity": 0,
            }
    slots = []
    for cursor, stop in _intervals(session):
        counts = _occupancy(session, active, cursor, stop)
        available = max(session.max_participants - sum(counts.values()), 0)
        remaining = {}
        unassigned_seats = bool(limits) and not counts.keys() <= limits.keys()
        for lid, row in visible.items():
            free = 0 if unassigned_seats else max(min(limits[lid] - counts[lid], available), 0)
            row["remaining_capacity"] = max(row["remaining_capacity"], free)
            remaining[str(lid)] = free
        if limits:
            available = min(available, sum(remaining.values()))
        slots.append({
            "start_date": cursor.date().isoformat(), "end_date": stop.date().isoformat(),
            "start_time": cursor.time().strftime("%H:%M"), "end_time": stop.time().strftime("%H:%M"),
            "remaining_capacity": available, **({"lecture_remaining": remaining} if limits else {}),
        })
    # A prefetched many-to-many relation has no guaranteed order. Keep both
    # response arrays aligned to the saved limits after membership filtering.
    visible_limits = [row for row in session.lecture_limits or [] if row["lecture_id"] in visible]
    return {
        "booking_mode": session.booking_mode,
        "interval_minutes": int(session.booking_interval_minutes),
        "max_stay_minutes": int(session.booking_max_stay_minutes),
        "window": {
            "start_date": start.date().isoformat(), "end_date": end.date().isoformat(),
            "start_time": start.time().strftime("%H:%M"), "end_time": end.time().strftime("%H:%M"),
        },
        "slots": slots,
        "booking_window_state": booking_window_state(session),
        "booking_opens_at": session.booking_opens_at,
        "booking_closes_at": session.booking_closes_at,
        "lecture_limits": visible_limits,
        "lecture_availability": [visible[row["lecture_id"]] for row in visible_limits],
    }
