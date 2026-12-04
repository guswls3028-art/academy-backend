# PATH: apps/core/middleware/tenant.py
from __future__ import annotations

import logging

from django.conf import settings
from django.http import JsonResponse

from apps.core.tenant.context import set_current_tenant, clear_current_tenant
from apps.core.tenant.resolver import resolve_tenant_from_request
from apps.core.tenant.exceptions import TenantResolutionError

logger = logging.getLogger(__name__)

# 테넌트 해석 없이 통과시키는 경로 (ALB/컨테이너 health check용)
BYPASS_PATHS = {"/health", "/health/", "/healthz", "/healthz/", "/readyz", "/readyz/"}

# 외부 시스템(PG 등)이 호출하는 공개 엔드포인트 — 테넌트 해석 불가/불필요
# 페이로드 내 order_id/tenant_id로 자체 라우팅함.
BYPASS_PREFIXES = (
    "/api/v1/billing/webhooks/",
)


def _path_matches_prefix(path: str, prefix: str) -> bool:
    prefix = (prefix or "").strip()
    if not prefix:
        return False
    if path.startswith(prefix):
        return True
    trimmed_prefix = prefix.rstrip("/")
    return bool(trimmed_prefix and path.rstrip("/") == trimmed_prefix)


def _is_tenant_bypass_path(path: str) -> bool:
    if any(path.startswith(p) for p in BYPASS_PREFIXES):
        return True
    configured_prefixes = getattr(settings, "TENANT_BYPASS_PATH_PREFIXES", ())
    return any(_path_matches_prefix(path, str(prefix)) for prefix in configured_prefixes)


class TenantMiddleware:
    """
    Enterprise Tenant Middleware (Domain 1:1)

    - Request 단위 tenant 확정
    - tenant source: request.get_host() -> TenantDomain.host
    - bypass path만 tenant=None 허용

    ✅ 개선(봉인 레벨):
    - request 처리 종료 후, 어떤 경우에도 clear_current_tenant() (finally)
      -> contextvars 누수/오염 방지
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def resolve(self, request):
        return resolve_tenant_from_request(request)

    def __call__(self, request):
        clear_current_tenant()
        request.tenant = None  # type: ignore[attr-defined]

        # Health 계열 + 외부 웹훅은 어떤 경우에도 tenant resolve 금지
        path = (getattr(request, "path", "") or "/").strip() or "/"
        norm = path.rstrip("/") or "/"
        if (
            path in BYPASS_PATHS
            or norm in ("/health", "/healthz", "/readyz")
            or _is_tenant_bypass_path(path)
        ):
            try:
                return self.get_response(request)
            finally:
                clear_current_tenant()

        try:
            tenant = self.resolve(request)
        except TenantResolutionError as e:
            # tenant context는 이미 clear 상태 (403=tenant_inactive, 404=tenant_invalid 등)
            payload = {
                "detail": "tenant resolution failed",
                "code": e.code,
                "message": e.message,
            }
            host = getattr(request, "META", {}).get("HTTP_HOST", "")
            if host:
                payload["host"] = host.split(":")[0].strip().lower()
            if e.code == "tenant_invalid" and payload.get("host") in ("localhost", "127.0.0.1"):
                payload["hint"] = "Run: python manage.py ensure_localhost_tenant"
            return JsonResponse(payload, status=e.http_status)
        except Exception as e:
            logger.exception("Tenant resolution unexpected error: %s", e)
            host = getattr(request, "META", {}).get("HTTP_HOST", "")
            payload = {
                "detail": "tenant resolution failed",
                "code": "server_error",
                "message": "일시적인 서비스 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
            }
            if host:
                payload["host"] = host.split(":")[0].strip().lower()
            return JsonResponse(payload, status=500)

        try:
            if tenant is not None:
                request.tenant = tenant  # type: ignore[attr-defined]
                set_current_tenant(tenant)

                # ── 구독 만료 체크 (로그인/공개 페이지는 허용) ──
                if not _is_subscription_exempt_path(path):
                    subscription_err = _check_subscription(tenant, request)
                    if subscription_err is not None:
                        return subscription_err

            response = self.get_response(request)

            if tenant is not None:
                response["X-Tenant-Code"] = tenant.code
                response["X-Tenant-Id"] = str(tenant.id)

            return response
        finally:
            # ✅ 어떤 예외/리턴 경로든 tenant 컨텍스트 종료
            clear_current_tenant()


# ── 구독 만료 시 허용할 경로 (로그인, 인증, 헬스 등) ──
_SUBSCRIPTION_EXEMPT_PREFIXES = (
    "/api/v1/auth/",
    "/api/v1/token/",
    "/api/v1/students/registration",
    "/api/v1/students/password",
    "/api/v1/core/me",
    "/api/v1/core/program",
    "/api/v1/core/subscription",
    "/api/v1/core/legal-config",
    "/api/v1/billing/",  # 결제 관련 API는 만료 후에도 접근 가능해야 함
    "/admin/",
    "/static/",
    "/media/",
)


def _is_subscription_exempt_path(path: str) -> bool:
    """구독 체크를 면제할 경로 (로그인, 프로필, 구독 정보 조회 등)"""
    for prefix in _SUBSCRIPTION_EXEMPT_PREFIXES:
        if path.startswith(prefix):
            return True
    return False


def _check_subscription(tenant, request) -> JsonResponse | None:
    """
    구독 만료 검사.
    - 비면제 tenant에 Program이 없으면 구성 오류로 503 fail-closed
    - 만료 시 402 Payment Required 반환
    """
    try:
        if getattr(settings, "BILLING_TEST_BYPASS_SUBSCRIPTION", False):
            return None
        if tenant.id in set(
            getattr(settings, "BILLING_EXEMPT_TENANT_IDS", set()) or set()
        ):
            return None
        program = getattr(tenant, "program", None)
        if program is None:
            logger.critical(
                "Subscription Program missing for non-exempt tenant id=%s code=%s",
                tenant.id,
                tenant.code,
            )
            return JsonResponse(
                {
                    "detail": "구독 정보를 확인할 수 없습니다. 관리자에게 문의해 주세요.",
                    "code": "subscription_configuration_error",
                },
                status=503,
            )

        if program.is_subscription_active:
            return None  # 구독 유효

        # 만료 — 402 반환
        return JsonResponse(
            {
                "detail": "구독이 만료되었습니다. 관리자에게 문의하거나 구독을 갱신해 주세요.",
                "code": "subscription_expired",
                "plan": program.billing_plan,
                "expires_at": str(program.service_access_expires_at) if program.service_access_expires_at else None,
                "subscription_expires_at": str(program.subscription_expires_at) if program.subscription_expires_at else None,
                "grace_expires_at": str(program.grace_expires_at) if program.grace_expires_at else None,
            },
            status=402,
        )
    except Exception as e:
        # 구독 체크 실패 시 fail-closed: 서비스 가용성보다 보안/과금 정확성 우선
        logger.exception("Subscription check failed (fail-closed) for tenant %s: %s", tenant.code, e)
        return JsonResponse(
            {
                "detail": "일시적인 서비스 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
                "code": "subscription_check_error",
            },
            status=503,
        )
