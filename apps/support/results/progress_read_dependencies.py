"""Cross-domain read dependencies for result aggregations and clinic utilities."""

from __future__ import annotations

from typing import Any, Iterable


EXAM_SESSION_ORDERING = ("display_order", "created_at", "id")


def homework_refresh_for_roster(*, tenant, session):
    """Correlate against the existing scoped enrollment query, including rows without progress."""
    from django.db.models import Case, OuterRef, Subquery, Value, When

    from apps.domains.progress.models import PendingHomeworkProgress
    from apps.domains.progress.services.homework_recovery import needs_attention

    pending = PendingHomeworkProgress.objects.filter(
        tenant=tenant, session=session, enrollment_id=OuterRef("pk"),
    ).annotate(state=Case(
        When(needs_attention(), then=Value("attention")), default=Value("pending"),
    ))
    return Subquery(pending.values("state")[:1])


def live_regular_exam_filter() -> dict[str, Any]:
    from apps.domains.exams.models import Exam

    return {
        "exam_type": Exam.ExamType.REGULAR,
        "is_active": True,
    }


def live_exams_for_session(session: Any):
    return (
        session.exams
        .filter(**live_regular_exam_filter())
        .distinct()
        .order_by(*EXAM_SESSION_ORDERING)
    )


def all_exams_for_session(session: Any):
    return session.exams.all().distinct().order_by(*EXAM_SESSION_ORDERING)


def live_exams_for_session_id(session_id: int):
    from apps.domains.exams.models import Exam

    return (
        Exam.objects
        .filter(sessions__id=int(session_id), **live_regular_exam_filter())
        .distinct()
        .order_by(*EXAM_SESSION_ORDERING)
    )


def live_sessions_for_exam(exam_id: int):
    from apps.domains.lectures.models import Session

    exam_filter = live_regular_exam_filter()
    return (
        Session.objects
        .filter(
            exams__id=int(exam_id),
            exams__exam_type=exam_filter["exam_type"],
            exams__is_active=exam_filter["is_active"],
        )
        .distinct()
        .order_by("order", "id")
    )


def sessions_for_global_snapshot(
    *,
    tenant_id: int,
    lecture_id: int | None,
    from_dt: Any | None,
    to_dt: Any | None,
):
    from apps.domains.lectures.models import Session

    sessions = Session.objects.filter(lecture__tenant_id=int(tenant_id))
    if lecture_id:
        sessions = sessions.filter(lecture_id=int(lecture_id))
    if from_dt or to_dt:
        if hasattr(Session, "updated_at"):
            if from_dt:
                sessions = sessions.filter(updated_at__gte=from_dt)
            if to_dt:
                sessions = sessions.filter(updated_at__lt=to_dt)
        elif hasattr(Session, "created_at"):
            if from_dt:
                sessions = sessions.filter(created_at__gte=from_dt)
            if to_dt:
                sessions = sessions.filter(created_at__lt=to_dt)
    return sessions


def sessions_by_ids(session_ids: Iterable[int]):
    from apps.domains.lectures.models import Session

    return Session.objects.filter(id__in=[int(session_id) for session_id in session_ids])


def lecture_by_id(lecture_id: int) -> Any | None:
    from apps.domains.lectures.models import Lecture

    return Lecture.objects.filter(id=int(lecture_id)).first()


def sessions_for_lecture(lecture: Any):
    from apps.domains.lectures.models import Session

    sessions_qs = Session.objects.filter(lecture=lecture).order_by("id")
    if hasattr(Session, "order"):
        try:
            return sessions_qs.order_by("order", "id")
        except Exception:
            return sessions_qs.order_by("id")
    return sessions_qs


def session_by_id(session_id: int) -> Any | None:
    from apps.domains.lectures.models import Session

    return Session.objects.filter(id=int(session_id)).select_related("lecture").first()


