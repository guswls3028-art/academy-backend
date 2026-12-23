"""Cross-domain dependency loaders for student video views."""

from __future__ import annotations

from typing import Any


def active_enrollments_for_student(*, tenant: Any, student: Any, include_system: bool = False):
    from apps.domains.enrollment.selectors import active_enrollments_for_student as select

    return select(tenant=tenant, student=student, include_system=include_system)


def get_media_models():
    try:
        from apps.domains.video.models import Video, VideoAccess
    except Exception as exc:
        raise RuntimeError(
            "[CRITICAL] apps.domains.video.models.Video import 실패"
        ) from exc
    return Video, VideoAccess


def get_lecture_models():
    from apps.domains.lectures.models import Lecture, Session

    return Lecture, Session


def get_video_model():
    from apps.domains.video.models import Video

    return Video


def get_video_progress_model():
    from apps.domains.video.models import VideoProgress

    return VideoProgress


def get_video_access_mode():
    from apps.domains.video.models import AccessMode

    return AccessMode


def get_inactive_video_entitlement_error_type():
    from apps.domains.video.services.inactive_entitlements import (
        InactiveVideoEntitlementError,
    )

    return InactiveVideoEntitlementError


def inactive_video_catalog_entitlements_for_student(**kwargs):
    from apps.domains.video.services.inactive_entitlements import (
        catalog_entitlements_for_student,
    )

    return catalog_entitlements_for_student(**kwargs)


def resolve_active_inactive_video_entitlement(**kwargs):
    from apps.domains.video.services.inactive_entitlements import (
        get_active_inactive_video_entitlement,
    )

    return get_active_inactive_video_entitlement(**kwargs)


def update_inactive_entitled_video_progress(**kwargs):
    from apps.domains.video.services.inactive_entitlements import (
        update_inactive_entitled_video_progress as update,
    )

    return update(**kwargs)


def update_student_video_progress(**kwargs):
    from apps.domains.video.services.student_progress import (
        update_student_video_progress as update,
    )

    return update(**kwargs)


def get_video_like_models():
    from apps.domains.video.models import Video, VideoLike

    return Video, VideoLike


def get_video_comment_models():
    from apps.domains.video.models import Video, VideoComment

    return Video, VideoComment


def student_watch_requests(request, student):
    from apps.domains.video.services.attendance_delivery import student_watch_requests as requested
    return requested(request, student)


def resolve_access_modes_for_videos_prefetched(**kwargs):
    from apps.domains.video.services.access_resolver import (
        resolve_access_modes_for_videos_prefetched as resolve,
    )

    return resolve(**kwargs)

def offers_lesson_captions(video, enrollment, policy):
    if (video.visibility != "ENROLLED" or video.source_type != "s3" or video.review_watch_limit_enabled
            or enrollment.status != "ACTIVE" or enrollment.tenant_id != video.tenant_id
            or policy.get("access_mode") != "FREE_REVIEW" or not policy.get("allow_seek")
            or (policy.get("seek") or {}).get("mode") != "free"):
        return False
    from apps.domains.video.models import LessonCaptions

    return LessonCaptions.objects.filter(video_id=video.pk).exclude(published=[]).exists()
