# PATH: apps/domains/fees/services.py
"""
수납 관리 서비스 레이어.

핵심 원칙:
- 데이터 정합성 최우선 (select_for_update, atomic)
- 테넌트 격리 절대
- paid_amount 비정규화 필드는 항상 FeePayment SUM으로 재계산
"""

import logging
import re
from datetime import date, timedelta
from itertools import groupby
from operator import attrgetter

from django.apps import apps
from django.db import IntegrityError, transaction
from django.db.models import Count, Sum, Q
from django.utils import timezone

from apps.core.services.jsw_academy import default_recipient, jsw_enabled
from ..models import (
    FeeTemplate,
    StudentFee,
    StudentInvoice,
    InvoiceItem,
    FeePayment,
)
from ..selectors import classified_items

logger = logging.getLogger(__name__)

_BILLING_MONTH_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def lock_student_fee_assignment_scopes(*, tenant, student_ids) -> list[int]:
    """Lock fee assignment scopes in stable order inside an atomic transaction."""
    ordered_ids = sorted(set(student_ids))
    if not ordered_ids:
        return []
    student_model = apps.get_model("students", "Student")
    locked_ids = list(
        student_model.objects
        .select_for_update()
        .filter(tenant=tenant, id__in=ordered_ids, deleted_at__isnull=True)
        .order_by("id")
        .values_list("id", flat=True)
    )
    if locked_ids != ordered_ids:
        raise ValueError("활성 학생 비용 잠금 범위가 현재 학원과 일치하지 않습니다.")
    return locked_ids


# ========================================================
# 청구서 번호 생성
# ========================================================

def _next_invoice_number(tenant, year: int, month: int) -> str:
    """
    FEE-{YYYY}-{MM}-{NNNN} 형식의 청구번호 생성.
    해당 테넌트+연월 내에서 순번 증가.

    반드시 transaction.atomic() 내부에서 호출해야 한다.
    select_for_update()로 해당 연월의 마지막 행을 잠가서
    동시 호출 시 중복 번호 생성을 방지한다.
    """
    prefix = f"FEE-{year}-{month:02d}-"
    # select_for_update: 해당 연월의 모든 invoice를 잠금으로써
    # 동시 트랜잭션이 같은 번호를 읽는 것을 방지한다.
    last_invoice = (
        StudentInvoice.objects
        .select_for_update()
        .filter(tenant=tenant, invoice_number__startswith=prefix)
        .order_by("-invoice_number")
        .only("invoice_number")
        .first()
    )
    if last_invoice:
        try:
            seq = int(last_invoice.invoice_number.split("-")[-1]) + 1
        except (ValueError, IndexError):
            seq = 1
    else:
        seq = 1
    return f"{prefix}{seq:04d}"


# ========================================================
# 월 청구서 일괄 생성
# ========================================================

