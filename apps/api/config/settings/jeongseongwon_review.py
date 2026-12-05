"""Opt-in public HTTPS origin for the dedicated Jeongseongwon development API."""

import os

from . import jeongseongwon_review_env as review

# Run before base can configure external telemetry or initialize any adapter.
JSW_REVIEW_PROXY_IP = review.validate_review_environment(os.environ)

from .base import *  # noqa: E402,F403

DEBUG = False
JSW_REVIEW_CHAT_ENABLED = True
JSW_REVIEW_EXAM_REPORT_ENABLED = True
ALLOWED_HOSTS = [review.HOST]
API_BASE_URL = SITE_URL = review.ORIGIN
USE_X_FORWARDED_HOST = False
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
TRUSTED_PROXY_CIDRS = JSW_REVIEW_PROXY_IP
SECURE_SSL_REDIRECT = True
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = SECURE_HSTS_PRELOAD = False
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = True
SESSION_COOKIE_DOMAIN = CSRF_COOKIE_DOMAIN = None
SESSION_COOKIE_NAME = "__Host-academy-review-session"
CSRF_COOKIE_NAME = "__Host-academy-review-csrf"
CORS_ALLOWED_ORIGIN_REGEXES = []
CORS_ALLOWED_ORIGINS = CSRF_TRUSTED_ORIGINS = [review.ORIGIN]
TENANT_HEADER_CODE_ALLOWED_HOSTS = TENANT_BYPASS_PATH_PREFIXES = ()

MIDDLEWARE = [
    {
        "apps.api.common.middleware.HealthCheckHostMiddleware": "apps.core.middleware.jeongseongwon_review.ReviewOriginMiddleware",
        "apps.core.middleware.tenant.TenantMiddleware": "apps.core.middleware.jeongseongwon_review.ReviewTenantMiddleware",
    }.get(name, name)
    for name in MIDDLEWARE  # noqa: F405
]

CDN_HLS_BASE_URL = review.ORIGIN + "/media"
CDN_HLS_SIGNING_KEY_ID = "v1"
VIDEO_BATCH_JOB_QUEUE = os.environ.get("VIDEO_BATCH_JOB_QUEUE", "")
VIDEO_BATCH_JOB_DEFINITION = os.environ.get("VIDEO_BATCH_JOB_DEFINITION", "")
VIDEO_BATCH_CONTAINER_NAME = "encoder"
VIDEO_BATCH_SUBMIT_TAGS = {"ManagedBy": "academy-jsw-review", "Tenant": review.TENANT_CODE}
JSW_REVIEW_FEE_PAYMENTS = True
R2_UPLOAD_CHECKPOINT_TABLE = review.QUEUE_PREFIX + "video-upload-checkpoints"
VIDEO_JOB_LOCK_TABLE_NAME = review.QUEUE_PREFIX + "video-job-lock"
MESSAGING_TENANT_BINDING_ENFORCED = True
EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend"
BILLING_EXEMPT_TENANT_IDS = {review.TENANT_ID}
OWNER_TENANT_ID = TEST_TENANT_ID = -1
if os.environ.get("JSW_REVIEW_MOCK_DELIVERY") == "1":
    MESSAGING_COMMON_OWNER_TENANT_ID = review.TENANT_ID
    SOLAPI_KAKAO_PF_ID = "development-mock-pfid"
    SOLAPI_SENDER = "01000000000"
