"""Request boundaries installed only by the dedicated HTTPS review settings."""

from django.conf import settings
from django.http import JsonResponse

from apps.api.config.settings.jeongseongwon_review_env import HOST, TENANT_CODE, TENANT_ID
from apps.core.middleware.tenant import BYPASS_PATHS, TenantMiddleware
from apps.core.tenant.exceptions import TenantResolutionError
from apps.core.tenant.resolver import _resolve_tenant_from_host


class ReviewOriginMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        hosts = (HOST, HOST + ":443")
        if (
            request.META.get("REMOTE_ADDR") != settings.JSW_REVIEW_PROXY_IP
            or request.META.get("HTTP_HOST", "").lower() not in hosts
            or request.META.get("HTTP_X_FORWARDED_HOST", HOST).lower() not in hosts
            or request.META.get("HTTP_X_FORWARDED_PROTO") != "https"
        ):
            return JsonResponse({"detail": "Invalid review origin."}, status=400)
        path = request.path_info
        platform_paths = (
            "/api/v1/internal/", "/api/v1/core/dev/", "/api/v1/core/tenants/",
            "/api/v1/billing/",
        )
        if path not in BYPASS_PATHS and (not path.startswith("/api/v1/") or path.startswith(platform_paths)):
            return JsonResponse({"detail": "Not found."}, status=404)
        return self.get_response(request)


class ReviewTenantMiddleware(TenantMiddleware):
    def resolve(self, request):
        # Never let a query, header, or login payload replace the active domain mapping.
        tenant = _resolve_tenant_from_host(HOST)
        codes = request.GET.getlist("tenant") + request.GET.getlist("tenant_code")
        if "HTTP_X_TENANT_CODE" in request.META:
            codes.append(request.META["HTTP_X_TENANT_CODE"])
        if (
            tenant is None or tenant.pk != TENANT_ID or tenant.code != TENANT_CODE
            or any(code != TENANT_CODE for code in codes)
            or any(pk != str(tenant.pk) for pk in request.GET.getlist("tenant_id"))
            or (
                request.path_info.rstrip("/") == "/api/v1/core/og-meta"
                and any(host.lower() != HOST for host in request.GET.getlist("hostname"))
            )
        ):
            raise TenantResolutionError(code="tenant_invalid", message="Review academy unavailable.", http_status=404)
        return tenant
