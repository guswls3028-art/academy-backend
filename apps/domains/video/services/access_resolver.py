
"""
Single Source of Truth for video access mode resolution.

Business Logic (SSOT):
- Default: FREE_REVIEW (unlimited review, no monitoring, no DB session/event writes)
- PROCTORED_CLASS: Only for students with Attendance.status == "ONLINE" for that session
  - First watch = class substitute: strict policy + monitoring + audit
  - After completion (VideoProgress.completed OR VideoAccess.proctored_completed_at):
    -> automatically FREE_REVIEW for that video
- Offline students: majority, never monitored
"""

from typing import Iterable, Mapping, Optional

from apps.domains.video.models import Video, AccessMode
from apps.domains.video.policy import is_video_progress_complete
from academy.adapters.db.django import repositories_video as video_repo


def has_completed_proctored_watch(*, video: Video, enrollment) -> bool:
    perm = video_repo.video_access_get(video, enrollment)
    if perm and perm.proctored_completed_at is not None:
        return True
    progress = video_repo.video_progress_get(video, enrollment)
    return bool(progress and is_video_progress_complete(progress.progress, progress.completed))


def is_completed_review_transition(
    *, video: Video, enrollment, token_access_mode, access_mode: AccessMode,
) -> bool:
    """Allow an existing monitored grant to finish after completion, subject to scope/pv checks."""
    return (
        token_access_mode == AccessMode.PROCTORED_CLASS.value
        and access_mode == AccessMode.FREE_REVIEW
        and getattr(enrollment, "status", None) == "ACTIVE"
        and has_completed_proctored_watch(video=video, enrollment=enrollment)
    )


def _resolve_access_mode_loaded(
    *,
    perm,
    attendance_status: Optional[str],
    progress,
    video=None,
) -> AccessMode:
    if perm and (
        perm.access_mode == AccessMode.BLOCKED
        or getattr(perm, "rule", None) == "blocked"
    ):
        return AccessMode.BLOCKED

    if perm and getattr(perm, "is_override", False):
        if perm.access_mode != AccessMode.PROCTORED_CLASS:
            return AccessMode(perm.access_mode)
    else:
        # A policy can only narrow general course access. The membership,
        # PUBLIC, direct and inactive gates remain in the access context.
        allowed = getattr(video, "attendance_allowed_statuses", None)
        if allowed is not None and video.visibility == Video.Visibility.ENROLLED:
            status = attendance_status if attendance_status is not None else "UNSET"
            if not isinstance(allowed, list) or status not in allowed or status == "SECESSION":
                return AccessMode.BLOCKED
        if attendance_status != "ONLINE":
            return AccessMode.FREE_REVIEW

    # 완료 기준 이상 시청 = 의무 완수. FREE_REVIEW로 자동 전환.
    # 동기화는 progress_views.VideoProgressViewSet.perform_update에서 proctored_completed_at에 시각을
    # 박아 두므로, Redis/DB lag 상황에도 다음 resolve가 안정적으로 FREE_REVIEW를 반환한다.
    if progress and is_video_progress_complete(progress.progress, progress.completed):
        return AccessMode.FREE_REVIEW

    if perm and perm.proctored_completed_at is not None:
        return AccessMode.FREE_REVIEW

    return AccessMode.PROCTORED_CLASS


def resolve_access_mode(
    *,
    video: Video,
    enrollment,
    session_id: Optional[int] = None,
) -> AccessMode:
    """
    Resolve access mode for a video-enrollment pair (SSOT).

    Given: video, enrollment (session from video.session)
    1) BLOCKED if explicit VideoAccess override says so
    2) Explicit overrides take precedence over attendance defaults
    3) Otherwise ONLINE => PROCTORED_CLASS; other attendance => FREE_REVIEW
    4) For supervised candidates, check progress or proctored_completed_at
       - Completed => FREE_REVIEW
       - Not completed => PROCTORED_CLASS
    """
    perm = video_repo.video_access_get(video, enrollment)

    if perm and (
        perm.access_mode == AccessMode.BLOCKED
        or getattr(perm, "rule", None) == "blocked"
    ):
        return AccessMode.BLOCKED

    session = video.session
    if video.visibility == Video.Visibility.PUBLIC and session and enrollment.lecture_id != session.lecture_id:
        attendance = video_repo.public_video_attendance(session, enrollment)
    else:
        attendance = video_repo.attendance_filter_session_enrollment(session, enrollment).first()
    attendance_status = attendance.status if attendance else None

    progress = None
    if attendance_status == "ONLINE" or (
        perm and perm.is_override and perm.access_mode == AccessMode.PROCTORED_CLASS
    ):
        progress = video_repo.video_progress_get(video, enrollment)

    return _resolve_access_mode_loaded(
        video=video,
        perm=perm,
        attendance_status=attendance_status,
        progress=progress,
    )


