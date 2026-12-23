"""월 청구서에 연결되는 공개 안내, 증빙 및 앱 내 미납 확인 요청."""

import hashlib

from django.db import transaction
from django.db.models import Case, Exists, F, OuterRef, Q, Sum, When
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, ValidationError

from .models import FeeDepositAccount, FeePayment, InvoiceItem, StudentInvoice

UNPAID = ("PENDING", "PARTIAL", "OVERDUE")


class GuideConflict(APIException):
    status_code = 409
    default_detail = "청구서가 변경되었습니다. 최신 내역을 확인한 뒤 다시 선택해 주세요."
    default_code = "fee_guide_changed"


def _revision(*parts):
    return hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()


def invoice_version(invoice):
    return _revision(invoice.tenant_id, invoice.student_id, invoice.id, invoice.updated_at,
                     invoice.status, invoice.paid_amount, invoice.total_amount, len(invoice.reminder_history or []))


def can_remind(invoice):
    return (
        invoice.status in UNPAID and invoice.outstanding_amount > 0
        and invoice.student.tenant_id == invoice.tenant_id and invoice.student.deleted_at is None
    )


def active_reminder(invoice):
    # Any later save, including a payment followed by a reversal on an older API,
    # invalidates the previous notice. Updating only the overdue flag is harmless.
    if invoice.reminder_history and can_remind(invoice):
        last = invoice.reminder_history[-1]
        if (not last.get("closed") and last["at"] == invoice.updated_at.isoformat()
                and last["amount"] == invoice.outstanding_amount):
            return last["at"]
    return None


def visible_items(tenant):
    # Before fee types were snapshotted, only an unchanged source is evidence.
    verified = Q(issued_fee_type="TEXTBOOK") | Q(
        issued_fee_type__isnull=True, fee_template__fee_type="TEXTBOOK",
        fee_template__updated_at__lt=F("created_at"), fee_template__name=F("description"),
    )
    return InvoiceItem.objects.filter(tenant=tenant).filter(
        Q(fee_template__isnull=True) | Q(fee_template__tenant=tenant)
    ).annotate(is_textbook=Case(When(verified, then=True), default=False))


def with_textbooks(queryset, tenant):
    books = visible_items(tenant).filter(invoice_id=OuterRef("pk"), is_textbook=True)
    return queryset.annotate(has_textbooks=Exists(books))


def account_data(tenant, account=None):
    return {
        "bank": account.bank if account else "",
        "number": account.number if account else "",
        "holder": account.holder if account else "",
        "version": _revision(tenant.pk, "deposit", account.updated_at if account else "empty"),
    }


@transaction.atomic
def save_account(tenant, *, expected_version, bank, number, holder):
    account, created = FeeDepositAccount.objects.select_for_update().get_or_create(tenant=tenant)
    current = account_data(tenant, None if created else account)
    if expected_version != current["version"]:
        raise GuideConflict("입금 계좌가 변경되었습니다. 최신 설정을 다시 확인해 주세요.")
    account.bank, account.number, account.holder = bank, number, holder
    account.save()
    return account_data(tenant, account)


def _locked_invoices(tenant, ids):
    rows = list(
        StudentInvoice.objects.filter(
            tenant=tenant, id__in=ids, student__tenant=tenant, student__deleted_at__isnull=True,
        ).select_related("student").order_by("id").select_for_update(of=("self",))
    )
    if len(rows) != len(ids):
        raise NotFound("선택한 청구서를 확인할 수 없습니다. 목록을 새로 조회해 주세요.")
    return rows


@transaction.atomic
def remind(tenant, *, actor, items, request_id):
    versions = {row["id"]: row["expected_version"] for row in items}
    if not versions or len(versions) != len(items):
        raise ValidationError("중복 없이 청구서를 선택해 주세요.")
    rows = _locked_invoices(tenant, versions)
    key = str(request_id)
    batch = _revision(*sorted(versions.items()))
    replays = 0
    for invoice in rows:
        previous = next((r for r in invoice.reminder_history or [] if r["request"] == key), None)
        if previous:
            if previous["batch"] != batch or previous.get("requested_by_id") != actor.pk:
                raise GuideConflict()
            replays += 1
        elif not can_remind(invoice) or versions[invoice.id] != invoice_version(invoice):
            raise GuideConflict()
    if replays:
        if replays != len(rows):
            raise GuideConflict()
        return {"count": len(rows), "replayed": True}
    # Do not suggest an amount from a stale ledger or a mismatched payment.
    balances = dict(FeePayment.objects.filter(
        tenant=tenant, invoice_id__in=versions, status="SUCCESS", student_id=F("invoice__student_id"),
    ).values("invoice_id").annotate(total=Sum("amount")).values_list("invoice_id", "total"))
    if any(balances.get(row.id, 0) != row.paid_amount for row in rows):
        raise GuideConflict("납부 합계와 잔액을 확인해 주세요. 안내를 등록하지 않았습니다.")
    # No task, message or external adapter. Persist only the exact selected set.
    at = timezone.now()
    for invoice in rows:
        invoice.reminder_history = [*(invoice.reminder_history or []), {
            "request": key, "batch": batch, "at": at.isoformat(), "amount": invoice.outstanding_amount,
            "requested_by_id": actor.pk, "requested_by_name": (actor.name or "").strip() or None,
        }]
        invoice.updated_at = at
    StudentInvoice.objects.filter(tenant=tenant).bulk_update(rows, ["reminder_history", "updated_at"])
    return {"count": len(rows), "replayed": False}


def _apply_notes(objects, entries, field):
    updates = {entry["id"]: entry[field] for entry in entries}
    if len(updates) != len(entries) or set(updates) != {obj.pk for obj in objects}:
        raise GuideConflict()
    for obj in objects:
        setattr(obj, field, updates[obj.pk])


@transaction.atomic
def save_guide(tenant, invoice_id, *, expected_version, items, payments, memo):
    invoice, = _locked_invoices(tenant, [invoice_id])
    if invoice.status == "CANCELLED" or invoice_version(invoice) != expected_version:
        raise GuideConflict()
    books = list(visible_items(tenant).filter(invoice=invoice, is_textbook=True))
    receipts = list(FeePayment.objects.filter(
        tenant=tenant, invoice=invoice, student_id=invoice.student_id, status="SUCCESS",
    ))
    _apply_notes(books, items, "textbook_note")
    _apply_notes(receipts, payments, "public_receipt")
    InvoiceItem.objects.filter(tenant=tenant).bulk_update(books, ["textbook_note"])
    FeePayment.objects.filter(tenant=tenant).bulk_update(receipts, ["public_receipt"])
    invoice.memo = memo
    if invoice.reminder_history:
        invoice.reminder_history[-1]["closed"] = True
    invoice.save(update_fields=["memo", "updated_at", "reminder_history"])
    return invoice
