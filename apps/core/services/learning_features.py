"""Shared learning tools on an already resolved academy. Role checks stay with each domain."""
from apps.core.models import Program


def learning_features_enabled(tenant, *, program=None):
    if not getattr(tenant, "pk", None) or not tenant.is_active:
        return False
    if program is not None:
        # Public bootstrap already loaded this program and its tenant together.
        return program.tenant_id == tenant.pk and program.is_active
    return Program.objects.filter(tenant=tenant, is_active=True, tenant__is_active=True).exists()
