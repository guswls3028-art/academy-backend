"""Run only after the homework canary proves its isolated Batch, DB and storage identities."""

import os


def verify_caption_processing():
    from django.apps import apps
    from django.db import connection, transaction

    from academy.adapters.video.lesson_speech import packaged_smoke
    from apps.core.models import Tenant, TenantMembership, User
    from apps.core.r2_paths import video_hls_master_path
    from apps.domains.video.models import CaptionJob, LessonCaptions, Video
    from apps.domains.video.services.lesson_captions import source_for
    from apps.worker.video_worker.lesson_caption_main import _consume

    if (not os.environ.get("AWS_BATCH_JOB_ID") or os.environ.get("ACADEMY_RUNTIME_ENV") != "development"
            or connection.settings_dict["NAME"] != "academy_api_development"):
        raise RuntimeError("development_batch_required")
    # Exercise packaged CPU recognition against the image's synthetic voice only.
    # The caller separately round-trips HLS on its owned QA storage prefix.
    cues = packaged_smoke()
    code = "qa-cc-" + os.environ["AWS_BATCH_JOB_ID"].replace("-", "")[:14]
    with transaction.atomic():
        tenant = Tenant.objects.create(code=code, name="QA Captions", is_active=True)
        teacher = User.objects.create_user(username=code, tenant=tenant)
        TenantMembership.ensure_active(tenant=tenant, user=teacher, role="teacher")
        lecture = apps.get_model("lectures", "Lecture").objects.create(
            tenant=tenant, title="QA", name="QA", subject="MATH",
        )
        session = apps.get_model("lectures", "Session").objects.create(lecture=lecture, title="QA", order=1)
        video = Video.objects.create(
            tenant=tenant, session=session, status=Video.Status.READY, title="QA", order=1, duration=12,
        )
        video.hls_path = video_hls_master_path(tenant.pk, video.pk)
        video.save(update_fields=["hls_path"])
        _, _, identity = source_for(tenant, video.pk)
        track = LessonCaptions.objects.create(video=video, media_identity=identity)
        job = CaptionJob.objects.create(track=track, actor_id=teacher.pk)
        if not _consume(job.attempt, lambda _: cues) or _consume(job.attempt, lambda _: cues):
            raise RuntimeError("caption_claim_failed")
        track.refresh_from_db()
        job.refresh_from_db()
        if job.state != "ready" or track.proposal != cues or track.draft or track.published:
            raise RuntimeError("caption_publication_boundary_failed")
        transaction.set_rollback(True)
    if (Tenant.objects.filter(code=code).exists() or User.objects.filter(username=code).exists()
            or CaptionJob.objects.filter(attempt=job.attempt).exists()):
        raise RuntimeError("caption_fixture_cleanup_failed")
