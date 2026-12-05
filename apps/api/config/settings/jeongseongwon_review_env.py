"""Infrastructure identities accepted by the dedicated, single-academy API image."""

import re
from ipaddress import ip_address

from django.core.exceptions import ImproperlyConfigured


HOST = "dev.xn--oj4bo6fugp3an0c.com"
TENANT_CODE = "jeongseongwon-lab"
TENANT_ID = 12
ORIGIN = f"https://{HOST}"
BUCKET = "academy-development-jsw-review"
QUEUE_PREFIX = "academy-v1-development-jsw-review-"
VIDEO_QUEUE = QUEUE_PREFIX + "video"
VIDEO_DEFINITION = "arn:aws:batch:ap-northeast-2:809466760795:job-definition/" + VIDEO_QUEUE
RESOURCE_ENV = {
    "ACADEMY_RUNTIME_ENV": "development",
    "AWS_REGION": "ap-northeast-2",
    "DB_NAME": "academy_api_development_jsw_review",
    "DB_USER": "academy_api_development_jsw_review_app",
    "R2_REGION": "auto",
    **{f"R2_{kind}_BUCKET": BUCKET for kind in ("AI", "VIDEO", "STORAGE", "EXCEL", "ADMIN")},
    **{f"AI_SQS_QUEUE_NAME_{tier}": QUEUE_PREFIX + "ai" for tier in ("LITE", "BASIC", "PREMIUM")},
    "TOOLS_SQS_QUEUE_NAME": QUEUE_PREFIX + "tools",
    "MESSAGING_SQS_QUEUE_NAME": QUEUE_PREFIX + "messaging",
    "VIDEO_SQS_QUEUE_DELETE_R2": QUEUE_PREFIX + "video-delete-r2",
}