def generate_monthly_invoices(
    tenant,
    billing_year: int,
    billing_month: int,
    due_date: date,
    created_by=None,
) -> dict:
    """
    해당 월의 청구서를 일괄 생성한다.

    1. 활성 StudentFee (MONTHLY) 조회
    2. 학생별 그룹핑
    3. 학생별로 StudentInvoice + InvoiceItem 생성
    4. 이미 존재하는 청구서(동일 학생+연월)는 skip

    Returns:
        {"created": int, "skipped": int, "errors": list[str]}
    """
    billing_period = f"{billing_year}-{billing_month:02d}"

    # 활성 StudentFee 중 해당 월에 유효한 것만 조회
    # (MONTHLY + ONE_TIME 모두 포함 — ONE_TIME은 아래에서 중복 청구 방지)
    all_student_fees = (
        StudentFee.objects
        .filter(
            tenant=tenant,
            is_active=True,
            fee_template__is_active=True,
            student__deleted_at__isnull=True,
        )
        .select_related("student", "fee_template")
        .order_by("student_id")
    )

    # 이 조회는 학생별 후보 ID를 만드는 용도다. 기간, 청구 주기와 금액은
    # StudentFee/FeeTemplate 잠금 뒤의 최신 행으로만 판단한다.
    student_fees = list(all_student_fees)
    result = {"created": 0, "skipped": 0, "errors": []}

    # 이미 청구서가 있는 학생 목록
    existing_student_ids = set(
        StudentInvoice.objects
        .filter(
            tenant=tenant,
            billing_year=billing_year,
            billing_month=billing_month,
        )
        .exclude(status="CANCELLED")
        .values_list("student_id", flat=True)
    )

    # 학생별 그룹핑
    for student_id, fees_iter in groupby(student_fees, key=attrgetter("student_id")):
        fees = list(fees_iter)

        if student_id in existing_student_ids:
            result["skipped"] += 1
            continue

        student_name = fees[0].student.name if fees else "?"
        # invoice_number race 시 1회 재시도 — 동시 트랜잭션이 같은 seq를 읽는 경우 IntegrityError → retry.
        for attempt in range(2):
            try:
                with transaction.atomic():
                    # StudentFee INSERT 자체는 기존 행 잠금으로 막을 수 없다. 모든
                    # 배정 writer와 공유하는 학생 행을 먼저 잠근 뒤 현재 전체 배정을
                    # 다시 읽어, 후보 스냅샷 이후 commit된 비용도 포함한다.
                    lock_student_fee_assignment_scopes(
                        tenant=tenant,
                        student_ids=[student_id],
                    )
                    exists_now = (
                        StudentInvoice.objects
                        .select_for_update()
                        .filter(
                            tenant=tenant,
                            student_id=student_id,
                            billing_year=billing_year,
                            billing_month=billing_month,
                        )
                        .exclude(status="CANCELLED")
                        .exists()
                    )
                    if exists_now:
                        result["skipped"] += 1
                        break

                    # 후보 조회 뒤 비용/할인/기간/template이 바뀔 수 있으므로,
                    # 잠금 SELECT가 반환한 최신 행만으로 청구 자격과 금액을 다시
                    # 계산한다. 서로 다른 청구월의 ONE_TIME 생성도 이 잠금으로
                    # 직렬화한다.
                    locked_fees = list(
                        StudentFee.objects
                        .select_for_update()
                        .filter(tenant=tenant, student_id=student_id)
                        .order_by("id")
                    )
                    template_ids = sorted({sf.fee_template_id for sf in locked_fees})
                    locked_templates = {
                        template.id: template
                        for template in (
                            FeeTemplate.objects
                            .select_for_update()
                            .filter(tenant=tenant, id__in=template_ids)
                            .order_by("id")
                        )
                    }

                    one_time_template_ids = [
                        template.id
                        for template in locked_templates.values()
                        if template.billing_cycle
                        == FeeTemplate.BillingCycle.ONE_TIME
                    ]
                    billed_one_time_template_ids = set()
                    if one_time_template_ids:
                        billed_one_time_template_ids = set(
                            InvoiceItem.objects.filter(
                                tenant=tenant,
                                fee_template_id__in=one_time_template_ids,
                                invoice__student_id=student_id,
                                invoice__status__in=[
                                    "PENDING", "PARTIAL", "PAID", "OVERDUE",
                                ],
                            ).values_list("fee_template_id", flat=True)
                        )
                    eligible_fees = []
                    for sf in locked_fees:
                        template = locked_templates.get(sf.fee_template_id)
                        if (
                            sf.student_id != student_id
                            or not sf.is_active
                            or template is None
                            or not template.is_active
                        ):
                            continue
                        invalid_months = [
                            value
                            for value in (sf.billing_start_month, sf.billing_end_month)
                            if value and not _BILLING_MONTH_PATTERN.fullmatch(value)
                        ]
                        if invalid_months:
                            result["errors"].append(
                                f"{student_name}: {template.name} "
                                f"(유효하지 않은 청구월: {', '.join(invalid_months)})"
                            )
                            continue
                        if sf.billing_start_month and billing_period < sf.billing_start_month:
                            continue
                        if sf.billing_end_month and billing_period > sf.billing_end_month:
                            continue
                        if (
                            template.billing_cycle
                            == FeeTemplate.BillingCycle.ONE_TIME
                            and template.id in billed_one_time_template_ids
                        ):
                            result["errors"].append(
                                f"{student_name}: {template.name} (1회성, 이미 청구됨)"
                            )
                            continue
                        base_amount = (
                            sf.adjusted_amount
                            if sf.adjusted_amount is not None
                            else template.amount
                        )
                        effective_amount = max(0, base_amount - sf.discount_amount)
                        eligible_fees.append((template, effective_amount))

                    if not eligible_fees:
                        result["skipped"] += 1
                        break

                    total = sum(amount for _template, amount in eligible_fees)

                    if total == 0:
                        result["skipped"] += 1
                        break

                    inv_number = _next_invoice_number(tenant, billing_year, billing_month)
                    invoice = StudentInvoice.objects.create(
                        tenant=tenant,
                        student_id=student_id,
                        invoice_number=inv_number,
                        billing_year=billing_year,
                        billing_month=billing_month,
                        total_amount=total,
                        due_date=due_date,
                        status="OVERDUE" if due_date < timezone.localdate() else "PENDING",
                        created_by=created_by,
                    )

                    items = []
                    for template, amount in eligible_fees:
                        items.append(InvoiceItem(
                            tenant=tenant,
                            invoice=invoice,
                            fee_template=template,
                            description=template.name,
                            issued_fee_type=template.fee_type,
                            amount=amount,
                        ))
                    InvoiceItem.objects.bulk_create(items)

                    result["created"] += 1
                    break

            except IntegrityError as e:
                already_created = (
                    StudentInvoice.objects
                    .filter(
                        tenant=tenant,
                        student_id=student_id,
                        billing_year=billing_year,
                        billing_month=billing_month,
                    )
                    .exclude(status="CANCELLED")
                    .exists()
                )
                if already_created:
                    result["skipped"] += 1
                    break
                if attempt == 0:
                    logger.warning("Invoice number race for student %s, retrying: %s", student_name, e)
                    continue
                logger.exception("Invoice generation IntegrityError after retry for %s: %s", student_name, e)
                result["errors"].append(f"{student_name}: invoice 번호 충돌(재시도 실패)")
            except Exception as e:
                logger.exception("Invoice generation failed for student %s: %s", student_name, e)
                result["errors"].append(f"{student_name}: {str(e)}")
                break

    return result


