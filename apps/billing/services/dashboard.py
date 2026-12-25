"""Read-only billing scopes shared by the developer dashboard and its detail lists."""
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from apps.billing.models import Invoice
from apps.core.models.program import Program


def excluded_tenant_ids():
    excluded = set(getattr(settings, "BILLING_EXEMPT_TENANT_IDS", None) or ())
    owner_id = getattr(settings, "OWNER_TENANT_ID", None)
    if owner_id is not None:
        excluded.add(owner_id)
    return excluded


def active_programs():
    return Program.objects.exclude(tenant_id__in=excluded_tenant_ids()).filter(
        tenant__is_active=True, is_active=True, subscription_status=Program.SubscriptionStatus.ACTIVE,
    )


def expiring_programs():
    today = timezone.localdate()
    return active_programs().filter(subscription_expires_at__range=(today, today + timedelta(days=7)))


def invoices_needing_attention():
    return Invoice.objects.exclude(tenant_id__in=excluded_tenant_ids()).filter(status__in=("OVERDUE", "FAILED"))
