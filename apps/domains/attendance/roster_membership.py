"""Transactional session roster changes shared by the API and the Excel worker."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.db import transaction

from academy.adapters.db.django import repositories_enrollment as enroll_repo
from apps.domains.attendance.models import Attendance
from apps.support.attendance.roster_dependencies import auto_assign_roster_fees


class RosterMembershipError(ValueError):
    """The requested roster change conflicts with the current student or enrollment."""


@dataclass(frozen=True)
class SessionRosterMembership:
    session_enrollment: Any
    attendance: Attendance
    needs_learning_sync: bool


def write_session_roster_membership(
    *, tenant, session, enrollment, allow_session_reregistration: bool = False,
) -> SessionRosterMembership:
    """
    Ensure one enrollment is active on one session roster and has attendance.

    This is the shared unit used by both attendance roster creation and the
    session-enrollment bulk endpoint, so fee reactivation and attendance
    idempotency cannot drift between the two public APIs. Only explicit roster
    registration may restore a retained SECESSION attendance row.
    """
    return write_session_roster_memberships(
        tenant=tenant, session=session, enrollments=[enrollment],
        allow_session_reregistration=allow_session_reregistration,
    )[0]


@transaction.atomic
def write_session_roster_memberships(
    *, tenant, session, enrollments, allow_session_reregistration: bool = False,
) -> list[SessionRosterMembership]:
    """Lock students then enrollments in stable order and validate the entire roster."""
    if tenant is None:
        raise RosterMembershipError("tenant가 필요합니다.")

    if getattr(session.lecture, "tenant_id", None) != tenant.id:
        raise RosterMembershipError("다른 학원의 세션입니다.")

    enrollments = list(enrollments)
    if not enrollments:
        return []
    student_ids = {enrollment.student_id for enrollment in enrollments}
    if set(enroll_repo.lock_active_student_ids_for_tenant(student_ids, tenant)) != student_ids:
        raise RosterMembershipError("삭제된 학생은 출결 명단에 추가할 수 없습니다.")

    locked = {row.id: row for row in enroll_repo.lock_enrollments_by_ids_with_lecture(
        [row.id for row in enrollments], tenant,
    )}
    for enrollment in enrollments:
        current = locked.get(enrollment.id)
        if current is None:
            raise RosterMembershipError("수강 등록을 찾을 수 없습니다.")
        if current.student_id != enrollment.student_id:
            raise RosterMembershipError("수강 등록의 학생 정보가 변경되었습니다.")
        if current.lecture_id != session.lecture_id:
            raise RosterMembershipError("다른 강의 수강자는 이 세션에 추가할 수 없습니다.")
        if current.status != "ACTIVE":
            raise RosterMembershipError(
                "비활성 또는 대기 중인 수강 등록은 출결 명단에서 자동으로 "
                "재활성화할 수 없습니다. 먼저 수강 등록 화면에서 명시적으로 "
                "재등록해 주세요."
            )

    entries = [
        _write_locked_membership(
            tenant=tenant, session=session, enrollment=locked[row.id],
            allow_session_reregistration=allow_session_reregistration,
        )
        for row in enrollments
    ]
    auto_assign_roster_fees(tenant=tenant, lecture=session.lecture, enrollments=list(locked.values()))
    return entries


def _write_locked_membership(*, tenant, session, enrollment, allow_session_reregistration):
    attendance, attendance_created = enroll_repo.attendance_get_or_create_tenant(
        tenant=tenant,
        enrollment=enrollment,
        session=session,
        defaults={"status": "UNSET"},
        for_update=True,
    )
    # get_or_create does not populate relation caches on a repeat registration.
    # Reuse the validated session and the locked enrollment for serialization.
    attendance.enrollment = enrollment
    attendance.session = session
    if attendance.status == "SECESSION" and not allow_session_reregistration:
        raise RosterMembershipError("퇴원한 차시는 수강생 등록 화면에서 명시적으로 재등록해 주세요.")

    session_enrollment, membership_created = enroll_repo.session_enrollment_get_or_create_tenant(
        tenant=tenant,
        session=session,
        enrollment=enrollment,
    )
    session_enrollment.enrollment = enrollment
    restored = attendance.status == "SECESSION"
    if restored:
        attendance.status = "UNSET"
        attendance.save(update_fields=["status"])
    return SessionRosterMembership(
        session_enrollment=session_enrollment,
        attendance=attendance,
        # Replaying an unchanged roster must not undo a teacher's later deselection.
        needs_learning_sync=attendance_created or membership_created or restored,
    )
