"""Teacher-reviewed, opt-in lesson captions. No player depends on a successful job."""

import hashlib
from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import APIException, NotFound, ValidationError

from academy.adapters.compute.aws_batch import submit_lesson_caption_job
from apps.core.models import Tenant
from apps.domains.video.models import CaptionJob, LessonCaptions, Video

from .playback_export import _active_placement, _batch_target, _canonical
from .video_placements import resolve_media_source


class StaleCaption(APIException):
    status_code = 409
    default_detail = "영상이나 자막이 변경되었습니다. 편집 내용을 복사해 두고 새로 불러와 주세요."


class CaptionUnavailable(APIException):
    status_code = 503
    default_detail = "자동 자막을 시작하지 못했습니다. 기존 자막은 유지됩니다. 잠시 후 다시 시도해 주세요."


LIVE = (CaptionJob.State.QUEUED, CaptionJob.State.RUNNING)
LEASE = timedelta(hours=4, minutes=30)


def source_for(tenant, video_id, *, lock=False):
    videos = Video.objects.filter(
        tenant=tenant, session__lecture__tenant=tenant, status=Video.Status.READY,
        source_type=Video.SourceType.UPLOADED, visibility=Video.Visibility.ENROLLED,
    ).select_related("session__lecture")
    if lock:
        videos = videos.select_for_update(of=("self",))
    video = get_object_or_404(videos, pk=video_id if 0 < video_id < 2**63 else 0)
    source = resolve_media_source(video, lock=lock)
    if not _canonical(source) or not _active_placement(video, source) or not source.duration:
        raise NotFound("재생 준비가 끝난 수강생 전용 영상에서 사용할 수 있습니다.")
    # A durable media fingerprint must survive key rotation and independent API/Batch settings.
    # It is internal only. The editor version below remains a signed token.
    media = hashlib.sha256(repr((
        "video.caption.media.v1",
        tenant.pk, video.pk, video.session_id, source.pk, source.duration, source.current_job_id, source.hls_path,
    )).encode("utf-8")).hexdigest()
    return video, source, media


def snapshot(track, source, media, video):
    job = track.jobs.order_by("-pk").first() if track else None
    expired = job and job.state in LIVE and job.updated_at < timezone.now() - LEASE
    return {
        "version": salted_hmac("video.caption.editor", repr((
            media, getattr(track, "revision", None), getattr(job, "attempt", None), getattr(job, "state", None),
        )), algorithm="sha256").hexdigest(),
        "review_limited": video.review_watch_limit_enabled,
        "duration": source.duration, "media_changed": bool(track and track.media_identity != media),
        "state": ("failed" if expired else job.state) if job else "idle",
        "failure": ("timeout" if expired else job.failure) if job else "",
        "proposal": track.proposal if track else [],
        "draft": track.draft if track else [],
        "published": bool(track and track.published and track.media_identity == media),
        "published_matches": bool(track and track.published and track.published == track.draft),
    }


def read(tenant, video_id):
    video, source, media = source_for(tenant, video_id)
    return snapshot(LessonCaptions.objects.filter(video=video).first(), source, media, video)


def validate_cues(rows, duration):
    previous = 0
    if not rows or len(rows) > 6000:
        raise ValidationError("자막을 1개 이상 6,000개 이하로 입력해 주세요.")
    for i, row in enumerate(rows, 1):
        if not previous <= row["start"] < row["end"] <= duration * 1000:
            raise ValidationError(f"{i}번째 시작과 끝 시각을 확인해 주세요. 앞 자막과 겹칠 수 없습니다.")
        previous = row["end"]


def _schedule(tenant, track, actor):
    now = timezone.now()
    jobs = CaptionJob.objects.filter(track__video__tenant=tenant)
    if jobs.filter(state__in=LIVE, updated_at__gte=now - LEASE).count() >= 2:
        raise ValidationError("학원에서 이미 두 영상을 처리 중입니다. 완료된 뒤 다시 시도해 주세요.")
    if jobs.filter(track=track, created_at__gte=now - timedelta(hours=1)).count() >= 3:
        raise ValidationError("이 영상은 한 시간에 세 번까지 요청할 수 있습니다.")
    try:
        queue, definition, region = _batch_target()
    except APIException as exc:
        raise CaptionUnavailable() from exc
    job = CaptionJob.objects.create(track=track, actor_id=actor.pk)

    def enqueue():
        try:
            if not submit_lesson_caption_job(
                attempt=str(job.attempt), queue_name=queue, job_definition=definition, region=region,
            ):
                raise RuntimeError("not_submitted")
        except Exception:
            CaptionJob.objects.filter(pk=job.pk, state="queued").update(
                state="failed", failure="queue", updated_at=timezone.now(),
            )

    transaction.on_commit(enqueue)


@transaction.atomic
def change(tenant, video_id, actor, data):
    action = data["action"]
    if action == "generate":
        Tenant.objects.select_for_update(no_key=True).get(pk=tenant.pk, is_active=True)
    video, source, media = source_for(tenant, video_id, lock=True)
    track = LessonCaptions.objects.select_for_update().filter(video=video).first()
    current = snapshot(track, source, media, video)
    if current["version"] != data["expected_version"]:
        raise StaleCaption()
    if not track:
        track = LessonCaptions.objects.create(video=video, media_identity=media)
    if current["media_changed"] and action not in ("withdraw", "save"):
        raise StaleCaption()
    if action == "generate":
        if source.duration > 14400:
            raise ValidationError("자동 자막은 4시간 이하 영상에서 가능합니다. 직접 입력할 수 있습니다.")
        if current["state"] not in LIVE:
            _schedule(tenant, track, actor)
    elif action == "save":
        validate_cues(data["cues"], source.duration)
        if current["media_changed"]:
            track.media_identity = media
            track.published = []
            track.proposal = []
            track.jobs.filter(state__in=LIVE).update(state="failed", failure="source", updated_at=timezone.now())
        track.draft = data["cues"]
    elif action == "publish":
        if video.review_watch_limit_enabled:
            raise ValidationError("복습 횟수 제한이 있는 영상에서는 자막을 공개할 수 없습니다.")
        validate_cues(track.draft, source.duration)
        track.published = track.draft
    elif action == "withdraw":
        track.published = []
    track.revision = uuid4()
    track.save()
    return snapshot(track, source, media, video)
