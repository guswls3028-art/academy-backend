"""Verify the task's dedicated resources before starting the packaged consumer."""

import json
import os
import time
from pathlib import Path


def start_worker():
    from apps.api.config.settings import jeongseongwon_review_env as review

    kind = os.environ["JSW_WORKER_KIND"]
    if os.environ["WORKER_TYPE"] != {"ai": "CPU", "tools": "TOOLS", "messaging": "MESSAGING"}[kind]:
        raise RuntimeError("The worker image must match the dedicated queue.")
    for name, keys in (
        ("JSW_APP_KEYS", ("SECRET_KEY", "CDN_HLS_SIGNING_SECRET", "MESSAGING_TENANT_BINDING_KEY")),
        ("JSW_R2_KEYS", ("R2_ACCESS_KEY", "R2_SECRET_KEY", "R2_ENDPOINT")),
    ):
        values = json.loads(os.environ.pop(name))
        os.environ.update({key: values[key] for key in keys})
    os.environ.update(review.RESOURCE_ENV)
    os.environ.update(
        DJANGO_SETTINGS_MODULE="apps.api.config.settings.jeongseongwon_review_worker",
        DB_HOST="127.0.0.1", DB_PORT="6432", DB_SSL_MODE="verify-full",
        PGSSLROOTCERT="/review-client-tls/root.crt",
        SOLAPI_MOCK="true", CDN_HLS_BASE_URL=review.ORIGIN + "/media",
        VIDEO_BATCH_JOB_QUEUE="", VIDEO_BATCH_JOB_DEFINITION="",
        VIDEO_BATCH_COMPUTE_ENV_NAME="", VIDEO_JOB_LOCK_TABLE_NAME=review.QUEUE_PREFIX + "video-job-lock",
        AI_WORKER_IDLE_SCALE_IN_ENABLED="0",
    )

    import boto3
    import django
    from botocore.config import Config
    from django.db import connection, OperationalError

    django.setup()
    from apps.core.models import Tenant, TenantDomain
    from libs.redis.client import get_redis_client

    cache = get_redis_client()
    if cache is None or not cache.ping():
        raise RuntimeError("The task-local configuration must reach the dedicated TLS cache.")

    for attempt in range(30):
        try:
            connection.ensure_connection()
            break
        except OperationalError:
            if attempt == 29:
                raise
            time.sleep(1)
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT current_database(), current_user, ssl,
                   has_database_privilege(current_user, %s, 'CONNECT'),
                   has_database_privilege(current_user, %s, 'CONNECT')
            FROM pg_stat_ssl WHERE pid = pg_backend_pid()
        """, ["academy_api_development", os.environ["PRODUCTION_DB_NAME"]])
        if cursor.fetchone() != (review.RESOURCE_ENV["DB_NAME"], review.RESOURCE_ENV["DB_USER"], True, False, False):
            raise RuntimeError("Worker database identity or isolation mismatch.")
    if Tenant.objects.count() != 1 or not TenantDomain.objects.filter(
        tenant_id=review.TENANT_ID, tenant__code=review.TENANT_CODE, tenant__is_active=True,
        host=review.HOST, is_active=True,
    ).exists():
        raise RuntimeError("Dedicated worker tenant or domain mismatch.")
    if kind == "ai":
        from django.db import transaction
        from apps.core.tenant.context import clear_current_tenant, set_current_tenant
        from apps.domains.ai.services.quota import AIQuotaExceeded, consume_ai_quota, get_current_usage

        set_current_tenant(Tenant.objects.get(pk=review.TENANT_ID, code=review.TENANT_CODE))
        try:
            quota_kind = "problem_studio_transcription"
            before = get_current_usage(quota_kind)
            if (before["daily_limit"], before["monthly_limit"]) != (5, 30):
                raise RuntimeError("Unexpected dedicated model limits.")
            with transaction.atomic():
                try:
                    consume_ai_quota(quota_kind, cost=before["daily_limit"] + 1)
                except AIQuotaExceeded as rejected:
                    if rejected.tenant_id != review.TENANT_ID or rejected.limit != before["daily_limit"]:
                        raise RuntimeError("Unexpected model budget rejection.") from None
                else:
                    raise RuntimeError("An excessive model reservation was accepted.")
            if get_current_usage(quota_kind) != before:
                raise RuntimeError("A rejected model reservation changed its counters.")
            print("Verified durable model limits and rejection before provider invocation.", flush=True)
        finally:
            clear_current_tenant()
    connection.close()
    config = Config(connect_timeout=4, read_timeout=8, retries={"total_max_attempts": 2})
    r2 = boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT"], region_name="auto",
                      aws_access_key_id=os.environ["R2_ACCESS_KEY"],
                      aws_secret_access_key=os.environ["R2_SECRET_KEY"], config=config)
    r2.head_bucket(Bucket=review.BUCKET)
    account = "809466760795"
    region = review.RESOURCE_ENV["AWS_REGION"]
    identity = boto3.client("sts", region_name=region, config=config).get_caller_identity()
    role = f"arn:aws:sts::{account}:assumed-role/academy-jsw-review-{kind}-task/"
    if identity["Account"] != account or not identity["Arn"].startswith(role):
        raise RuntimeError("Unexpected worker task identity.")
    sqs = boto3.client("sqs", region_name=region, config=config)
    name = review.QUEUE_PREFIX + kind
    url = sqs.get_queue_url(QueueName=name, QueueOwnerAWSAccountId=account)["QueueUrl"]
    attrs = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn", "SqsManagedSseEnabled"])["Attributes"]
    if attrs != {"QueueArn": f"arn:aws:sqs:{region}:{account}:{name}", "SqsManagedSseEnabled": "true"}:
        raise RuntimeError("Unexpected dedicated worker queue.")
    Path("/tmp/jsw-worker-ready").touch()
    print("Verified dedicated worker role, database, tenant, bucket and queue:", kind, flush=True)
