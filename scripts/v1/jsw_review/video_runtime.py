"""Start the packaged lecture encoder only after its task-local isolation checks."""

import json
import os
import re
import sys
import time
from pathlib import Path
from uuid import UUID


def main():
    if sys.argv[1:] == ["configure-pool"]:
        if os.geteuid() != 0 or not os.environ.get("JSW_PROXY_DATABASE"):
            raise RuntimeError("Pool configuration requires the isolated database init container.")
        import jsw_pool_config

        os.environ["RDS_TRUST_BUNDLE"] = Path("/app/jsw-seoul-rds.pem").read_text(encoding="ascii")
        jsw_pool_config.main()
        return 0

    import boto3
    from psycopg2 import OperationalError
    from apps.api.config.settings import jeongseongwon_review_env as review

    region = review.RESOURCE_ENV["AWS_REGION"]
    identity = boto3.client("sts", region_name=region).get_caller_identity()
    if not identity["Arn"].startswith("arn:aws:sts::809466760795:assumed-role/academy-jsw-review-video-task/"):
        raise RuntimeError("Unexpected video job role.")
    job = str(UUID(os.environ["AWS_BATCH_JOB_ID"]))
    sha = os.environ["JSW_VIDEO_RELEASE"]
    parameter = os.environ["JSW_VIDEO_ENV"]
    if not re.fullmatch("[a-f0-9]{40}", sha) or parameter != "/academy/jsw-review/video-env-" + sha + ":1":
        raise RuntimeError("Unexpected worker environment version.")
    row = boto3.client("ssm", region_name=region).get_parameter(Name=parameter)["Parameter"]
    expected = {
        "release": sha,
        "queue": review.VIDEO_QUEUE,
        "bucket": review.BUCKET,
        "db": review.RESOURCE_ENV["DB_NAME"],
        "user": review.RESOURCE_ENV["DB_USER"],
    }
    if row["Version"] != 1 or json.loads(row["Value"]) != expected:
        raise RuntimeError("Review worker resource manifest mismatch.")
    for var, keys in (
        ("JSW_APP_KEYS", ("SECRET_KEY", "CDN_HLS_SIGNING_SECRET", "MESSAGING_TENANT_BINDING_KEY")),
        ("JSW_R2_KEYS", ("R2_ACCESS_KEY", "R2_SECRET_KEY", "R2_ENDPOINT")),
    ):
        values = json.loads(os.environ.pop(var))
        os.environ.update({key: values[key] for key in keys})
    os.environ.update(review.RESOURCE_ENV)
    import secrets

    os.environ.update(
        DJANGO_SETTINGS_MODULE="apps.api.config.settings.jeongseongwon_review",
        DB_HOST="127.0.0.1",
        DB_PORT="6432",
        DB_SSL_MODE="verify-full",
        PGSSLROOTCERT="/review-client-tls/root.crt",
        SOLAPI_MOCK="true",
        API_BASE_URL=review.ORIGIN,
        INTERNAL_WORKER_TOKEN=secrets.token_urlsafe(48),
        R2_UPLOAD_CHECKPOINT_TABLE=review.QUEUE_PREFIX + "video-upload-checkpoints",
        VIDEO_JOB_LOCK_TABLE_NAME=review.QUEUE_PREFIX + "video-job-lock",
    )
    review.validate_review_environment(os.environ)
    if not os.environ.get("VIDEO_BATCH_JOB_DEFINITION"):
        raise RuntimeError("A versioned Batch definition is required.")
    import psycopg2
    import django
    from libs.redis.client import get_redis_client

    django.setup()
    from django.db import connection
    from apps.core.models import Tenant, TenantDomain

    for attempt in range(30):
        try:
            with (
                psycopg2.connect(
                    dbname=review.RESOURCE_ENV["DB_NAME"],
                    user=review.RESOURCE_ENV["DB_USER"],
                    password=os.environ["DB_PASSWORD"],
                    host="127.0.0.1",
                    port=6432,
                    sslmode="verify-full",
                    connect_timeout=3,
                ) as conn,
                conn.cursor() as cur,
            ):
                cur.execute(
                    """SELECT current_database(),current_user,ssl,
                    has_database_privilege(current_user,%s,'CONNECT'),has_database_privilege(current_user,%s,'CONNECT')
                    FROM pg_stat_ssl WHERE pid=pg_backend_pid()""",
                    [os.environ["PRODUCTION_DB_NAME"], "academy_api_development"],
                )
                if cur.fetchone() != (
                    review.RESOURCE_ENV["DB_NAME"],
                    review.RESOURCE_ENV["DB_USER"],
                    True,
                    False,
                    False,
                ):
                    raise RuntimeError("Video database isolation failed.")
            break
        except OperationalError:
            if attempt == 29:
                raise
            time.sleep(1)
    if (
        Tenant.objects.count() != 1
        or not TenantDomain.objects.filter(
            host=review.HOST,
            tenant_id=review.TENANT_ID,
            tenant__code=review.TENANT_CODE,
            is_active=True,
            tenant__is_active=True,
        ).exists()
    ):
        raise RuntimeError("Video tenant mismatch.")
    cache = get_redis_client()
    if cache is None or not cache.ping():
        raise RuntimeError("Dedicated cache unavailable.")
    r2 = boto3.client(
        "s3",
        endpoint_url=os.environ["R2_ENDPOINT"],
        region_name="auto",
        aws_access_key_id=os.environ["R2_ACCESS_KEY"],
        aws_secret_access_key=os.environ["R2_SECRET_KEY"],
    )
    r2.head_bucket(Bucket=review.BUCKET)
    if sys.argv[1:] == ["check"]:
        key = f"qa-jsw-video-canary-{job}"
        if not cache.set(key, job, ex=120, nx=True):
            raise RuntimeError("Unexpected cache key collision.")
        try:
            assert cache.get(key) == job
            object_key = "tenants/12/qa-video/" + key
            r2.put_object(Bucket=review.BUCKET, Key=object_key, Body=job.encode(), IfNoneMatch="*")
            try:
                assert r2.get_object(Bucket=review.BUCKET, Key=object_key)["Body"].read().decode() == job
            finally:
                r2.delete_object(Bucket=review.BUCKET, Key=object_key)
            assert not r2.list_objects_v2(Bucket=review.BUCKET, Prefix=object_key).get("Contents")
        finally:
            cache.delete(key)
        assert not cache.exists(key)
        print("Video role, dedicated DB, authenticated TLS cache and R2 write/read/cleanup verified.", flush=True)
        return 0
    video_job = str(UUID(sys.argv[1]))
    if video_job != os.environ.get("VIDEO_JOB_ID"):
        raise RuntimeError("Invalid video job binding.")
    from apps.domains.video.models import VideoTranscodeJob

    if not VideoTranscodeJob.objects.filter(pk=video_job, tenant_id=review.TENANT_ID).exists():
        raise RuntimeError("Unknown review video job.")
    connection.close()
    os.execv(sys.executable, [sys.executable, "-B", "-m", "apps.worker.video_worker.batch_main", video_job])


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run with verification enabled.")
    sys.exit(main())
