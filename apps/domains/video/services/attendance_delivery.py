"""General course delivery and revocable in-app prompts. No external notification path."""

import json

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.shortcuts import get_object_or_404
from django.utils.crypto import constant_time_compare, salted_hmac
from rest_framework.exceptions import APIException, ValidationError

from academy.adapters.db.django.repositories_enrollment import session_memberships_for_access
from apps.core.models import TenantMembership
from apps.domains.video.models import (
    AccessMode, Video, VideoAccess, VideoPlaybackSession, VideoProgress, VideoReviewWatchUsage, VideoWatchRequest,
)
from apps.domains.video.services.access_resolver import _resolve_access_mode_loaded
from apps.support.video.attendance_delivery import delivery_attendance, delivery_enrollments, delivery_statuses


class DeliveryConflict(APIException):
    status_code = 409
    default_detail = "수강·출결·시청 상태 또는 배부 설정이 변경되었습니다. 다시 조회해 주세요."


def _course_videos(tenant):
    return Video.objects.filter(
        tenant=tenant, visibility=Video.Visibility.ENROLLED, session__lecture__tenant=tenant,
        session__lecture__is_active=True, session__lecture__is_system=False,
    ).select_related("session__lecture")


def _started(tenant, video_ids, student_ids):
    # Include legitimate history on the tenant library row if an originally
    # public video switched to enrolled access. Never borrow another course.
    history = Q(
        video_id__in=video_ids, enrollment__student_id__in=student_ids, enrollment__tenant=tenant,
        enrollment__lecture__tenant=tenant, enrollment__student__tenant=tenant,
    ) & (Q(enrollment__lecture_id=F("video__session__lecture_id")) | Q(enrollment__lecture__is_system=True))
    progress = VideoProgress.objects.filter(
        history, Q(completed=True) | Q(progress__gt=0) | Q(last_position__gt=0),
    )
    pairs = ("video_id", "enrollment__student_id")
    started = set(progress.values_list(*pairs))
    started.update(VideoPlaybackSession.objects.filter(history).values_list(*pairs).distinct())
    started.update(VideoReviewWatchUsage.objects.filter(
        video_id__in=video_ids, student_id__in=student_ids, used_ms__gt=0,
    ).values_list("video_id", "student_id"))
    return started


def _states(tenant, pairs):
    """Batch read for one video's roster or one student's requested videos."""
    if not pairs:
        return
    video_ids = {video.pk for video, _ in pairs}
    session_ids = {video.session_id for video, _ in pairs}
    enrollment_ids = {enrollment.pk for _, enrollment in pairs}
    attendance = delivery_attendance(tenant, session_ids, enrollment_ids)
    permissions = {
        (row.video_id, row.enrollment_id): row for row in VideoAccess.objects.filter(
            video_id__in=video_ids, enrollment_id__in=enrollment_ids,
        )
    }
    played = _started(tenant, video_ids, {enrollment.student_id for _, enrollment in pairs})
    for video, enrollment in pairs:
        perm = permissions.get((video.pk, enrollment.pk))
        status = attendance.get((video.session_id, enrollment.pk), "UNSET")
        mode = _resolve_access_mode_loaded(video=video, perm=perm, attendance_status=status, progress=None)
        blocked = perm and (perm.access_mode == AccessMode.BLOCKED or perm.rule == "blocked")
        yield {
            "enrollment_id": enrollment.pk, "student_id": enrollment.student_id,
            "attendance_status": status,
            "override": "blocked" if blocked else "allow" if perm and perm.is_override else None,
            "can_watch": video.status == Video.Status.READY and status != "SECESSION" and mode != AccessMode.BLOCKED,
            "started": (video.pk, enrollment.student_id) in played or bool(perm and perm.proctored_completed_at),
        }


def _snapshot(tenant, video):
    roster = delivery_enrollments(tenant, video.session)
    active_users = set(TenantMembership.objects.filter(
        tenant=tenant, role="student", is_active=True, user__is_active=True,
        user_id__in=[enrollment.student.user_id for enrollment in roster],
    ).values_list("user_id", flat=True))
    prompts = dict(VideoWatchRequest.objects.filter(
        video=video, enrollment_id__in=[e.pk for e in roster],
    ).values_list("enrollment_id", "requested_at"))
    students = []
    for enrollment, state in zip(roster, _states(tenant, [(video, e) for e in roster])):
        requested = enrollment.pk in prompts and not state["started"]
        students.append({
            **state, "student_name": enrollment.student.name, "requested": requested,
            "can_request": (
                state["can_watch"] and not state["started"] and not requested
                and enrollment.student.user_id in active_users
            ),
        })
    data = {
        "allowed_statuses": video.attendance_allowed_statuses, "statuses": delivery_statuses(), "students": students,
    }
    data["version"] = salted_hmac(
        "video.attendance_delivery",
        json.dumps([tenant.pk, video.pk, video.session_id, video.policy_version, data, prompts],
                   sort_keys=True, default=str),
        algorithm="sha256",
    ).hexdigest()
    return data


