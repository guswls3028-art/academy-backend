"""Authenticated one-to-one counseling, independent of inquiry posts and clinic bookings."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from uuid import uuid4

from django.db import transaction
from django.db.models import Prefetch
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from apps.core.models import TenantMembership
from apps.core.services.learning_features import learning_features_enabled
from apps.core.services.tenant_access import STAFF_ROLES, get_active_membership_role
from apps.domains.community.models import CounselBooking, CounselSlot
from apps.support.community.counsel_access import lock_counsel_student, request_counsel_student


class BookingConflict(APIException):
    status_code = 409
    default_detail = "상담 일정이 변경되었습니다. 최신 시간표를 확인해 주세요."


@dataclass(frozen=True)
class Actor:
    tenant: object
    user_id: int
    role: str
    student: object = None

    @property
    def oversees_all(self):
        return self.role in ("owner", "admin")

    def check_teacher(self, teacher_id):
        if self.student or (not self.oversees_all and teacher_id != self.user_id):
            raise PermissionDenied("담당하는 상담 일정만 변경할 수 있습니다.")


def actor(request, *, lock=False):
    tenant = getattr(request, "tenant", None)
    if not learning_features_enabled(tenant):
        raise Http404
    role = get_active_membership_role(request.user, tenant)
    if role in STAFF_ROLES:
        return Actor(tenant, request.user.pk, role)
    if role in ("student", "parent"):
        student = request_counsel_student(request, lock=lock)
        if student:
            return Actor(tenant, request.user.pk, role, student)
    raise PermissionDenied("로그인한 학생 또는 선택한 자녀를 확인해 주세요.")


def _teachers(tenant, *, ids=None, lock=False):
    members = TenantMembership.objects.filter(
        tenant=tenant, role__in=STAFF_ROLES, is_active=True, user__is_active=True,
    ).select_related("user", "user__staff_profile").order_by("user_id")
    if ids is not None:
        members = members.filter(user_id__in=ids)
    if lock:
        # The membership exists even when this teacher has no slots yet.
        members = members.select_for_update(of=("self",))
    result = {}
    for member in members:
        profile = getattr(member.user, "staff_profile", None)
        if profile and profile.tenant_id == tenant.pk:
            if not profile.is_active:
                continue
            name = profile.name
        else:
            name = member.user.name
        result[member.user_id] = name or "상담 담당자"
    return result


def _slots(me):
    slots = CounselSlot.objects.filter(tenant=me.tenant)
    if not me.student and not me.oversees_all:
        slots = slots.filter(teacher_id=me.user_id)
    return slots


def _payload(me, slot, booking, teachers, now):
    active_teacher = slot.teacher_id in teachers
    open_now = active_teacher and slot.closed_at is None and slot.starts_at > now
    data = {
        "id": slot.pk, "teacher_name": teachers.get(slot.teacher_id, "상담 담당자"),
        "starts_at": slot.starts_at, "ends_at": slot.ends_at, "location": slot.location,
        "version": str(slot.version), "status": "booked" if booking else ("open" if open_now else "closed"),
        "booking": None,
    }
    if not me.student:
        data["teacher_id"] = slot.teacher_id if active_teacher else None
    if booking:
        if booking.tenant_id != me.tenant.pk or booking.student.tenant_id != me.tenant.pk:
            raise BookingConflict()
        if booking.student.deleted_at is not None:
            data["status"] = "closed"
            return data
        if me.student and me.student.pk != booking.student_id:
            raise Http404
        data["booking"] = {"id": booking.pk, "student_id": booking.student_id, "student_name": booking.student.name}
    return data


def calendar(request, date_from, date_to):
    me = actor(request)
    now = timezone.now()
    zone = timezone.get_default_timezone()
    start = timezone.make_aware(datetime.combine(date_from, time.min), zone)
    stop = timezone.make_aware(datetime.combine(date_to + timedelta(days=1), time.min), zone)
    slots = list(_slots(me).filter(starts_at__gte=start, starts_at__lt=stop).order_by("starts_at", "id")
                 .prefetch_related(Prefetch(
                     "bookings", to_attr="current",
                     queryset=CounselBooking.objects.filter(cancelled_at__isnull=True).select_related("student").only(
                         "tenant_id", "slot_id", "student_id", "student__name",
                         "student__tenant_id", "student__deleted_at",
                     ),
                 )))
    if me.student:
        ids = {s.teacher_id for s in slots if s.teacher_id}
    else:
        ids = None if me.oversees_all else [me.user_id]
    teachers = _teachers(me.tenant, ids=ids)
    result = {"items": []}
    if not me.student:
        result["teachers"] = [{"id": key, "name": name} for key, name in teachers.items()]
    for slot in slots:
        booking = slot.current[0] if slot.current else None
        if me.student and booking and booking.student_id != me.student.pk:
            continue
        data = _payload(me, slot, booking, teachers, now)
        if not me.student or data["status"] != "closed":
            result["items"].append(data)
    return result


@transaction.atomic
def create_slot(request, *, teacher_id, starts_at, ends_at, location=""):
    me = actor(request)
    me.check_teacher(teacher_id)
    teachers = _teachers(me.tenant, ids=[teacher_id], lock=True)
    if teacher_id not in teachers:
        raise ValidationError({"teacher_id": "현재 학원의 활성 교직원을 선택해 주세요."})
    now = timezone.now()
    if starts_at <= now:
        raise ValidationError({"starts_at": "미래의 상담 시간을 선택해 주세요."})
    if CounselSlot.objects.filter(
        tenant=me.tenant, teacher_id=teacher_id, closed_at__isnull=True,
        starts_at__lt=ends_at, ends_at__gt=starts_at,
    ).exists():
        raise BookingConflict("담당자의 다른 상담 시간과 겹칩니다.")
    slot = CounselSlot.objects.create(
        tenant=me.tenant, teacher_id=teacher_id, starts_at=starts_at, ends_at=ends_at, location=location,
    )
    return _payload(me, slot, None, teachers, now)


def _current(slot):
    return CounselBooking.objects.filter(slot=slot, cancelled_at__isnull=True).first()


def _rotate(slot, *fields):
    slot.version = uuid4()
    slot.save(update_fields=["version", *fields])


def release_student_slots(*, tenant, student_ids, deleted_at=None):
    """Caller already holds each student's lock. Return False on any foreign reference."""
    records = CounselBooking.objects.filter(student_id__in=student_ids)
    if records.exclude(tenant=tenant, slot__tenant=tenant, student__tenant=tenant).exists():
        return False
    records = records.filter(tenant=tenant, slot__tenant=tenant, student__tenant=tenant)
    current = records.filter(cancelled_at__isnull=True)
    if deleted_at is not None:
        current = current.filter(slot__starts_at__gt=deleted_at)
    slots = list(CounselSlot.objects.filter(
        tenant=tenant, pk__in=current.values("slot_id"),
    ).select_for_update().order_by("pk"))
    for slot in slots:
        slot.version = uuid4()
    if slots:
        CounselSlot.objects.bulk_update(slots, ["version"])
    if deleted_at is None:
        records.delete()
    else:
        current.update(cancelled_at=deleted_at, cancellation_reason="student_deleted")
    return True


