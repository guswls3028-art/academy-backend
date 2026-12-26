"""Tenant-scoped, read-only billing statements and past-due reminders."""

from django.db.models import Case, Count, F, Prefetch, Q, Sum, Value, When

from apps.billing.models import Invoice, PaymentTransaction
from apps.billing.services.dashboard import REFUND_STATUSES, excluded_tenant_ids, with_payment_evidence


_RECEIVED = ("SUCCESS", *REFUND_STATUSES)
_UNSETTLED = Q(
    status__in=("PENDING", "OVERDUE", "FAILED"),
    paid_at__isnull=True,
    total_amount__gt=0,
    has_payment=False,
)
_OPEN = _UNSETTLED & (Q(notice_status__isnull=True) | Q(notice_status="REJECTED"))
_REVIEW = _UNSETTLED & Q(notice_status="SUBMITTED")
_FILTERS = {
    "all": Q(),
    "overdue": Q(is_overdue=True),
    "open": _OPEN,
    "review": _REVIEW,
    "paid": Q(status="PAID", has_refund=False),
    "refunded": Q(has_refund=True),
    "void": Q(status="VOID", has_refund=False),
}
STATEMENT_STATUSES = tuple(_FILTERS)


def _invoices(tenant, today):
    overdue = _OPEN & Q(due_date__lt=today) & ~Q(tenant_id__in=excluded_tenant_ids())
    return (
        with_payment_evidence(Invoice.objects.filter(tenant=tenant))
        .annotate(tenant_name=F("tenant__name"), notice_status=F("bank_transfer_notice__status"))
        .annotate(is_overdue=Case(When(overdue, then=True), default=False))
    )


def overdue_notices(tenant, today):
    return (
        _invoices(tenant, today).filter(is_overdue=True)
        .order_by("due_date", "period_start", "id")
        .values(
            "tenant_name", "period_start", "period_end", "due_date", "total_amount",
            state=Case(
                When(notice_status="REJECTED", then=Value("REJECTED")),
                When(status="FAILED", then=Value("FAILED")),
                default=Value("UNPAID"),
            ),
        )
    )


def statement_invoices(tenant, today, *, status, q, start, end):
    invoices = _invoices(tenant, today).filter(_FILTERS[status])
    if q:
        invoices = invoices.filter(invoice_number__icontains=q)
    if start:
        invoices = invoices.filter(period_start__gte=start)
    if end:
        invoices = invoices.filter(period_start__lte=end)
    return invoices.order_by("-period_start", "-id")


def statement_summary(invoices, tenant):
    # Aggregate the two ledgers separately so retries do not duplicate invoices.
    overdue = Q(is_overdue=True)
    summary = invoices.aggregate(
        overdue_count=Count("pk", filter=overdue),
        overdue_amount=Sum("total_amount", filter=overdue, default=0),
        review_count=Count("pk", filter=_REVIEW),
        review_amount=Sum("total_amount", filter=_REVIEW, default=0),
    )
    amounts = PaymentTransaction.objects.filter(
        tenant=tenant, invoice_id__in=invoices.values("pk"),
    ).aggregate(
        paid_amount=Sum("amount", filter=Q(status__in=_RECEIVED), default=0),
        refunded_amount=Sum("refunded_amount", default=0),
    )
    return {**summary, **amounts}


def statement_rows(invoices, tenant):
    transactions = (
        PaymentTransaction.objects.filter(tenant=tenant)
        .only("invoice_id", "status", "amount", "processed_at", "refunded_amount", "refunded_at")
        .order_by("-created_at", "-id")
    )
    return invoices.annotate(
        deposited_at=F("bank_transfer_notice__deposited_at"),
        submitted_at=F("bank_transfer_notice__submitted_at"),
        reviewed_at=F("bank_transfer_notice__reviewed_at"),
    ).prefetch_related(Prefetch(
        "transactions", queryset=transactions, to_attr="statement_transactions",
    ))


def gross_received(transactions):
    # A refunded payment's amount remains the original receipt. No ledger, no estimate.
    return sum(tx.amount for tx in transactions if tx.status in _RECEIVED)