# ========================================================
# 수납 기록
# ========================================================

PAYMENT_DEDUP_WINDOW_SECONDS = 60  # 동일 파라미터 중복 납부 방지 윈도우


class InvoiceBalanceChanged(ValueError):
    """The payment form was opened before another payment changed the balance."""


@transaction.atomic
def record_payment(
    tenant,
    invoice_id: int,
    amount: int,
    payment_method: str,
    paid_at=None,
    recorded_by=None,
    receipt_note: str = "",
    memo: str = "",
    idempotency_key: str = "",
    expected_paid_amount: int | None = None,
) -> FeePayment:
    """
    청구서에 대한 납부를 기록한다.

    1. select_for_update로 invoice 잠금
    2. 멱등성 검사 (idempotency_key 또는 시간 윈도우 기반)
    3. amount <= outstanding 검증
    4. FeePayment 생성
    5. invoice.paid_amount 재계산
    6. 완납 시 status=PAID
    7. messaging trigger 호출

    idempotency_key: 클라이언트가 제공하는 중복 요청 방지 키.
        동일 키로 이미 성공한 납부가 있으면 기존 납부를 반환한다.
        키가 없어도 동일 invoice+금액+수단의 짧은 시간 내 중복을 방지한다.
    """
    if type(amount) is not int or amount <= 0:
        raise ValueError("납부 금액은 0보다 큰 정수여야 합니다.")
    if not isinstance(idempotency_key, str) or len(idempotency_key) > 100:
        raise ValueError("idempotency_key는 100자 이하 문자열이어야 합니다.")
    if expected_paid_amount is not None and (type(expected_paid_amount) is not int or expected_paid_amount < 0):
        raise ValueError("기존 수납 금액은 0 이상의 정수여야 합니다.")

    invoice = (
        StudentInvoice.objects
        .select_for_update(of=("self",))
        .get(id=invoice_id, tenant=tenant, student__tenant=tenant)
    )

    if invoice.status == "CANCELLED":
        raise ValueError("취소된 청구서에는 수납을 기록할 수 없습니다.")

    # --- 멱등성 검사: idempotency_key 기반 (있으면 시간 윈도우 검사 skip) ---
    if idempotency_key:
        existing = FeePayment.objects.filter(
            tenant=tenant,
            invoice=invoice,
            idempotency_key=idempotency_key,
        ).first()
        if existing:
            if existing.student_id != invoice.student_id:
                raise ValueError("수납 기록의 학생 정보를 확인해 주세요.")
            if existing.status != "SUCCESS":
                raise ValueError(
                    "해당 idempotency_key는 이미 사용되어 취소/환불된 수납입니다. "
                    "새 수납에는 새로운 키를 사용하세요."
                )
            if existing.amount != amount or existing.payment_method != payment_method:
                raise ValueError(
                    "동일한 idempotency_key의 기존 수납과 요청 정보가 일치하지 않습니다."
                )
            logger.info(
                "Duplicate payment blocked: tenant=%s invoice=%s existing_payment=%s",
                tenant.id,
                invoice.id,
                existing.id,
            )
            return existing
        now = timezone.now()
    else:
        # --- 멱등성 검사: 시간 윈도우 기반 (더블클릭/재전송 방지) ---
        # idempotency_key 미제공 시에만 적용 — 의도적 분할 납부는 key를 반드시 보내야 함.
        now = timezone.now()
        dedup_cutoff = now - timedelta(seconds=PAYMENT_DEDUP_WINDOW_SECONDS)
        recent_duplicate = FeePayment.objects.filter(
            tenant=tenant,
            invoice=invoice,
            amount=amount,
            payment_method=payment_method,
            status="SUCCESS",
            created_at__gte=dedup_cutoff,
        ).exists()
        if recent_duplicate:
            raise ValueError(
                f"동일한 납부({amount:,}원, {payment_method})가 "
                f"{PAYMENT_DEDUP_WINDOW_SECONDS}초 이내에 이미 기록되었습니다. "
                f"중복 납부면 잠시 후 다시 시도하거나, 의도적 분할 납부는 idempotency_key를 지정하세요."
            )

    # Replays above return the original result even though that successful
    # payment changed the balance. New attempts must use the locked row.
    if expected_paid_amount is not None and invoice.paid_amount != expected_paid_amount:
        raise InvoiceBalanceChanged("수납 내역이 변경되었습니다. 최신 납부 금액을 확인한 뒤 다시 기록해 주세요.")

    outstanding = invoice.outstanding_amount
    if amount > outstanding:
        raise ValueError(
            f"납부 금액({amount:,}원)이 미납 잔액({outstanding:,}원)을 초과합니다."
        )

    if paid_at is None:
        paid_at = now

    payment = FeePayment.objects.create(
        tenant=tenant,
        invoice=invoice,
        student=invoice.student,
        amount=amount,
        payment_method=payment_method,
        status="SUCCESS",
        paid_at=paid_at,
        recorded_by=recorded_by,
        receipt_note=receipt_note,
        memo=memo,
        idempotency_key=idempotency_key,
    )

    _recalculate_invoice(invoice)

    # 완납 시 메시징 트리거
    if invoice.status == "PAID" and jsw_enabled(tenant):
        # Payment and its outbox commit together. An idempotent replay returned above.
        from apps.support.fees.service_dependencies import persist_payment_receipt

        persist_payment_receipt(payment)
    elif invoice.status == "PAID":
        transaction.on_commit(lambda: _send_payment_complete_notification(
            tenant,
            invoice.student,
            billing_year=invoice.billing_year,
            billing_month=invoice.billing_month,
            amount=amount,
            invoice_id=invoice.id,
            payment_id=payment.id,
        ))

    return payment


