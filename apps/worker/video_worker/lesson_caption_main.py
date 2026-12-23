"""Generate a proposal from this placement's canonical media. No publication writes."""

import logging
import os
import sys
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

logger = logging.getLogger(__name__)


def transcribe(source):
    from django.conf import settings

    from academy.adapters.video.lesson_speech import decode
    from academy.adapters.video.playback_export import build_playback_mp4

    with tempfile.TemporaryDirectory(prefix="lesson-captions-") as directory:
        work = Path(directory)
        path = work / "lesson.mp4"
        build_playback_mp4(bucket=settings.R2_VIDEO_BUCKET, master_key=source.hls_path, output=path)
        return decode(path, work=work, duration=source.duration)


def process(attempt):
    return _consume(attempt, transcribe)


def _consume(attempt, renderer):
    if not os.environ.get("AWS_BATCH_JOB_ID"):
        raise RuntimeError("Batch required")
    from django.db import transaction
    from django.utils import timezone

    from apps.core.models import TenantMembership
    from apps.core.services.tenant_access import STAFF_ROLES
    from apps.domains.video.models import CaptionJob, LessonCaptions
    from apps.domains.video.services.lesson_captions import LEASE, source_for, validate_cues

    jobs = CaptionJob.objects.filter(attempt=attempt)
    now = timezone.now()
    if not jobs.filter(state="queued", updated_at__gte=now - LEASE).update(state="running", updated_at=now):
        return False
    try:
        job = jobs.select_related("track__video__tenant").get()
        tenant = job.track.video.tenant

        def authorize(lock=False):
            if not TenantMembership.objects.filter(
                tenant=tenant, tenant__is_active=True, role__in=STAFF_ROLES, is_active=True,
                user_id=job.actor_id, user__is_active=True,
            ).exists():
                raise ValueError("access")
            _, source, identity = source_for(tenant, job.track.video_id, lock=lock)
            if identity != job.track.media_identity or not 0 < source.duration <= 14400:
                raise ValueError("source")
            return source

        source = authorize()
        cues = renderer(source)
        validate_cues(cues, source.duration)
        with transaction.atomic():
            authorize(lock=True)
            track = LessonCaptions.objects.select_for_update().get(pk=job.track_id)
            if (track.media_identity != job.track.media_identity or track.jobs.filter(pk__gt=job.pk).exists()
                    or not jobs.filter(state="running", updated_at__gte=timezone.now() - LEASE).update(
                        state="ready", updated_at=timezone.now(),
                    )):
                raise ValueError("superseded")
            track.proposal = cues
            track.revision = uuid4()
            track.save(update_fields=["proposal", "revision", "updated_at"])
    except Exception as exc:
        logger.warning("LESSON_CAPTION_FAILED attempt=%s kind=%s", attempt, type(exc).__name__)
        failure = str(exc) if isinstance(exc, ValueError) and str(exc) in (
            "source", "access", "superseded", "no_speech", "caption_limits",
        ) else "processing"
        jobs.filter(state="running").update(state="failed", failure=failure, updated_at=timezone.now())
        return False
    return True


def main():
    if len(sys.argv) != 2 or not os.environ.get("DJANGO_SETTINGS_MODULE") or not os.environ.get("AWS_BATCH_JOB_ID"):
        return 2
    import django
    from django.apps import apps

    # The isolated canary calls the entrypoint inside an initialized Django runtime.
    # A second setup would reconfigure process logging and detach existing handlers.
    if not apps.ready:
        django.setup()
    return 0 if process(UUID(sys.argv[1])) else 1


if __name__ == "__main__":
    raise SystemExit(main())
