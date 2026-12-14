import os

from apps.core.models import Program, TenantMembership
from apps.core.services.tenant_access import STAFF_ROLES


def weekly_guide_enabled(tenant):
    if tenant is None or not tenant.is_active:
        return False
    code = tenant.code.casefold()
    if code == "movementhui":
        return True
    if os.environ.get("ACADEMY_RUNTIME_ENV") == "development" and code.startswith("qa-"):
        flags = Program.objects.filter(tenant=tenant, is_active=True).values_list("feature_flags", flat=True).first()
        return isinstance(flags, dict) and flags.get("weekly_class_guide") is True
    return False


def guide_membership(tenant, user_id):
    return TenantMembership.objects.filter(
        tenant=tenant,
        user_id=user_id,
        is_active=True,
        user__is_active=True,
        role__in=STAFF_ROLES,
    ).first()


def require_guide_access(request, session):
    from rest_framework.exceptions import NotFound, PermissionDenied

    tenant = getattr(request, "tenant", None)
    if not weekly_guide_enabled(tenant) or session.lecture.tenant_id != tenant.pk:
        raise NotFound()
    member = guide_membership(tenant, getattr(request.user, "pk", None))
    if member is None:
        raise PermissionDenied("현재 학원의 교직원만 주간 안내를 사용할 수 있습니다.")
    return member