def delivery(tenant, video_id):
    return _snapshot(tenant, get_object_or_404(_course_videos(tenant), pk=video_id))


@transaction.atomic
def update_delivery(tenant, video_id, data):
    video = get_object_or_404(_course_videos(tenant).select_for_update(of=("self",)), pk=video_id)
    current = _snapshot(tenant, video)
    if not constant_time_compare(current["version"], data["expected_version"]):
        raise DeliveryConflict()
    statuses = data["allowed_statuses"]
    if statuses is not None:
        options = [option["value"] for option in current["statuses"]]
        if len(statuses) != len(set(statuses)) or not set(statuses).issubset(options):
            raise ValidationError("중복 없이 현재 선택할 수 있는 출결을 지정해 주세요.")
        statuses = [value for value in options if value in statuses]
    if statuses != video.attendance_allowed_statuses:
        video.attendance_allowed_statuses = statuses
        video.policy_version += 1
        video.save(update_fields=["attendance_allowed_statuses", "policy_version", "updated_at"])
    return _snapshot(tenant, video)


@transaction.atomic
def change_requests(tenant, video_id, data):
    video = get_object_or_404(_course_videos(tenant).select_for_update(of=("self",)), pk=video_id)
    current = _snapshot(tenant, video)
    selected = set(data["enrollment_ids"])
    if not selected or len(selected) != len(data["enrollment_ids"]):
        raise ValidationError("학생을 한 명 이상 중복 없이 선택해 주세요.")
    rows = [row for row in current["students"] if row["enrollment_id"] in selected]
    if len(rows) != len(selected):
        raise DeliveryConflict()
    requesting = data["action"] == "request"
    if requesting and any(not row["can_watch"] or row["started"] for row in rows):
        raise DeliveryConflict()
    # A lost success response must not create another prompt or reset its timestamp.
    if all(row["requested"] == requesting for row in rows):
        return current
    if not constant_time_compare(current["version"], data["expected_version"]):
        raise DeliveryConflict()
    if requesting:
        if not all(row["can_request"] or row["requested"] for row in rows):
            raise DeliveryConflict()
        VideoWatchRequest.objects.bulk_create([
            VideoWatchRequest(video=video, enrollment_id=row["enrollment_id"])
            for row in rows if not row["requested"]
        ])
    else:
        VideoWatchRequest.objects.filter(video=video, enrollment_id__in=selected).delete()
    saved = _snapshot(tenant, video)
    if requesting and selected != {
        row["enrollment_id"] for row in saved["students"]
        if row["enrollment_id"] in selected and row["requested"] and row["can_watch"]
    }:
        raise DeliveryConflict()
    return saved


def student_watch_requests(request, student):
    tenant = request.tenant
    if (
        getattr(request, "student_support_session", None) is not None
        or student.user_id != request.user.pk or student.tenant_id != tenant.pk
        or not TenantMembership.objects.filter(
            tenant=tenant, user=request.user, role="student", user__is_active=True, is_active=True,
        ).exists()
    ):
        return []
    members = session_memberships_for_access(tenant_id=tenant.pk).filter(
        session_id=OuterRef("video__session_id"), enrollment_id=OuterRef("enrollment_id"),
    )
    prompts = list(VideoWatchRequest.objects.filter(
        Exists(members), enrollment__student=student, enrollment__tenant=tenant, enrollment__status="ACTIVE",
        video_id__in=_course_videos(tenant).filter(status=Video.Status.READY).values("pk"),
    ).select_related("video__session__lecture", "enrollment").order_by("-requested_at", "-pk"))
    states = _states(tenant, [(row.video, row.enrollment) for row in prompts])
    return [
        {
            "video_id": prompt.video_id, "title": prompt.video.title, "enrollment_id": prompt.enrollment_id,
            "session_id": prompt.video.session_id, "session_title": prompt.video.session.title,
            "lecture_id": prompt.video.session.lecture_id, "lecture_title": prompt.video.session.lecture.title,
            "requested_at": prompt.requested_at.isoformat(),
        }
        for prompt, state in zip(prompts, states) if state["can_watch"] and not state["started"]
    ]
