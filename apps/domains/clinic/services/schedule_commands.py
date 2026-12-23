"""Read-only local previews and all-or-nothing execution of reviewed clinic schedules."""

import hashlib
import json
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.core.permissions import is_effective_staff
from apps.support.clinic.session_dependencies import scheduled_clinic_notice_ids

from ..contracts import clinic_notification_teachers, participant_tenant_scope
from ..models import ClinicScheduleReceipt, Session, SessionParticipant, Test
from ..serializers import ClinicSessionSerializer
from ..time_ranges import session_window
from .booking_limits import Conflict
from .schedule_language import parse_instruction

_SALT = "clinic.schedule-command.v1"
_EXPIRES = 600
_KST = ZoneInfo("Asia/Seoul")
_REVIEW = "일정이나 권한이 변경되었습니다. 미리보기를 다시 확인해 주세요."


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _window(start, end):
    return {"start": start.isoformat(timespec="minutes"), "end": end.isoformat(timespec="minutes")}


def _people(tenant, selected):
    ids = [s.pk for s in selected]
    names = {u.pk: u.name or "이름 미등록" for u in clinic_notification_teachers(tenant.pk).filter(
        pk__in=[s.notification_teacher_id for s in selected if s.notification_teacher_id],
    ).only("pk", "name")}
    participants = defaultdict(list)
    people = SessionParticipant.objects.filter(
        participant_tenant_scope(tenant=tenant), tenant=tenant, session_id__in=ids, student__deleted_at__isnull=True,
    ).order_by("session_id", "student__name", "pk").values_list("session_id", "student__name", "status")
    for session_id, name, status in people:
        participants[session_id].append({"name": name, "status": status})
    return names, participants


def _selection(request, instruction, lock):
    if instruction.operation == "create":
        return []
    qs = Session.objects.filter(tenant=request.tenant, date__in=instruction.dates)
    if instruction.room:
        qs = qs.filter(location=instruction.room)
    if instruction.start:
        qs = qs.filter(start_time=instruction.start)
    # Protect *all* child rows against cascading deletion, including old malformed
    # references. Names are read separately from the tenant-scoped projection.
    qs = qs.annotate(
        has_participants=Exists(SessionParticipant.objects.filter(session_id=OuterRef("pk"))),
        has_tests=Exists(Test.objects.filter(session_id=OuterRef("pk"))),
    ).order_by("pk")
    if lock:
        # A booking may commit while we wait. Re-read child existence in a fresh
        # statement after acquiring the session locks, before planning any cascade.
        locked = list(qs.select_for_update(of=("self",)).values_list("pk", flat=True)[:21])
        qs = qs.filter(pk__in=locked)
    selected = list(qs[:21])
    if len(selected) > 20:
        raise ValidationError("한 번에 20회차까지 확인할 수 있습니다. 장소나 시각으로 범위를 좁혀 주세요.")
    return sorted(selected, key=lambda s: (s.date, s.start_time, s.pk))


def _new_fields(tenant, op, day):
    return {
        "date": day.isoformat(), "location": op.room, "start_time": op.start.isoformat(),
        "duration_minutes": op.minutes, "max_participants": op.capacity,
        "booking_mode": tenant.clinic_booking_mode,
        "booking_interval_minutes": tenant.clinic_booking_interval_minutes,
        "booking_max_stay_minutes": tenant.clinic_booking_max_stay_minutes,
        "allow_multi_slot_booking": (
            tenant.clinic_booking_mode != "time_range" and tenant.clinic_allow_multi_slot_booking_default
        ),
    }


def _collision_windows(tenant, dates, selected):
    days = set(dates) | {day - timedelta(days=1) for day in dates}
    existing = Session.objects.filter(tenant=tenant, date__in=days).exclude(pk__in=[s.pk for s in selected])
    return [
        (*session_window(s), s.location.strip().casefold(), s.notification_teacher_id)
        for s in existing.only("date", "start_time", "duration_minutes", "location", "notification_teacher_id")
    ]


def _guards(row, existing, notices):
    if existing.has_participants:
        row["blocked"].append("참가·신청 이력이 있어 회차에서 개별 확인이 필요합니다.")
    if existing.has_tests:
        row["blocked"].append("연결된 시험이 있습니다.")
    if existing.pk in notices:
        row["blocked"].append("등록된 예약 안내 이력이 있습니다.")


def _first_error(errors):
    while isinstance(errors, (dict, list, tuple)) and errors:
        errors = next(iter(errors.values())) if isinstance(errors, dict) else errors[0]
    return str(errors)


