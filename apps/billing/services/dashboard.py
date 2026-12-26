"""Read-only billing scopes shared by the developer dashboard and its detail lists."""
from datetime import timedelta

from django.conf import settings
from django.db.models import Exists, F, OuterRef, Q, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.billing.models import Invoice, PaymentTransaction
from apps.core.models.program import Program


REFUND_STATUSES = ("REFUNDED", "PARTIALLY_REFUNDED")


def with_payment_evidence(invoices):
    """Check the invoice's own tenant ledger without duplicating bills on retries."""
    transactions = PaymentTransaction.objects.filter(
        tenant_id=OuterRef("tenant_id"), invoice_id=OuterRef("pk"),
    )
    refund = Q(status__in=REFUND_STATUSES) | Q(refunded_amount__gt=0)
    return invoices.alias(
        has_payment=Exists(transactions.filter(
            Q(status__in=("SUCCESS", "PROCESSING", "PENDING")) | refund
        )),
        has_refund=Exists(transactions.filter(refund)),
    )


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


def payment_notices(invoices):
    """Read-only projection of bank-transfer bills in the caller's authorized scope."""
    today = timezone.localdate(timezone=timezone.get_default_timezone())
    return (
        with_payment_evidence(invoices).filter(
            Q(bank_transfer_notice__status__in=("SUBMITTED", "REJECTED"))
            | (
                Q(bank_transfer_notice__isnull=True)
                & (Q(status="OVERDUE") | Q(due_date__lte=today))
            ),
            billing_mode="INVOICE_REQUEST",
            status__in=("PENDING", "OVERDUE"),
            paid_at__isnull=True,
            total_amount__gt=0,
            has_payment=False,
        )
        .exclude(tenant_id__in=excluded_tenant_ids())
        .order_by("-period_start", "-period_end", "-id")
        .values(
            "period_start", "period_end", "due_date", "total_amount",
            tenant_name=F("tenant__name"),
            state=Coalesce("bank_transfer_notice__status", Value("UNPAID")),
        )
    )