def session_for_tenant(*, session_id: int, tenant: Any) -> Any | None:
    from apps.domains.lectures.models import Session

    return (
        Session.objects
        .filter(id=int(session_id), lecture__tenant=tenant)
        .select_related("lecture")
        .first()
    )


def get_session_for_tenant_or_404(*, session_id: int, tenant: Any) -> Any:
    from django.shortcuts import get_object_or_404

    from apps.domains.lectures.models import Session

    return get_object_or_404(Session, id=int(session_id), lecture__tenant=tenant)


def lock_session_for_tenant_or_404(*, session_id: int, tenant: Any) -> Any:
    from django.shortcuts import get_object_or_404

    from apps.domains.lectures.models import Session

    return get_object_or_404(
        Session.objects.select_for_update(),
        id=int(session_id),
        lecture__tenant=tenant,
    )


def score_edit_scope_session_ids(*, session_id: int, tenant: Any) -> list[int]:
    """Return the session plus every sibling session sharing one of its exams."""
    from django.db.models import Q
    from django.shortcuts import get_object_or_404

    from apps.domains.lectures.models import Session

    session = get_object_or_404(
        Session.objects.only("id"),
        id=int(session_id),
        lecture__tenant=tenant,
    )
    exam_ids = list(session.exams.values_list("id", flat=True))
    scope_filter = Q(id=int(session.id))
    if exam_ids:
        scope_filter |= Q(exams__id__in=exam_ids)
    return list(
        Session.objects
        .filter(scope_filter, lecture__tenant=tenant)
        .order_by("id")
        .values_list("id", flat=True)
        .distinct()
    )


def lock_score_edit_scope_for_session(
    *,
    session_id: int,
    tenant: Any,
) -> tuple[Any, list[int]]:
    """Lock a score-edit session graph in deterministic order."""
    from django.shortcuts import get_object_or_404

    from apps.domains.lectures.models import Session

    scope_ids = score_edit_scope_session_ids(
        session_id=int(session_id),
        tenant=tenant,
    )
    sessions = list(
        Session.objects
        # Score editing never changes Session primary keys.  FOR NO KEY UPDATE
        # still serializes competing editors, while remaining compatible with
        # deferred FK checks from SessionProgress/ScoreEditDraft writes at
        # commit time.  Plain FOR UPDATE can deadlock with a second editor
        # queued on the same session while the first transaction commits.
        .select_for_update(no_key=True, of=("self",))
        .filter(id__in=scope_ids, lecture__tenant=tenant)
        .select_related("lecture")
        .order_by("id")
    )
    current = next(
        (session for session in sessions if int(session.id) == int(session_id)),
        None,
    )
    if current is None:
        get_object_or_404(
            Session,
            id=int(session_id),
            lecture__tenant=tenant,
        )
    return current, scope_ids


def lock_score_edit_scope_for_exam(*, exam_id: int, tenant: Any) -> list[int]:
    """Lock all sessions that can write the same exam-level Result rows."""
    from apps.domains.lectures.models import Session

    scope_ids = list(
        Session.objects
        .filter(exams__id=int(exam_id), lecture__tenant=tenant)
        .order_by("id")
        .values_list("id", flat=True)
        .distinct()
    )
    list(
        Session.objects
        .select_for_update(no_key=True, of=("self",))
        .filter(id__in=scope_ids, lecture__tenant=tenant)
        .order_by("id")
        .values_list("id", flat=True)
    )
    return scope_ids


def progress_policy_meta_for_lecture(lecture: Any) -> dict[str, str]:
    from apps.domains.progress.models import ProgressPolicy

    try:
        policy = ProgressPolicy.objects.filter(lecture=lecture).first()
        return {
            "strategy": str(getattr(policy, "exam_aggregate_strategy", "MAX") or "MAX"),
            "pass_source": str(getattr(policy, "exam_pass_source", "EXAM") or "EXAM"),
        }
    except Exception:
        return {
            "strategy": "MAX",
            "pass_source": "EXAM",
        }


