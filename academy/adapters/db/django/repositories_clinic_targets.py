"""DB read helpers for the clinic-target read model."""

from __future__ import annotations

import datetime
from typing import Any


def explicit_not_submitted_exam_results(*, tenant):
    """Latest exam result per enrollment, only when it is explicitly absent."""
    from apps.domains.exams.models import ExamEnrollment
    from apps.domains.results.models import Result
    from django.db.models import Exists, F, OuterRef, Q, Subquery

    latest_result_id = (
        Result.objects.filter(
            target_type="exam",
            target_id=OuterRef("target_id"),
            enrollment_id=OuterRef("enrollment_id"),
        )
        .order_by("-id")
        .values("id")[:1]
    )
    exam_targets = ExamEnrollment.objects.filter(exam_id=OuterRef("target_id"))
    return Result.objects.alias(
        has_explicit_exam_targets=Exists(exam_targets),
        is_current_exam_target=Exists(
            exam_targets.filter(enrollment_id=OuterRef("enrollment_id"))
        ),
    ).filter(
        # Explicit targets are authoritative; legacy exams without target rows
        # still use the linked session roster below.
        Q(has_explicit_exam_targets=False) | Q(is_current_exam_target=True),
        id=Subquery(latest_result_id),
        target_type="exam",
        target_id=F("attempt__exam_id"),
        enrollment__tenant=tenant,
        enrollment__student__tenant=tenant,
        enrollment__student__deleted_at__isnull=True,
        enrollment__lecture__tenant=tenant,
        enrollment__lecture__is_active=True,
        enrollment__status="ACTIVE",
        attempt__meta__status="NOT_SUBMITTED",
        attempt__exam__tenant=tenant,
        attempt__exam__exam_type="regular",
        attempt__exam__is_active=True,
    )


def explicit_not_submitted_exam_targets(*, tenant, section_id: int | None = None):
    """Return exact roster/session rows for exams explicitly marked NOT_SUBMITTED.

    A missing score alone is intentionally insufficient: this projection only exposes
    a staff-authored absence marker and never infers absence from an empty result.
    Existing source-specific ClinicLink history suppresses the projection, including
    an already waived case.
    """
    from apps.domains.enrollment.models import SessionEnrollment
    from apps.domains.lectures.models import Session
    from apps.domains.progress.models import ClinicLink
    from django.db.models import F, Q

    results = list(
        explicit_not_submitted_exam_results(tenant=tenant).select_related(
            "attempt__exam",
            "enrollment__student",
            "enrollment__lecture",
        )
    )
    if not results:
        return []

    enrollment_ids = {int(row.enrollment_id) for row in results if row.enrollment_id}
    if section_id:
        from apps.domains.lectures.models import SectionAssignment

        allowed_ids = set(
            SectionAssignment.objects.filter(
                tenant=tenant,
            ).filter(
                Q(class_section_id=int(section_id))
                | Q(clinic_section_id=int(section_id))
            ).values_list("enrollment_id", flat=True)
        )
        enrollment_ids &= allowed_ids
        results = [
            row for row in results if int(row.enrollment_id or 0) in enrollment_ids
        ]
        if not results:
            return []

    exam_ids = {int(row.target_id) for row in results}
    roster_links = list(
        SessionEnrollment.objects.filter(
            tenant=tenant,
            enrollment_id__in=enrollment_ids,
            session__lecture__tenant=tenant,
            session__lecture__is_active=True,
            session__lecture_id=F("enrollment__lecture_id"),
            enrollment__status="ACTIVE",
            enrollment__lecture__is_active=True,
            session__exams__id__in=exam_ids,
        ).values_list("enrollment_id", "session_id", "session__exams__id").distinct()
    )
    session_ids = {int(session_id) for _, session_id, _ in roster_links}
    completed_pairs = completed_progress_pairs(
        session_ids=list(session_ids),
        enrollment_ids=list(enrollment_ids),
    )
    sessions = {
        int(session.id): session
        for session in Session.objects.filter(
            id__in=session_ids,
            lecture__tenant=tenant,
        ).select_related("lecture", "section")
    }
    existing = set(
        ClinicLink.objects.filter(
            tenant=tenant,
            enrollment_id__in=enrollment_ids,
            session_id__in=session_ids,
            source_type="exam",
            source_id__in=exam_ids,
        ).values_list("enrollment_id", "session_id", "source_id")
    )

    result_by_key = {
        (int(row.enrollment_id), int(row.target_id)): row for row in results
    }
    targets = []
    for enrollment_id, session_id, exam_id in roster_links:
        key = (int(enrollment_id), int(exam_id))
        result = result_by_key.get(key)
        session = sessions.get(int(session_id))
        if not result or not session:
            continue
        if (int(session_id), int(enrollment_id)) in completed_pairs:
            continue
        if (int(enrollment_id), int(session_id), int(exam_id)) in existing:
            continue
        targets.append((result, session))
    return targets