@transaction.atomic
def change(request, slot_id, action, *, expected_version, target_slot_id=None, target_version=None):
    me = actor(request, lock=True)
    if action == "book" and not me.student:
        raise PermissionDenied("학생 또는 선택 자녀의 계정에서 신청해 주세요.")
    if action == "close" and me.student:
        raise PermissionDenied()
    if action == "move" and slot_id == target_slot_id:
        raise ValidationError({"target_slot_id": "변경할 다른 상담 시간을 선택해 주세요."})
    # Student deletion and every reservation write serialize on the same
    # student. For staff actions identify the owner before locking either slot.
    student = me.student
    if not student and action in ("move", "cancel"):
        owner = CounselBooking.objects.filter(
            tenant=me.tenant, slot_id=slot_id, slot__in=_slots(me), cancelled_at__isnull=True,
        ).values_list("student_id", flat=True).first()
        if not owner:
            raise Http404
        student = lock_counsel_student(me.tenant, owner)
        if not student:
            raise BookingConflict()
    ids = [slot_id, target_slot_id] if action == "move" else [slot_id]
    slots = {s.pk: s for s in _slots(me).filter(pk__in=ids).select_for_update().order_by("pk")}
    if len(slots) != len(ids):
        raise Http404
    source = slots[slot_id]
    current = _current(source)
    if current and current.tenant_id != me.tenant.pk:
        raise Http404
    if action in ("move", "cancel") and (not current or current.student_id != student.pk):
        raise Http404
    teachers = _teachers(me.tenant, ids={s.teacher_id for s in slots.values()}, lock=True)
    now = timezone.now()
    if source.version != expected_version or source.closed_at:
        raise BookingConflict()
    if source.starts_at <= now:
        raise BookingConflict("이미 시작한 상담은 신청하거나 변경할 수 없습니다.")
    if action == "close":
        if current:
            raise BookingConflict("예약된 시간을 닫으려면 먼저 예약을 변경하거나 취소해 주세요.")
        source.closed_at = now
        _rotate(source, "closed_at")
        return _payload(me, source, None, teachers, now)

    if action in ("book", "move"):
        target = source if action == "book" else slots[target_slot_id]
        version = expected_version if action == "book" else target_version
        if (target.version != version or target.teacher_id not in teachers or target.closed_at
                or target.starts_at <= now or (current if action == "book" else _current(target))):
            raise BookingConflict("선택한 상담 시간을 예약할 수 없습니다. 다른 시간을 확인해 주세요.")
        other = CounselBooking.objects.filter(
            tenant=me.tenant, student=student, cancelled_at__isnull=True, slot__tenant=me.tenant,
            slot__starts_at__lt=target.ends_at, slot__ends_at__gt=target.starts_at,
        )
        if action == "move":
            other = other.exclude(pk=current.pk)
        if other.exists():
            raise BookingConflict("이 학생의 기존 상담 시간과 겹칩니다.")

    if action in ("move", "cancel"):
        current.cancelled_at = now
        current.cancellation_reason = action
        current.save(update_fields=["cancelled_at", "cancellation_reason"])
        _rotate(source)
        if action == "cancel":
            return _payload(me, source, None, teachers, now)

    booking = CounselBooking.objects.create(
        tenant=me.tenant, slot=target, student=student, series_id=current.series_id if current else uuid4(),
    )
    _rotate(target)
    return _payload(me, target, booking, teachers, now)
