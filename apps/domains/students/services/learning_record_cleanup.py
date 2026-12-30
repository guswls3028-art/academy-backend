"""Children of learning records removed by the manual student purge."""

from django.apps import apps
from django.db.models import F, Q


def purge_learning_record_children(*, tenant, student_ids, enrollment_ids) -> None:
    """Called inside the permanent-delete transaction, with the selected students locked."""
    from .lifecycle import StudentLifecycleError

    owned_enrollments = apps.get_model("enrollment.Enrollment")._base_manager.filter(
        pk__in=enrollment_ids, tenant=tenant, lecture__tenant=tenant,
        student_id__in=student_ids, student__tenant=tenant, student__deleted_at__isnull=False,
    )
    schedules = apps.get_model("lectures.SessionScheduleMembership")._base_manager.filter(
        session_enrollment__enrollment_id__in=enrollment_ids,
    )
    owned_schedule = Q(
        session_enrollment__tenant=tenant,
        session_enrollment__enrollment__in=owned_enrollments,
        session_enrollment__session__lecture_id=F("session_enrollment__enrollment__lecture_id"),
        schedule__session_id=F("session_enrollment__session_id"),
    )

    batches = apps.get_model("video.VideoPlaybackEventBatch")._base_manager.filter(
        playback_session__enrollment_id__in=enrollment_ids,
    )
    # Public playback can use the student's system enrollment in the same tenant.
    owned_batch = Q(
        playback_session__enrollment__in=owned_enrollments,
        playback_session__video__tenant=tenant,
        playback_session__video__session__lecture__tenant=tenant,
    ) & (
        Q(playback_session__video__session__lecture_id=F("playback_session__enrollment__lecture_id"))
        | Q(playback_session__video__visibility="PUBLIC", playback_session__enrollment__lecture__is_system=True)
    )

    # Both parent rows are deleted manually, including cancelled and removed plans.
    plans = apps.get_model("clinic.SessionParticipantPlanItem")._base_manager.filter(
        Q(participant__student_id__in=student_ids) | Q(clinic_link__enrollment_id__in=enrollment_ids)
        | Q(participant__enrollment_id__in=enrollment_ids)
    )
    owned_plan = Q(
        participant__tenant=tenant, participant__student_id__in=student_ids,
        participant__student_id=F("clinic_link__enrollment__student_id"),
        clinic_link__tenant=tenant, clinic_link__enrollment__in=owned_enrollments,
        clinic_link__session__lecture_id=F("clinic_link__enrollment__lecture_id"),
    ) & (Q(participant__session__isnull=True) | Q(participant__session__tenant=tenant)) & (
        Q(participant__enrollment__isnull=True)
        | Q(participant__enrollment__in=owned_enrollments,
            participant__enrollment__student_id=F("participant__student_id"))
    )

    groups = ((schedules, owned_schedule), (batches, owned_batch), (plans, owned_plan))
    for rows, owner in groups:
        if rows.exclude(owner).exists():
            raise StudentLifecycleError(
                "cross_tenant_reference", "시간표·영상·클리닉 기록의 학원 또는 학생이 일치하지 않습니다.",
            )
    for rows, owner in groups:
        rows.filter(owner).delete()
