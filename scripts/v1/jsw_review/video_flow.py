"""Submit a synthetic source from the candidate API and verify its stored HLS. Runs inside Fargate."""

import base64
import hashlib
import os
import time
from uuid import UUID


def main():
    import boto3
    import django
    from django.core.management import call_command
    from django.db import connection, transaction
    from django.db.models import Max
    from apps.api.config.settings import jeongseongwon_review_env as review

    django.setup()
    for attempt in range(30):
        try:
            connection.ensure_connection()
            break
        except Exception:
            if attempt == 29:
                raise
            time.sleep(1)
    call_command("check_jsw_review_runtime", production_db=os.environ["PRODUCTION_DB_NAME"])
    from apps.core.models.ops_audit import OpsAuditLog
    from apps.domains.video.models import Video, VideoTranscodeJob
    from apps.domains.video.services.video_encoding import create_job_and_submit_batch
    from libs.redis.client import get_redis_client

    token = str(UUID(os.environ["JSW_VIDEO_CASE"]))
    name = "qa-jsw-video-" + token
    cache = get_redis_client()
    assert cache and cache.ping()
    r2 = boto3.client(
        "s3",
        region_name="auto",
        endpoint_url=os.environ["R2_ENDPOINT"],
        aws_access_key_id=os.environ["R2_ACCESS_KEY"],
        aws_secret_access_key=os.environ["R2_SECRET_KEY"],
    )
    bucket = review.BUCKET
    sample = OpsAuditLog.objects.get(target_tenant_id=12, action="jsw_review.demo_video.v1.ready")
    original = Video.objects.get(tenant_id=12, pk=sample.payload["video_id"], status=Video.Status.READY)
    # Use an original MP4 with seek points. A single HLS playback fragment is not a complete source upload.
    sampledata = base64.b64decode(os.environ.pop("JSW_VIDEO_SAMPLE"), validate=True)
    assert hashlib.sha256(sampledata).hexdigest() == "62720a44d55b541c6454db67400966ce920c3277670dd415a6db42f205b13242"
    raw = f"tenants/12/video/raw/{original.session_id}/{name}.mp4"
    assert not Video.all_with_deleted.filter(tenant_id=12, title=name).exists()
    with transaction.atomic():
        session = type(original.session).objects.select_for_update().get(pk=original.session_id, lecture__tenant_id=12)
        last = Video.objects.filter(tenant_id=12, session=session, folder__isnull=True).aggregate(last=Max("order"))
        video = Video.objects.create(
            tenant_id=12, session=session, title=name, status=Video.Status.UPLOADED, file_key=raw,
            order=(last["last"] or 0) + 1,
        )
    pk = video.pk
    prefix = f"tenants/12/video/hls/{pk}/"
    written = False
    job = None
    try:
        assert not r2.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents")
        r2.put_object(
            Bucket=bucket, Key=raw, Body=sampledata, ContentType="video/mp4", IfNoneMatch="*", Metadata={"qa": token}
        )
        written = True
        attempt = create_job_and_submit_batch(video)
        if not attempt.job:
            raise RuntimeError("Review Batch submit failed: " + str(attempt.reject_reason))
        job = attempt.job
        print("PRIVATE ENCODE", pk, str(job.pk), job.aws_batch_job_id, flush=True)
        for _ in range(160):
            time.sleep(5)
            job.refresh_from_db()
            if job.state not in ("QUEUED", "RUNNING"):
                break
        video.refresh_from_db()
        assert (
            job.state == "SUCCEEDED"
            and video.status == "READY"
            and video.hls_path == prefix + "master.m3u8"
            and 5 <= video.duration <= 7
        ), (job.state, video.status)
        master = r2.get_object(Bucket=bucket, Key=video.hls_path)["Body"].read()
        assert master.startswith(b"#EXTM3U")
        files = r2.list_objects_v2(Bucket=bucket, Prefix=prefix)["Contents"]
        assert any(v["Key"].endswith(".ts") and v["Size"] > 188 for v in files)
        assert r2.head_object(Bucket=bucket, Key=video.thumbnail_r2_key)["ContentLength"] > 0
        print(
            "Verified stored job, duration, master, thumbnail and encoded segment",
            video.duration,
            len(files),
            flush=True,
        )
    finally:
        if job:
            job.refresh_from_db()
            if job.state in ("QUEUED", "RUNNING"):
                raise RuntimeError("Await terminal Batch state before cleanup: " + job.aws_batch_job_id)
        assert Video.all_with_deleted.get(pk=pk, tenant_id=12, title=name).file_key == raw
        if written:
            assert r2.head_object(Bucket=bucket, Key=raw)["Metadata"]["qa"] == token
            r2.delete_object(Bucket=bucket, Key=raw)
        keys = [v["Key"] for v in r2.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents", [])]
        assert all(k.startswith(prefix) for k in keys) and len(keys) < 100
        for k in keys:
            r2.delete_object(Bucket=bucket, Key=k)
        video.hard_delete()
        keys = [f"tenant:12:video:{pk}:{field}" for field in ("status", "progress", "heartbeat", "cancel_requested")]
        cache.delete(*keys)
        assert not cache.exists(*keys)
        assert not r2.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents")
        assert not r2.list_objects_v2(Bucket=bucket, Prefix=raw).get("Contents")
        assert (
            not Video.all_with_deleted.filter(pk=pk).exists()
            and not VideoTranscodeJob.objects.filter(video_id=pk).exists()
        )
        print("Dedicated fixture DB and bucket remaining 0", flush=True)


main()
