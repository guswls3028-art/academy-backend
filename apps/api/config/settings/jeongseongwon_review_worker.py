"""Single-academy workers use the packaged ORM and the dedicated task's resources."""

import os

from django.core.exceptions import ImproperlyConfigured

from . import jeongseongwon_review_env as review

review.validate_review_environment(os.environ)
if os.environ.get("WORKER_TYPE") not in {"CPU", "TOOLS", "MESSAGING"}:
    raise ImproperlyConfigured("Unknown dedicated worker type.")
if (
    os.environ.get("DB_HOST") != "127.0.0.1"
    or os.environ.get("DB_PORT") != "6432"
    or os.environ.get("DB_SSL_MODE") != "verify-full"
    or os.environ.get("PGSSLROOTCERT") != "/review-client-tls/root.crt"
):
    raise ImproperlyConfigured("Review workers require their task-local TLS database proxy.")

from .worker import *  # noqa: E402,F403

OWNER_TENANT_ID = TEST_TENANT_ID = -1
if os.environ.get("WORKER_TYPE") == "MESSAGING":
    MESSAGING_COMMON_OWNER_TENANT_ID = review.TENANT_ID
    SOLAPI_KAKAO_PF_ID = "development-mock-pfid"
    SOLAPI_SENDER = "01000000000"
API_BASE_URL = review.ORIGIN
ALLOWED_HOSTS = [review.HOST]
AI_QUOTA_REQUIRED_TENANT_ID = review.TENANT_ID
AI_USAGE_TRACKING_ENABLED = AI_QUOTA_ENFORCEMENT_ENABLED = True
AI_QUOTA_LIMITS = {
    kind: {"daily": 5, "monthly": 30}
    for kind in (
        "problem_generation", "problem_studio_explanation", "problem_studio_transcription",
        "problem_review_analysis",
    )
}