def _plan(request, command, *, lock=False):
    tenant = request.tenant
    now = timezone.localtime(timezone.now(), _KST).replace(tzinfo=None)
    op = parse_instruction(command, now.date())
    selected = _selection(request, op, lock)
    creating = op.operation == "create"
    moving = op.operation == "move"
    writing = op.operation != "inspect"
    names, people = _people(tenant, selected) if selected else ({}, {})
    notices = scheduled_clinic_notice_ids(
        tenant=tenant, session_ids=[s.pk for s in selected],
    ) if selected and writing else set()
    windows = _collision_windows(tenant, op.dates, selected) if creating or moving else []
    entries = [(d, None) for d in op.dates] if creating else [(s.date, s) for s in selected]
    rows = []
    changes = []
    for day, existing in entries:
        start = datetime.combine(day, op.start) if creating else session_window(existing)[0]
        duration = op.minutes if creating else existing.duration_minutes
        location = op.room if creating else existing.location
        teacher_id = existing.notification_teacher_id if existing else None
        end = start + timedelta(minutes=duration)
        proposed = start + timedelta(minutes=op.minutes if moving else 0)
        proposed_end = proposed + timedelta(minutes=duration)
        row = {
            "date": day.isoformat(), "title": existing.title if existing else "",
            "location": location, "capacity": existing.max_participants if existing else op.capacity,
            "booking_mode": existing.booking_mode if existing else tenant.clinic_booking_mode,
            "before": None if creating else _window(start, end),
            "after": _window(proposed, proposed_end) if creating or moving else None,
            "notification_teacher": names.get(teacher_id),
            "participants": people.get(existing.pk, []) if existing else [], "blocked": [],
        }
        rows.append(row)
        if not writing:
            continue
        if existing:
            _guards(row, existing, notices)
        if start <= now or proposed <= now:
            row["blocked"].append("이미 시작한 회차와 과거 시각은 변경할 수 없습니다.")
        if moving or creating:
            if proposed.date() != day or proposed_end.date() != day or end.date() != day:
                row["blocked"].append("자정을 포함하는 일정은 개별 회차에서 확인해 주세요.")
            if creating and len(entries) > 1 and tenant.clinic_booking_mode == "time_range":
                row["blocked"].append("시간 범위 방식에서는 한 날짜씩 만들어 주세요.")
            room = location.strip().casefold()
            if any((other_room == room or (teacher_id and teacher_id == other_teacher))
                   and proposed < other_end and other_start < proposed_end
                   for other_start, other_end, other_room, other_teacher in windows):
                row["blocked"].append("같은 장소 또는 예약 알림 담당자의 다른 회차와 겹칩니다.")
            windows.append((proposed, proposed_end, room, teacher_id))
            data = _new_fields(tenant, op, day) if creating else {"start_time": proposed.time().isoformat()}
            serializer = ClinicSessionSerializer(
                existing, data=data, partial=moving, context={"request": request},
            )
            if not row["blocked"] and not serializer.is_valid():
                row["blocked"].append(_first_error(serializer.errors))
            changes.append(serializer)
        else:
            changes.append(existing)
    policy = (
        tenant.clinic_booking_mode, tenant.clinic_booking_interval_minutes,
        tenant.clinic_booking_max_stay_minutes, tenant.clinic_allow_multi_slot_booking_default,
        tenant.clinic_booking_cutoff_mode, tenant.clinic_booking_cutoff_time,
        tenant.clinic_booking_cutoff_minutes, tenant.clinic_allow_late_requests,
    )
    revisions = [(s.pk, s.updated_at, s.notification_teacher_id) for s in selected]
    revision = _digest([policy, revisions, rows, now.date(), op.operation])
    valid = writing and bool(rows) and not any(row["blocked"] for row in rows)
    return op, rows, changes, revision if valid else None


def _scope(request, command):
    return _digest([request.tenant.pk, request.user.pk, command])


def preview(request, *, command):
    op, rows, _, revision = _plan(request, command)
    proof = None
    if revision:
        proof = signing.dumps({
            "scope": _scope(request, command), "revision": revision, "nonce": uuid.uuid4().hex,
            "operation": op.operation, "count": len(rows),
        }, salt=_SALT)
    return {"operation": op.operation, "rows": rows, "proof": proof, "valid_seconds": _EXPIRES}


def _receipt(saved, replayed):
    return {"operation": saved.operation, "count": saved.count, "first_date": saved.first_date.isoformat(),
            "replayed": replayed}


def confirm(request, *, command, proof, confirm_operation, confirm_count, delete_session):
    try:
        body = signing.loads(proof, salt=_SALT)
    except signing.BadSignature:
        raise Conflict(_REVIEW) from None
    if (body["scope"] != _scope(request, command) or body["operation"] != confirm_operation
            or body["count"] != confirm_count):
        raise Conflict(_REVIEW)
    try:
        with transaction.atomic():
            tenant = request.tenant.__class__.objects.select_for_update(no_key=True).get(pk=request.tenant.pk)
            if not tenant.is_active or not is_effective_staff(request.user, tenant):
                raise PermissionDenied()
            request.tenant = tenant
            digest = _digest(proof)
            saved = ClinicScheduleReceipt.objects.filter(tenant=tenant, proof_digest=digest).first()
            if saved:
                return _receipt(saved, True)
            try:
                signing.loads(proof, salt=_SALT, max_age=_EXPIRES)
            except signing.SignatureExpired:
                raise Conflict("미리보기가 만료되었습니다. 현재 일정으로 다시 확인해 주세요.") from None
            op, rows, changes, revision = _plan(request, command, lock=True)
            if not revision or revision != body["revision"]:
                raise Conflict(_REVIEW)
            if op.operation == "delete":
                for session in changes:
                    delete_session(session)
            elif op.operation == "create":
                for serializer in changes:
                    serializer.save(tenant=tenant, created_by=request.user)
            else:
                # Move the edge first to release slots occupied by the same group.
                for serializer in (reversed(changes) if op.minutes > 0 else changes):
                    serializer.save()
            saved = ClinicScheduleReceipt.objects.create(
                tenant=tenant, proof_digest=digest, operation=op.operation,
                count=len(rows), first_date=datetime.fromisoformat(rows[0]["date"]).date(),
            )
            return _receipt(saved, False)
    except IntegrityError:
        raise Conflict(_REVIEW) from None