# ========================================================
# 수납 취소
# ========================================================

@transaction.atomic
def cancel_payment(tenant, payment_id: int) -> FeePayment:
    """
    수납 기록을 취소한다.
    invoice.paid_amount 재계산.
    """
    payment_ref = (
        FeePayment.objects
        .only("invoice_id")
        .get(id=payment_id, tenant=tenant)
    )
    invoice = (
        StudentInvoice.objects
        .select_for_update(of=("self",))
        .get(id=payment_ref.invoice_id, tenant=tenant, student__tenant=tenant)
    )
    payment = (
        FeePayment.objects
        .select_for_update()
        .select_related("invoice")
        .get(id=payment_id, tenant=tenant, invoice=invoice, student_id=invoice.student_id)
    )

    if payment.status != "SUCCESS":
        raise ValueError("이미 취소/환불된 수납 기록입니다.")

    payment.status = "CANCELLED"
    payment.save(update_fields=["status", "updated_at"])
    _recalculate_invoice(invoice)

    return payment


# ========================================================
# 청구서 취소
# ========================================================

@transaction.atomic
def cancel_invoice(tenant, invoice_id: int) -> StudentInvoice:
    """청구서를 취소한다. 성공한 수납이 있으면 취소 불가."""
    invoice = (
        StudentInvoice.objects
        .select_for_update(of=("self",))
        .get(id=invoice_id, tenant=tenant, student__tenant=tenant)
    )

    has_active_payments = invoice.payments.filter(status="SUCCESS").exists()
    if has_active_payments:
        raise ValueError("수납 기록이 있는 청구서는 취소할 수 없습니다. 수납을 먼저 취소하세요.")

    invoice.status = "CANCELLED"
    invoice.save(update_fields=["status", "updated_at"])
    return invoice


