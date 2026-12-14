from apps.core.services.tenant_access import get_authorized_tenant_role, user_has_active_staff_access


def can_send_messages(request, tenant) -> bool:
    user = request.user
    return bool(user and user.is_authenticated and user_has_active_staff_access(user, tenant))


def can_manage_messaging_settings(request, tenant) -> bool:
    """Only tenant owner/admin may inspect or mutate shared messaging operations."""
    user = request.user
    if not user or not user.is_authenticated or not tenant:
        return False
    return get_authorized_tenant_role(user, tenant) in ("owner", "admin")