def session_progress_queryset_for_session(session: Any):
    from apps.domains.progress.models import SessionProgress

    return SessionProgress.objects.filter(session=session)


def session_score_enrollment_ids(*, tenant: Any, session: Any) -> list[int]:
    """Return the attendance-first active roster shared by session score reads."""
    return sorted(session_score_enrollment_ids_by_session(tenant=tenant, sessions=[session])[session.id])


def _score_roster_filter(tenant):
    from django.db.models import F
    return {
        "tenant": tenant,
        "session__lecture__tenant": tenant,
        "enrollment__lecture_id": F("session__lecture_id"),
        "enrollment__status": "ACTIVE",
        "enrollment__student__deleted_at__isnull": True,
    }


def student_score_roster_pairs(*, tenant, enrollment_ids):
    """Return only the authorized child's (session, enrollment) pairs."""
    from django.db.models import Exists, OuterRef
    from apps.domains.attendance.models import Attendance
    from apps.domains.enrollment.models import SessionEnrollment

    roster_filter = _score_roster_filter(tenant)
    child = {
        "enrollment_id__in": set(enrollment_ids),
        "enrollment__tenant": tenant,
        "enrollment__student__tenant": tenant,
    }
    attendance = Attendance.objects.filter(**roster_filter)
    attended = attendance.filter(**child).order_by().values_list("session_id", "enrollment_id")
    # Any applicable attendance in the class suppresses roster fallback, even
    # when the child has none. Keep the child filter outside the subquery.
    enrolled = (
        SessionEnrollment.objects.filter(**roster_filter, **child)
        .filter(~Exists(attendance.filter(session_id=OuterRef("session_id"))))
        .order_by().values_list("session_id", "enrollment_id")
    )
    return attended.union(enrolled, all=True)


def session_score_enrollment_ids_by_session(*, tenant: Any, sessions: Iterable[Any]) -> dict[int, set[int]]:
    """Read class-wide attendance precedence once for an entire session history."""
    from apps.domains.attendance.models import Attendance
    from apps.domains.enrollment.models import SessionEnrollment

    session_ids = {session.id for session in sessions}
    roster_filter = {**_score_roster_filter(tenant), "session_id__in": session_ids}
    enrolled = {sid: set() for sid in session_ids}
    attended = {sid: set() for sid in session_ids}
    for model, grouped in ((SessionEnrollment, enrolled), (Attendance, attended)):
        for sid, eid in model.objects.filter(**roster_filter).values_list("session_id", "enrollment_id").distinct():
            grouped[sid].add(eid)
    return {sid: attended[sid] or enrolled[sid] for sid in session_ids}


def session_progress_count_for_session_ids(session_ids: Iterable[int]) -> int:
    from apps.domains.progress.models import SessionProgress

    return SessionProgress.objects.filter(session_id__in=list(session_ids)).count()


def clinic_link_queryset_for_session(
    *,
    session: Any,
    tenant_id: int | None,
    include_manual: bool,
):
    from apps.domains.progress.models import ClinicLink

    qs = ClinicLink.objects.filter(
        session=session,
        session__lecture__tenant_id=tenant_id,
        enrollment__tenant_id=tenant_id,
        enrollment__student__tenant_id=tenant_id,
        enrollment__lecture__tenant_id=tenant_id,
    )
    if tenant_id is not None:
        qs = qs.filter(tenant_id=tenant_id)
    qs = qs.filter(resolved_at__isnull=True)
    if not include_manual:
        qs = qs.filter(is_auto=True)
    return qs.filter(enrollment__status="ACTIVE")


