"""Canonical attendance roster write entrypoints."""

from __future__ import annotations

from typing import Any

from django.db import transaction
from rest_framework.exceptions import NotFound, ValidationError

from academy.adapters.db.django import repositories_enrollment as enroll_repo
from apps.domains.attendance.models import Attendance
from apps.domains.attendance.roster_membership import (
    RosterMembershipError,
    SessionRosterMembership,
    write_session_roster_membership,
    write_session_roster_memberships,
)
from apps.support.attendance.roster_dependencies import require_attendance_tenant
from apps.support.attendance.learning_todo_eligibility import reconcile_roster_learning_todo_targets


def roster_object_id(value, label: str) -> int:
    if isinstance(value, str):
        value = value.strip()
        if value.isascii() and value.isdecimal() and len(value) <= 19:
            value = int(value)
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise ValidationError({"detail": f"{label} 값이 잘못되었습니다."})
    return value


def _normalize_student_ids(value) -> list[int]:
    if not isinstance(value, list):
        raise ValidationError({"detail": "session, students(list)는 필수입니다"})
    return [roster_object_id(sid, "학생 ID") for sid in value]


def _normalize_session_id(value) -> int:
    if not value:
        raise ValidationError({"detail": "session, students(list)는 필수입니다"})
    return roster_object_id(value, "session")


def ensure_session_roster_membership(
    *, tenant, session, enrollment, allow_session_reregistration: bool = False,
) -> SessionRosterMembership:
    try:
        return write_session_roster_membership(
            tenant=tenant, session=session, enrollment=enrollment,
            allow_session_reregistration=allow_session_reregistration,
        )
    except RosterMembershipError as exc:
        raise ValidationError({"detail": str(exc)}) from exc


@transaction.atomic
def create_attendance_roster(*, tenant, session_id, student_ids) -> list[Attendance]:
    tenant = require_attendance_tenant(tenant)
    normalized_session_id = _normalize_session_id(session_id)
    normalized_student_ids = _normalize_student_ids(student_ids)

    session = enroll_repo.get_session_with_lecture_by_id_for_tenant(normalized_session_id, tenant)
    if not session or session.lecture.tenant_id != tenant.id:
        raise NotFound("세션을 찾을 수 없습니다.")

    locked_student_ids = set(
        enroll_repo.lock_active_student_ids_for_tenant(
            normalized_student_ids,
            tenant,
        )
    )
    invalid_student_ids = [
        sid for sid in normalized_student_ids if sid not in locked_student_ids
    ]
    if invalid_student_ids:
        raise ValidationError(
            {"detail": f"이 학원에 속하지 않는 학생 ID: {invalid_student_ids}"}
        )

    existing = enroll_repo.lock_lecture_enrollments_for_roster(
        tenant=tenant, lecture=session.lecture, student_ids=locked_student_ids,
    )
    enrollments = []
    for student_id in dict.fromkeys(normalized_student_ids):
        enrollment = existing.get(student_id)
        if enrollment is None:
            enrollment, _ = enroll_repo.enrollment_get_or_create(
                tenant=tenant,
                lecture=session.lecture,
                student_id=student_id,
                defaults={"status": "ACTIVE"},
            )
        enrollments.append(enrollment)

    try:
        memberships = write_session_roster_memberships(
            tenant=tenant,
            session=session,
            enrollments=enrollments,
            allow_session_reregistration=True,
        )
    except RosterMembershipError as exc:
        raise ValidationError({"detail": str(exc)}) from exc
    by_student = {entry.attendance.enrollment.student_id: entry for entry in memberships}

    reconcile_roster_learning_todo_targets(
        entry.attendance for entry in by_student.values() if entry.needs_learning_sync
    )
    # Preserve the positional response contract even for a repeated input ID.
    return [by_student[sid].attendance for sid in normalized_student_ids]