def validate_review_environment(env):
    """Reject inherited shared resources and weak signing material before Django starts."""
    for key, value in RESOURCE_ENV.items():
        if env.get(key) != value:
            raise ImproperlyConfigured(f"{key} must identify the dedicated review service.")
    for key in ("R2_BUCKET", "EXCEL_BUCKET_NAME"):
        if env.get(key, BUCKET) != BUCKET:
            raise ImproperlyConfigured(f"{key} conflicts with the private review bucket.")
    if env.get("AWS_DEFAULT_REGION", env["AWS_REGION"]) != env["AWS_REGION"]:
        raise ImproperlyConfigured("AWS_DEFAULT_REGION must match AWS_REGION.")
    for key in ("R2_ACCESS_KEY", "R2_SECRET_KEY", "DB_HOST", "DB_PASSWORD"):
        if not env.get(key, "").strip():
            raise ImproperlyConfigured(f"{key} is required for the review service.")
    if env.get("DB_SSL_MODE") not in ("require", "verify-ca", "verify-full"):
        raise ImproperlyConfigured("DB_SSL_MODE must require PostgreSQL TLS.")
    if not re.fullmatch(r"https://[0-9a-f]{32}\.r2\.cloudflarestorage\.com", env.get("R2_ENDPOINT", "")):
        raise ImproperlyConfigured("R2_ENDPOINT must be an HTTPS Cloudflare account endpoint.")
    remote_cache = env.get("REDIS_HOST", "") not in ("", "127.0.0.1", "::1")
    if remote_cache and not (
        re.fullmatch(r"(?:master\.)?academy-jsw-review\.[a-z0-9]+\.(?:ng\.0001\.)?apn2\.cache\.amazonaws\.com", env["REDIS_HOST"])
        and env.get("REDIS_TLS") == "true" and env.get("REDIS_PORT") == "6379"
        and env.get("REDIS_DB") == "0" and re.fullmatch(r"[a-f0-9]{64}", env.get("REDIS_PASSWORD", ""))
    ):
        raise ImproperlyConfigured("REDIS_HOST requires the dedicated, authenticated TLS cache.")
    if env.get("VIDEO_BATCH_JOB_QUEUE") or env.get("VIDEO_BATCH_JOB_DEFINITION"):
        if not (remote_cache and env.get("VIDEO_BATCH_JOB_QUEUE") == VIDEO_QUEUE and
                re.fullmatch(re.escape(VIDEO_DEFINITION) + r":[1-9][0-9]*", env.get("VIDEO_BATCH_JOB_DEFINITION", ""))):
            raise ImproperlyConfigured("VIDEO_BATCH_JOB_QUEUE and VIDEO_BATCH_JOB_DEFINITION require the dedicated version and cache.")
    if env.get("SOLAPI_MOCK", "").lower() not in ("1", "true", "yes"):
        raise ImproperlyConfigured("SOLAPI_MOCK must enable the mock provider.")

    for key in (
        "SENTRY_DSN", "DEV_ALERTS_WEBHOOK_URL", "SOLAPI_API_KEY", "SOLAPI_API_SECRET",
        "VAPID_PRIVATE_KEY", "ACADEMY_OPENAI_API_KEY", "OPENAI_API_KEY", "EMBEDDING_OPENAI_API_KEY",
        "ANTHROPIC_API_KEY", "GEMINI_API_KEY",
        "TOSS_PAYMENTS_SECRET_KEY", "TOSS_PAYMENTS_CLIENT_KEY", "BILLING_POPBILL_SECRET_KEY",
        "BILLING_KEY_ENCRYPTION_PRIMARY_KEY", "BILLING_KEY_ENCRYPTION_FALLBACK_KEYS",
        "AWS_ROOT_ACCESS_KEY_ID", "AWS_ROOT_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY", "AWS_PROFILE", "AI_WORKER_INSTANCE_ID", "VIDEO_WORKER_INSTANCE_ID",
        "HOMEWORK_PREVIEW_BATCH_JOB_QUEUE",
        "HOMEWORK_PREVIEW_BATCH_JOB_DEFINITION", "R2_ADMIN_PUBLIC_BASE_URL", "R2_PUBLIC_BASE_URL",
        "MESSAGING_TENANT_BINDING_FALLBACK_KEYS", "MESSAGING_DRY_RUN_TRIGGERS",
    ):
        if env.get(key):
            raise ImproperlyConfigured(f"{key} must be unset for this review API.")
    for key in ("DEBUG", "TOSS_AUTO_BILLING_ENABLED", "BILLING_BANK_TRANSFER_ENABLED", "BILLING_KEY_ENCRYPTION_WRITE_ENABLED"):
        if env.get(key, "").lower() not in ("", "0", "false", "no"):
            raise ImproperlyConfigured(f"{key} must stay disabled.")
    if env.get("BILLING_POPBILL_MODE", "off") != "off":
        raise ImproperlyConfigured("BILLING_POPBILL_MODE must be off.")

    seen = set()
    key_lengths = {
        "DB_PASSWORD": 24, "R2_ACCESS_KEY": 16, "R2_SECRET_KEY": 32,
        "SECRET_KEY": 50, "CDN_HLS_SIGNING_SECRET": 32, "MESSAGING_TENANT_BINDING_KEY": 32,
    }
    for key, length in key_lengths.items():
        value = env.get(key, "")
        if len(value.strip()) < length or len(set(value)) < 5 or value.startswith("django-insecure-") or value in seen:
            raise ImproperlyConfigured(f"{key} must be a strong independent review secret.")
        seen.add(value)

    try:
        proxy = ip_address(env.get("JSW_REVIEW_PROXY_IP", "127.0.0.1"))
    except ValueError as error:
        raise ImproperlyConfigured("JSW_REVIEW_PROXY_IP must be one private IP.") from error
    if not proxy.is_private or proxy.is_unspecified or proxy.is_multicast:
        raise ImproperlyConfigured("JSW_REVIEW_PROXY_IP must be one private IP.")
    return str(proxy)
