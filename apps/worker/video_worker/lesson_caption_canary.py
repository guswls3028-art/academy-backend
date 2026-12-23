"""Run only after the homework canary proves its isolated Batch, DB and storage identities."""

import os
import re
import sys
from unittest.mock import patch


class _FixtureReader:
    """Map only this transaction's rendition to the exact objects owned by this Batch job."""

    def __init__(self, storage, bucket, master, keys):
        self.storage = storage
        self.bucket = bucket
        self.read = set()
        self.targets = {}
        prefix = f"qa-homework-preview/{os.environ['AWS_BATCH_JOB_ID']}/hls/"
        for key in keys:
            suffix = key.removeprefix(prefix)
            if key == suffix or not re.fullmatch(r"master\.m3u8|v0/index(?:\.m3u8|[0-7]\.ts)", suffix):
                raise RuntimeError("caption_fixture_mismatch")
            self.targets[master.removesuffix("master.m3u8") + suffix] = key
        if master not in self.targets or len(self.targets) < 3:
            raise RuntimeError("caption_fixture_mismatch")

    def get_object(self, *, Bucket, Key):
        if Bucket != self.bucket or Key not in self.targets:
            raise RuntimeError("caption_fixture_mismatch")
        self.read.add(Key)
        return self.storage.get_object(Bucket=Bucket, Key=self.targets[Key])


def verify_caption_processing(storage, bucket, keys):
    from django.apps import apps
    from django.db import connection, transaction

    from academy.adapters.video import playback_export
    from apps.core.models import Tenant, TenantMembership, User
    from apps.core.r2_paths import video_hls_master_path
    from apps.domains.video.models import CaptionJob, LessonCaptions, Video
    from apps.domains.video.services.lesson_captions import source_for
    from apps.worker.video_worker import lesson_caption_main

    if (not os.environ.get("AWS_BATCH_JOB_ID") or os.environ.get("ACADEMY_RUNTIME_ENV") != "development"
            or connection.settings_dict["NAME"] != "academy_api_development"):
        raise RuntimeError("development_batch_required")
    if bucket != "academy-development-artifacts":
        raise RuntimeError("development_bucket_required")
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
            tenant=tenant, session=session, status=Video.Status.READY, title="QA", order=1, duration=6,
        )
        video.hls_path = video_hls_master_path(tenant.pk, video.pk)
        video.save(update_fields=["hls_path"])
        _, _, identity = source_for(tenant, video.pk)
        track = LessonCaptions.objects.create(video=video, media_identity=identity)
        job = CaptionJob.objects.create(track=track, actor_id=teacher.pk)
        reader = _FixtureReader(storage, bucket, video.hls_path, keys)
        # Keep all writes inside the prefix recoverable by the orchestrator after a hard stop.
        # Only redirect the storage keys. Run the actual CLI, remuxer, decoder and claim logic.
        with patch.object(playback_export, "video_bucket_client", return_value=reader), patch.object(
            sys, "argv", [lesson_caption_main.__name__, str(job.attempt)],
        ):
            if lesson_caption_main.main() != 0 or reader.read != set(reader.targets):
                raise RuntimeError("caption_decoder_failed")
            reader.read.clear()
            if lesson_caption_main.main() != 1 or reader.read:
                raise RuntimeError("caption_claim_failed")
        track.refresh_from_db()
        job.refresh_from_db()
        if (job.state != "ready" or not track.proposal or not track.proposal[0]["chapter"]
                or not any(re.search("[가-힣]", row["text"]) for row in track.proposal)
                or track.draft or track.published):
            raise RuntimeError("caption_publication_boundary_failed")
        transaction.set_rollback(True)
    if (Tenant.objects.filter(code=code).exists() or User.objects.filter(username=code).exists()
            or CaptionJob.objects.filter(attempt=job.attempt).exists()):
        raise RuntimeError("caption_fixture_cleanup_failed")