# ========================================================
# 연체 처리
# ========================================================

def mark_overdue_invoices(tenant=None):
    """
    납부기한 경과한 미납/부분납 청구서를 연체로 변경.
    tenant=None이면 전체 테넌트 대상 (스케줄 태스크용).
    """
    qs = StudentInvoice.objects.filter(
        status__in=["PENDING", "PARTIAL"],
        due_date__lt=timezone.localdate(),
    )
    if tenant:
        qs = qs.filter(tenant=tenant)

    updated = qs.update(status="OVERDUE")
    logger.info("Marked %d invoices as overdue", updated)
    return updated


# ========================================================
# 수강 등록 시 자동 비용 할당
# ========================================================

def auto_assign_fees_on_enrollment(tenant, student, lecture, enrollment):
    """
    강의에 연결된 활성 FeeTemplate이 있으면 StudentFee를 자동 생성.
    이전 수강 종료로 비활성화된 동일 비목이 있으면 새 enrollment에 다시 연결한다.
    """
    if enrollment.student_id != student.id:
        raise ValueError("수강 등록의 학생이 일치하지 않습니다.")
    return auto_assign_fees_on_roster(tenant=tenant, lecture=lecture, enrollments=[enrollment])


@transaction.atomic
def auto_assign_fees_on_roster(*, tenant, lecture, enrollments):
    """Share the lecture's active templates across one locked roster operation."""
    enrollments = list(enrollments)
    if not enrollments:
        return 0
    if lecture.tenant_id != tenant.id or any(
        row.tenant_id != tenant.id or row.lecture_id != lecture.id for row in enrollments
    ):
        raise ValueError("수강 등록의 학원 또는 강의가 일치하지 않습니다.")
    lock_student_fee_assignment_scopes(
        tenant=tenant,
        student_ids=[row.student_id for row in enrollments],
    )
    templates = list(FeeTemplate.objects.filter(
        tenant=tenant, lecture=lecture, is_active=True, auto_assign=True,
    ).order_by("id"))
    created_count = 0
    for enrollment in enrollments:
        for tmpl in templates:
            student_fee, created = StudentFee.objects.get_or_create(
                tenant=tenant,
                student_id=enrollment.student_id,
                fee_template=tmpl,
                defaults={
                    "enrollment": enrollment,
                    "is_active": True,
                },
            )
            if created:
                created_count += 1
                continue
            update_fields = []
            if student_fee.enrollment_id != enrollment.id:
                student_fee.enrollment = enrollment
                update_fields.append("enrollment")
            if not student_fee.is_active:
                student_fee.is_active = True
                update_fields.append("is_active")
                # 재활성화할 때만 종료월을 열고, 활성 비용의 수동 기한은 보존한다.
                if student_fee.billing_end_month:
                    student_fee.billing_end_month = ""
                    update_fields.append("billing_end_month")
            if update_fields:
                student_fee.save(update_fields=[*update_fields, "updated_at"])
                created_count += 1

    return created_count


