"""Owner consent, one-use redirect state and next-period billing. Never store authKey."""
from datetime import timedelta
from uuid import UUID

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.billing.models import (
    BankTransferNotice, BillingKey, BillingProfile, CardEnrollment, Invoice, PaymentTransaction, TaxInvoiceIssue,
)
from apps.core.models import Program


class EnrollmentConflict(ValueError):
    pass


def configured():
    return bool(
        settings.TOSS_AUTO_BILLING_ENABLED
        and settings.BILLING_KEY_ENCRYPTION_WRITE_ENABLED
        and settings.BILLING_KEY_ENCRYPTION_PRIMARY_KEY
        and any(
            settings.TOSS_PAYMENTS_CLIENT_KEY.startswith(prefix + "_ck_")
            and settings.TOSS_PAYMENTS_SECRET_KEY.startswith(prefix + "_sk_")
            for prefix in ("live", "test")
        )
    )


def available(program):
    return bool(
        configured() and program.is_active and program.tenant.is_active
        and program.tenant_id not in settings.BILLING_EXEMPT_TENANT_IDS
        and program.subscription_status == "active" and not program.cancel_at_period_end
        and program.is_billing_price_ready and program.subscription_expires_at
        and program.subscription_expires_at >= timezone.localdate()
    )


def has_saved_card(program):
    return BillingKey.objects.filter(tenant_id=program.tenant_id, is_active=True).exists()


def enrolled(program):
    return program.billing_mode == "AUTO_CARD" and CardEnrollment.objects.filter(
        tenant_id=program.tenant_id, withdrawn_at=None, used_at__isnull=False,
        billing_key__tenant_id=program.tenant_id, billing_key__is_active=True,
        amount=program.monthly_amounts["total_amount"],
    ).exists()


def _check_terms(program, amount, start):
    if (
        not available(program) or amount != program.monthly_amounts["total_amount"]
        or start != program.subscription_expires_at + timedelta(days=1)
    ):
        raise EnrollmentConflict("구독 조건이 변경되었습니다. 새로고침 후 금액과 첫 결제일을 확인해 주세요.")
    # Caller holds the same Program lock as the scheduler and bank activation.
    open_bills = Invoice.objects.select_for_update().filter(
        tenant_id=program.tenant_id, period_end__gte=start,
    ).exclude(status="VOID")
    bills = list(open_bills[:2])
    if not bills:
        return None
    bill = bills[0]
    if (
        len(bills) != 1 or bill.period_start != start
        or bill.period_end != start + relativedelta(months=1) - timedelta(days=1)
        or bill.status not in ("SCHEDULED", "PENDING") or bill.total_amount != amount
        or bill.paid_at or bill.attempt_count or bill.failed_at
        or PaymentTransaction.objects.filter(invoice=bill).exists()
        or BankTransferNotice.objects.filter(invoice=bill).exists()
        or TaxInvoiceIssue.objects.filter(invoice=bill).exists()
    ):
        raise EnrollmentConflict("다음 기간에 처리 중인 청구가 있습니다. 먼저 청구·수납 내역을 확인해 주세요.")
    return bill


@transaction.atomic
def prepare(tenant_id, owner_id, amount, start):
    program = Program.objects.select_for_update().select_related("tenant").get(tenant_id=tenant_id)
    _check_terms(program, amount, start)
    # Tenant is locked via the joined Program select, serializing profile creation.
    profile = BillingProfile.objects.get_or_create(tenant_id=tenant_id)[0]
    CardEnrollment.objects.filter(
        tenant_id=tenant_id, billing_key=None, withdrawn_at=None,
    ).update(withdrawn_at=timezone.now())
    intent = CardEnrollment.objects.create(
        tenant_id=tenant_id, owner_id=owner_id, amount=amount, first_period=start,
    )
    return profile.provider_customer_key, intent.state