def clinic_links_for_admin_targets(*, tenant, include_resolved: bool):
    from django.db.models import Q
    from apps.domains.progress.models import ClinicLink

    visible = Q(is_auto=True)
    if include_resolved:
        visible |= Q(source_type="homework", meta__kind=ClinicLink.HOMEWORK_PLAN_KIND, resolved_at__isnull=False)
    links = (
        ClinicLink.objects.filter(
            visible,
            tenant=tenant,
            enrollment__tenant=tenant,
            enrollment__student__tenant=tenant,
            enrollment__lecture__tenant=tenant,
            session__lecture__tenant=tenant,
        )
        .select_related(
            "session__lecture__tenant",
            "session__section",
            "session__homework_policy",
            "enrollment__student",
            "enrollment__lecture",
        )
        .order_by("-created_at")
    )
    if not include_resolved:
        links = links.filter(
            resolved_at__isnull=True,
            enrollment__student__deleted_at__isnull=True,
            enrollment__lecture__is_active=True,
            session__lecture__is_active=True,
        )
    return links.filter(enrollment__status="ACTIVE")


def linked_bookings_for_clinic_links(*, tenant, clinic_link_ids: list[int]):
    """Project exact active participant-plan linkage for staff clinic targets.

    SessionParticipantPlanItem is the authoritative join. Defensive tenant,
    student, and enrollment checks fail closed if legacy/corrupt rows disagree.
    The provenance-unknown participant ``memo`` is intentionally never read.
    """
    if not clinic_link_ids:
        return {}

    from apps.domains.clinic.models import SessionParticipantPlanItem
    from django.db.models import F, Q

    plan_items = (
        SessionParticipantPlanItem.objects.filter(
            clinic_link_id__in=clinic_link_ids,
            removed_at__isnull=True,
            clinic_link__tenant=tenant,
            clinic_link__enrollment__tenant=tenant,
            clinic_link__enrollment__student__tenant=tenant,
            participant__tenant=tenant,
            participant__session__isnull=False,
            participant__session__tenant=tenant,
            participant__student__tenant=tenant,
            participant__student_id=F("clinic_link__enrollment__student_id"),
            participant__status__in=("pending", "booked", "attended", "no_show"),
        )
        .filter(
            Q(participant__enrollment_id__isnull=True)
            | Q(participant__enrollment_id=F("clinic_link__enrollment_id"))
        )
        .select_related("participant__session")
        .order_by(
            "clinic_link_id",
            "participant__session__date",
            "participant__session__start_time",
            "participant_id",
            "id",
        )
    )

    projected: dict[int, list[dict[str, Any]]] = {}
    for plan_item in plan_items:
        participant = plan_item.participant
        session = participant.session
        session_end = (
            datetime.datetime.combine(session.date, session.start_time)
            + datetime.timedelta(minutes=int(session.duration_minutes or 0))
        ).time()
        projected.setdefault(int(plan_item.clinic_link_id), []).append(
            {
                "plan_item_id": int(plan_item.id),
                "participant_id": int(participant.id),
                "session_id": int(session.id),
                "session_date": session.date,
                "session_start_time": session.start_time,
                "session_end_time": session_end,
                "location": session.location,
                "participant_status": participant.status,
                "preferred_start_time": participant.preferred_start_time,
                "preferred_end_time": participant.preferred_end_time,
                "student_request_memo": participant.student_request_memo,
                "staff_memo": participant.staff_memo,
                "linked_at": plan_item.created_at,
                "linked_by_id": plan_item.selected_by_id,
                "linkage_source": "participant_plan",
            }
        )
    return projected