def deactivate_fees_for_enrollment(enrollment) -> int:
    """수강 종료/삭제 시 해당 수강 등록에서 자동 생성된 수강료를 비활성화한다."""
    billing_period = timezone.localdate().strftime("%Y-%m")
    return (
        StudentFee.objects
        .filter(
            tenant=enrollment.tenant,
            enrollment=enrollment,
            fee_template__lecture_id=enrollment.lecture_id,
            fee_template__auto_assign=True,
            is_active=True,
        )
        .update(
            is_active=False,
            billing_end_month=billing_period,
            updated_at=timezone.now(),
        )
    )


# ========================================================
# 대시보드 통계
# ========================================================

def get_dashboard_stats(tenant, year: int, month: int) -> dict:
    """이번 달 수납 현황 요약."""
    invoices = StudentInvoice.objects.filter(
        tenant=tenant,
        student__tenant=tenant,
        billing_year=year,
        billing_month=month,
    ).exclude(status="CANCELLED")

    agg = invoices.aggregate(
        total_billed=Sum("total_amount"),
        total_paid=Sum("paid_amount"),
        overdue_count=Count("id", filter=Q(status="OVERDUE")),
        pending_count=Count("id", filter=Q(status__in=["PENDING", "PARTIAL"])),
        paid_count=Count("id", filter=Q(status="PAID")),
        invoice_count=Count("id"),
    )

    total_billed = agg["total_billed"] or 0
    total_paid = agg["total_paid"] or 0

    # 비목 유형별 통계
    fee_type_stats = list(
        classified_items(tenant)
        .filter(invoice__in=invoices)
        .values("fee_type")
        .annotate(total=Sum("amount"))
        .order_by("-total", "fee_type")
    )

    return {
        "billing_year": year,
        "billing_month": month,
        "total_billed": total_billed,
        "total_paid": total_paid,
        "total_outstanding": total_billed - total_paid,
        "overdue_count": agg["overdue_count"],
        "pending_count": agg["pending_count"],
        "paid_count": agg["paid_count"],
        "invoice_count": agg["invoice_count"],
        "by_fee_type": fee_type_stats,
    }


# ========================================================
# Internal helpers
# ========================================================

def _recalculate_invoice(invoice: StudentInvoice):
    """
    FeePayment 합계로 paid_amount 재계산 + 상태 업데이트.
    호출 전에 invoice가 select_for_update 된 상태여야 한다.
    """
    paid_sum = (
        invoice.payments
        .filter(status="SUCCESS", tenant_id=invoice.tenant_id, student_id=invoice.student_id)
        .aggregate(total=Sum("amount"))["total"]
    ) or 0

    invoice.paid_amount = paid_sum

    if paid_sum >= invoice.total_amount:
        invoice.status = "PAID"
        if not invoice.paid_at:
            invoice.paid_at = timezone.now()
    elif invoice.due_date < timezone.localdate():
        invoice.status = "OVERDUE"
        invoice.paid_at = None
    elif paid_sum > 0:
        invoice.status = "PARTIAL"
        invoice.paid_at = None
    else:
        invoice.status = "PENDING"
        invoice.paid_at = None

    fields = ["paid_amount", "status", "paid_at", "updated_at"]
    if invoice.reminder_history:
        # Equal database timestamps must not revive a notice after payment reversal.
        invoice.reminder_history[-1]["closed"] = True
        fields.append("reminder_history")
    invoice.save(update_fields=fields)


def _send_payment_complete_notification(
    tenant,
    student,
    *,
    billing_year: int,
    billing_month: int,
    amount: int,
    invoice_id: int,
    payment_id: int,
):
    """수납 완료 알림 발송 (messaging 연동)."""
    try:
        from apps.support.fees.service_dependencies import send_event_notification

        send_event_notification(
            tenant=tenant,
            trigger="payment_complete",
            student=student,
            send_to=default_recipient(tenant),
            context={
                "강의명": "-",
                "차시명": "-",
                "납부금액": f"{amount:,}원",
                "청구월": f"{billing_year}년 {billing_month}월",
                "_domain_object_id": f"payment:{invoice_id}:{payment_id}",
            },
        )
    except Exception:
        logger.exception("Payment complete notification failed for student %s", student.id)