def unresolved_auto_clinic_links_for_enrollments(
    *,
    tenant: Any,
    enrollment_ids: set[int],
    session: Any | None,
):
    from apps.domains.progress.models import ClinicLink

    clinic_qs = ClinicLink.objects.filter(
        is_auto=True,
        resolved_at__isnull=True,
        enrollment_id__in=enrollment_ids,
        tenant=tenant,
        enrollment__tenant=tenant,
        enrollment__student__tenant=tenant,
        enrollment__lecture__tenant=tenant,
        session__lecture__tenant=tenant,
    )
    if session is not None:
        clinic_qs = clinic_qs.filter(session=session)
    return clinic_qs


def stale_homework_completions(*, tenant_id: int, pending_completed: set[tuple[int, int]]):
    """A stale pass must not hide an open target while a score correction is pending."""
    if not pending_completed:
        return set()
    from apps.domains.lectures.models import Session
    from apps.domains.progress.models import ProgressPolicy
    from apps.domains.progress.services.session_calculator import SessionProgressCalculator
    from apps.support.progress.session_calculator_dependencies import failed_homework_score_pairs

    sessions = Session.objects.filter(
        pk__in={sid for _, sid in pending_completed}, lecture__tenant_id=tenant_id,
        lecture__progress_policy__homework_pass_type=ProgressPolicy.HomeworkPassType.SCORE,
    ).select_related("lecture__progress_policy")
    in_range = {
        session.pk for session in sessions
        if SessionProgressCalculator.homework_in_range(session, session.lecture.progress_policy)
    }
    return failed_homework_score_pairs(
        tenant_id=tenant_id, pairs={pair for pair in pending_completed if pair[1] in in_range},
    )


def completed_session_progress_pairs(*, tenant_id: int, session_ids: list[int], enrollment_ids: list[int]) -> set[tuple[int, int]]:
    from django.db.models import Exists, OuterRef

    from apps.domains.progress.models import PendingHomeworkProgress, SessionProgress

    pending = PendingHomeworkProgress.objects.filter(
        tenant_id=tenant_id, enrollment_id=OuterRef("enrollment_id"), session_id=OuterRef("session_id"),
    )
    completed = {
        (eid, sid): waiting
        for eid, sid, waiting in SessionProgress.objects.filter(
            session_id__in=session_ids, enrollment_id__in=enrollment_ids, completed=True,
        ).annotate(waiting=Exists(pending)).values_list("enrollment_id", "session_id", "waiting")
    }
    return completed.keys() - stale_homework_completions(
        tenant_id=tenant_id, pending_completed={pair for pair, waiting in completed.items() if waiting},
    )


def completed_enrollment_ids_for_session(*, session: Any, enrollment_ids: set[int]) -> set[int]:
    pairs = completed_session_progress_pairs(
        tenant_id=session.lecture.tenant_id, session_ids=[session.pk], enrollment_ids=list(enrollment_ids),
    )
    return {eid for eid, _ in pairs}


def attended_clinic_enrollment_ids(*, tenant: Any, enrollment_ids: set[int]) -> set[int]:
    from apps.domains.clinic.models import SessionParticipant

    return set(
        SessionParticipant.objects.filter(
            tenant=tenant,
            enrollment_id__in=enrollment_ids,
            status=SessionParticipant.Status.ATTENDED,
        )
        .values_list("enrollment_id", flat=True)
        .distinct()
    )


def exam_remediation_link_values(
    *,
    enrollment_ids: set[int],
    exam_ids: set[int],
    session_ids: set[int],
    tenant: Any,
) -> list[dict[str, Any]]:
    from apps.domains.progress.models import ClinicLink
    from apps.support.results.assessment_clinic_status import current_clinic_resolution_rows

    current_links = current_clinic_resolution_rows(
        tenant=tenant,
        source_type="exam",
        enrollment_ids=enrollment_ids,
        source_ids=exam_ids,
        session_ids=session_ids,
        extra_fields=("id", "resolution_evidence"),
    )
    return [
        link for link in current_links
        if link["resolved_at"] and link["resolution_type"] in (
            ClinicLink.ResolutionType.EXAM_PASS,
            ClinicLink.ResolutionType.MANUAL_OVERRIDE,
        )
    ]