def resolve_access_modes_prefetched(
    *,
    video: Video,
    enrollments: Iterable,
    progresses_by_enrollment_id: Mapping[int, object],
    access_by_enrollment_id: Mapping[int, object],
    attendance_status_by_enrollment_id: Mapping[int, Optional[str]],
    session_id: Optional[int] = None,
) -> dict[int, AccessMode]:
    """
    Bulk resolve access modes from already-loaded stats maps.

    This preserves resolve_access_mode's decision order while avoiding
    per-enrollment permission/progress/attendance queries in list views.
    """
    member_ids = None
    if getattr(video, "attendance_allowed_statuses", None) is not None and video.visibility == Video.Visibility.ENROLLED:
        enrollments = list(enrollments)
        member_ids = set(video_repo.video_session_memberships(
            tenant_id=video.tenant_id, enrollment_ids=[row.pk for row in enrollments],
        ).filter(session_id=video.session_id, enrollment__status="ACTIVE").values_list("enrollment_id", flat=True))
    modes = {}
    for enrollment in enrollments:
        if member_ids is not None and enrollment.id not in member_ids:
            modes[enrollment.id] = AccessMode.BLOCKED
        else:
            modes[enrollment.id] = _resolve_access_mode_loaded(
                video=video,
                perm=access_by_enrollment_id.get(enrollment.id),
                attendance_status=attendance_status_by_enrollment_id.get(enrollment.id),
                progress=progresses_by_enrollment_id.get(enrollment.id),
            )
    return modes


def resolve_access_modes_for_videos_prefetched(
    *,
    videos: Iterable[Video],
    enrollment,
    progresses_by_video_id: Mapping[int, object],
    access_by_video_id: Mapping[int, object],
    attendance_status: Optional[str],
) -> dict[int, AccessMode]:
    """
    Bulk resolve access modes for one enrollment across many videos.

    Student session video lists already have the video, progress, permission,
    and session attendance rows loaded. Reusing the loaded inputs keeps the
    access-mode decision identical to resolve_access_mode while avoiding one
    permission/progress/attendance query per video.
    """
    return {
        video.id: _resolve_access_mode_loaded(
            video=video,
            perm=access_by_video_id.get(video.id),
            attendance_status=attendance_status,
            progress=progresses_by_video_id.get(video.id),
        )
        for video in videos
    }


def public_playback_record(video, enrollment) -> bool:
    """A PUBLIC video may use the student's own tenant-library row for history."""
    if video.visibility != Video.Visibility.PUBLIC or not enrollment:
        return False
    lecture = enrollment.lecture
    source = getattr(video.session, "lecture", None)
    return bool(
        video.tenant_id == enrollment.tenant_id == lecture.tenant_id == enrollment.student.tenant_id
        and (source is None or source.tenant_id == video.tenant_id)
        and (lecture.is_system or (source and lecture.pk == source.pk))
    )


def get_effective_access_mode(
    *,
    video: Video,
    enrollment,
    session_id: Optional[int] = None,
) -> AccessMode:
    """
    Effective access mode considering admin overrides.
    """
    public = video.visibility == Video.Visibility.PUBLIC
    if public and not public_playback_record(video, enrollment):
        return AccessMode.BLOCKED
    if not public and not video_repo.session_enrollment_exists(video.session, enrollment):
        return AccessMode.BLOCKED

    perm = video_repo.video_access_get(video, enrollment)

    if perm and (
        perm.access_mode == AccessMode.BLOCKED
        or getattr(perm, "rule", None) == "blocked"
    ):
        return AccessMode.BLOCKED

    if not public and getattr(enrollment, "status", None) != "ACTIVE":
        from apps.domains.video.services.inactive_entitlements import (
            get_active_inactive_video_entitlement,
        )

        entitlement = get_active_inactive_video_entitlement(
            video=video,
            enrollment=enrollment,
        )
        return (
            AccessMode(entitlement.access_mode)
            if entitlement is not None
            else AccessMode.BLOCKED
        )

    if perm and perm.is_override:
        if (
            perm.access_mode == AccessMode.PROCTORED_CLASS
            and has_completed_proctored_watch(video=video, enrollment=enrollment)
        ):
            return AccessMode.FREE_REVIEW
        return AccessMode(perm.access_mode)

    return resolve_access_mode(
        video=video,
        enrollment=enrollment,
        session_id=session_id,
    )