def consume(tenant_id, owner_id, customer, state):
    """Consume before I/O, including ambiguous outcomes. Never replay an auth code."""
    try:
        state = UUID(str(state))
    except ValueError:
        raise EnrollmentConflict("카드 등록 요청이 올바르지 않습니다.") from None
    now = timezone.now()
    if not (
        configured() and isinstance(customer, str) and customer
        and BillingProfile.objects.filter(
            tenant_id=tenant_id, provider_customer_key=customer,
        ).exists()
        and CardEnrollment.objects.filter(
            tenant_id=tenant_id, owner_id=owner_id, state=state, used_at=None,
            withdrawn_at=None, created_at__gte=now - timedelta(minutes=15),
        ).update(used_at=now) == 1
    ):
        raise EnrollmentConflict("유효한 카드 등록 요청이 없습니다. 등록된 카드를 확인한 뒤 다시 시작해 주세요.")
    return state


def lock_terms(tenant_id, state):
    program = Program.objects.select_for_update().get(tenant_id=tenant_id)
    intent = CardEnrollment.objects.select_for_update().filter(
        tenant_id=tenant_id, state=state, withdrawn_at=None, billing_key=None,
        used_at__isnull=False, created_at__gte=timezone.now() - timedelta(minutes=15),
    ).first()
    if intent is None:
        raise EnrollmentConflict("카드 등록 요청이 변경되었습니다. 다시 시작해 주세요.")
    return program, intent, _check_terms(program, intent.amount, intent.first_period)


def activate(program, intent, bill, key):
    """Called inside the card issuance transaction, while holding Program."""
    CardEnrollment.objects.filter(
        tenant_id=program.tenant_id, withdrawn_at=None,
    ).exclude(pk=intent.pk).update(withdrawn_at=timezone.now())
    intent.billing_key = key
    intent.save(update_fields=["billing_key", "updated_at"])
    program.billing_mode = "AUTO_CARD"
    program.next_billing_at = program.subscription_expires_at
    program.save(update_fields=["billing_mode", "next_billing_at", "updated_at"])
    if bill:
        bill.billing_mode = "AUTO_CARD"
        bill.status = "SCHEDULED"
        bill.due_date = bill.period_start
        bill.save(update_fields=["billing_mode", "status", "due_date", "updated_at"])


def withdraw(tenant_id):
    """Invalidate both the current grant and outstanding redirects under Program lock."""
    CardEnrollment.objects.filter(tenant_id=tenant_id, withdrawn_at=None).update(
        withdrawn_at=timezone.now(),
    )


def card_removed(tenant_id):
    withdraw(tenant_id)
    program = Program.objects.get(tenant_id=tenant_id)
    if program.billing_mode != "AUTO_CARD":
        return
    program.billing_mode = "INVOICE_REQUEST"
    program.save(update_fields=["billing_mode", "updated_at"])
    for bill in Invoice.objects.select_for_update().filter(
        tenant_id=tenant_id, billing_mode="AUTO_CARD", status__in=("SCHEDULED", "PENDING", "FAILED"),
        paid_at=None,
    ):
        if PaymentTransaction.objects.filter(invoice=bill).exclude(status="FAILED").exists():
            continue
        bill.billing_mode = "INVOICE_REQUEST"
        bill.status = "PENDING"
        bill.due_date = bill.period_start + timedelta(days=15)
        bill.next_retry_at = None
        bill.save(update_fields=["billing_mode", "status", "due_date", "next_retry_at", "updated_at"])


def allows_charge(program, invoice, key):
    today = timezone.localdate()
    return (
        program.tenant.is_active and program.is_active
        and program.subscription_status in ("active", "grace") and not program.cancel_at_period_end
        and key.billing_profile.tenant_id == program.tenant_id
        and invoice.period_start <= today and invoice.due_date <= today
        and invoice.period_end >= today and not invoice.paid_at
        and program.subscription_expires_at is not None
        and invoice.period_start == program.subscription_expires_at + timedelta(days=1)
        and program.is_billing_price_ready and invoice.total_amount == program.monthly_amounts["total_amount"]
        and not BankTransferNotice.objects.filter(invoice=invoice).exists()
        and CardEnrollment.objects.filter(
            tenant_id=program.tenant_id, billing_key=key, amount=invoice.total_amount,
            first_period__lte=invoice.period_start, used_at__isnull=False, withdrawn_at=None,
        ).exists()
    )