def filter_links_by_section(links, *, tenant, section_id: int):
    from django.db import models
    from apps.domains.lectures.models import SectionAssignment

    assigned_enrollment_ids = set(
        SectionAssignment.objects.filter(
            models.Q(class_section_id=section_id) | models.Q(clinic_section_id=section_id),
            tenant=tenant,
        ).values_list("enrollment_id", flat=True)
    )
    return links.filter(enrollment_id__in=assigned_enrollment_ids)


def completed_progress_pairs(*, session_ids: list[int], enrollment_ids: list[int]) -> set[tuple[int, int]]:
    from apps.domains.progress.models import SessionProgress

    return set(
        SessionProgress.objects.filter(
            session_id__in=session_ids,
            enrollment_id__in=enrollment_ids,
            completed=True,
        ).values_list("session_id", "enrollment_id")
    )


def enrollment_map_for_ids(*, tenant, enrollment_ids: list[int]) -> dict[int, Any]:
    from apps.domains.enrollment.models import Enrollment

    return {
        int(enrollment.id): enrollment
        for enrollment in Enrollment.objects.filter(
            id__in=enrollment_ids,
            tenant=tenant,
        ).select_related("student", "lecture")
    }


def source_maps_for_clinic_targets(*, tenant, session_ids, exam_ids, legacy_session_ids, homework_ids):
    """Load exact live sources once, including legacy smallest-exam fallback."""
    from django.db.models import F, Q
    from apps.domains.exams.models import Exam
    from apps.domains.homework_results.models import Homework
    from apps.support.results.progress_read_dependencies import live_regular_exam_filter

    exams = {}
    legacy_exams = {}
    for exam in Exam.objects.filter(
        Q(id__in=exam_ids) | Q(sessions__id__in=legacy_session_ids),
        tenant=tenant,
        sessions__id__in=session_ids,
        sessions__lecture__tenant=tenant,
        **live_regular_exam_filter(),
    ).annotate(clinic_session_id=F("sessions__id")).order_by("id"):
        exams[(int(exam.clinic_session_id), int(exam.id))] = exam
        legacy_exams.setdefault(int(exam.clinic_session_id), exam)
    homeworks = {
        (int(homework.session_id), int(homework.id)): homework
        for homework in
        Homework.objects.filter(
            id__in=homework_ids,
            tenant=tenant,
            homework_type=Homework.HomeworkType.REGULAR,
            session_id__in=session_ids,
        )
        .exclude(meta__removed_from_session_at__isnull=False)
    }
    return exams, legacy_exams, homeworks


def homework_score_map_for_targets(*, tenant, enrollment_ids, session_ids, homework_ids):
    from apps.domains.homework_results.models import HomeworkScore

    scores = {}
    for score in HomeworkScore.objects.filter(
        enrollment__tenant=tenant,
        enrollment_id__in=enrollment_ids,
        session_id__in=session_ids,
        homework_id__in=homework_ids,
    ).order_by("attempt_index", "id"):
        key = (int(score.enrollment_id), int(score.session_id), int(score.homework_id))
        scores.setdefault(key, []).append(score)
    return scores


def homework_cutline_settings_for_target(*, session, homework=None):
    """Read the exact per-homework-or-session-fallback grading contract."""
    from apps.domains.homework.utils.homework_policy import (
        resolve_homework_cutline_settings,
    )

    return resolve_homework_cutline_settings(
        session=session,
        homework=homework,
        create_policy=False,
    )


def exam_cutline_overrides_for_targets(*, tenant, exam_ids, lecture_ids):
    from apps.domains.exams.models import ExamLecturePolicy

    return {
        (int(exam_id), int(lecture_id)): float(pass_score)
        for exam_id, lecture_id, pass_score in ExamLecturePolicy.objects.filter(
            exam__tenant=tenant,
            lecture__tenant=tenant,
            exam_id__in=exam_ids,
            lecture_id__in=lecture_ids,
        ).values_list("exam_id", "lecture_id", "pass_score")
    }
