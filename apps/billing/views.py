"""
Billing API Views.

두 가지 영역:
1. 플랫폼 관리자 API (Tenant 1 owner) — 크로스 테넌트 조회/관리
2. 원장 API (각 테넌트 owner) — 자기 테넌트 결제 관리
"""

import json
import logging
import re

from django.db.models import Q
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from drf_spectacular.utils import extend_schema
from rest_framework import generics, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.api.common.query_params import parse_query_bool
from apps.billing.models import (
    BankTransferNotice,
    BillingKey,
    BillingProfile,
    BusinessProfile,
    Invoice,
    PaymentTransaction,
    TaxInvoiceIssue,
)
from apps.billing.serializers import (
    BankTransferNoticeSerializer,
    BankTransferNoticeSubmitSerializer,
    BankTransferRejectSerializer,
    BillingKeySerializer,
    BillingProfileSerializer,
    BusinessProfileSerializer,
    ExtendSubscriptionSerializer,
    InvoiceDetailSerializer,
    InvoiceListSerializer,
    PaymentNoticeSerializer,
    TaxInvoiceMarkIssuedSerializer,
    TenantSubscriptionSummarySerializer,
)
from apps.billing.services import (
    bank_transfer_service,
    billing_key_service,
    enrollment,
    dashboard,
    popbill_receipts,
    invoice_service,
    subscription_service,
    webhook_service,
)
from apps.core.models.program import Program
from apps.core.permissions import (
    IsSuperuserOnly,
    IsPlatformAdmin,
    TenantResolvedAndOwner,
    TenantResolvedAndStaff,
)
from apps.core.services.ops_audit import record_audit

logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════
# 1. 플랫폼 관리자 API (Superuser / Tenant 1 owner)
# ══════════════════════════════════════════════

class AdminPaymentNoticeListView(generics.ListAPIView):
    permission_classes = [IsAuthenticated, IsSuperuserOnly, IsPlatformAdmin]
    serializer_class = PaymentNoticeSerializer

    def get_queryset(self):
        return dashboard.payment_notices(Invoice.objects.all())


class TenantPaymentNoticeListView(generics.ListAPIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]
    serializer_class = PaymentNoticeSerializer

    def get_queryset(self):
        return dashboard.payment_notices(Invoice.objects.filter(tenant=self.request.tenant))


class AdminTenantSubscriptionListView(APIView):
    """
    GET /api/v1/billing/admin/tenants/
    전체 테넌트 구독 현황 조회 (플랫폼 관리자 전용).
    """
    permission_classes = [IsAuthenticated, IsSuperuserOnly]

    def get(self, request):
        expiring = request.query_params.get("expiring")
        if expiring is not None and expiring != "7":
            return Response({"detail": "expiring은 7만 지원합니다."}, status=status.HTTP_400_BAD_REQUEST)
        programs = dashboard.expiring_programs() if expiring == "7" else Program.objects.all()
        programs = programs.select_related("tenant").order_by("tenant__code")
        data = []
        for p in programs:
            data.append({
                "program_id": p.id,
                "tenant_id": p.tenant_id,
                "tenant_code": p.tenant.code,
                "tenant_name": p.tenant.name or "",
                "plan": p.billing_plan,
                "plan_display": p.billing_plan_display,
                "monthly_price": p.billing_monthly_price,
                "monthly_supply_amount": p.billing_monthly_price,
                "monthly_tax_amount": p.monthly_tax_amount,
                "monthly_total_amount": p.monthly_total_amount,
                "monthly_price_includes_tax": False,
                "vat_rate_percent": p.monthly_vat_rate_percent,
                "billing_price_policy": p.billing_price_policy,
                "is_contract_price": p.is_contract_price,
                "has_lifetime_price_guarantee": p.has_lifetime_price_guarantee,
                "price_guarantee_code": p.price_guarantee_code,
                "price_guarantee_label": p.price_guarantee_label,
                "billing_price_integrity": p.billing_price_integrity,
                "is_billing_price_ready": p.is_billing_price_ready,
                "subscription_status": p.subscription_status,
                "subscription_status_display": p.get_subscription_status_display(),
                "subscription_expires_at": p.subscription_expires_at,
                "service_access_expires_at": p.service_access_expires_at,
                "grace_period_days": p.grace_period_days,
                "grace_expires_at": p.grace_expires_at,
                "days_remaining": p.days_remaining,
                "billing_mode": p.billing_mode,
                "cancel_at_period_end": p.cancel_at_period_end,
                "next_billing_at": p.next_billing_at,
                "is_subscription_active": p.is_subscription_active,
            })
        serializer = TenantSubscriptionSummarySerializer(data, many=True)
        return Response(serializer.data)


class AdminExtendSubscriptionView(APIView):
    """
    POST /api/v1/billing/admin/tenants/{program_id}/extend/
    수동 구독 기간 연장 (플랫폼 관리자 전용).
    """
    permission_classes = [IsAuthenticated, IsSuperuserOnly]

    def post(self, request, program_id):
        serializer = ExtendSubscriptionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        days = serializer.validated_data["days"]
        try:
            program = subscription_service.extend(program_id, days)
        except Program.DoesNotExist:
            return Response({"detail": "Program not found"}, status=status.HTTP_404_NOT_FOUND)

        record_audit(
            request,
            action="billing.extend",
            target_tenant=program.tenant,
            summary=f"Extended {program.tenant.code} +{days}d -> {program.subscription_expires_at}",
            payload={"days": days, "expires_at": str(program.subscription_expires_at)},
        )
        return Response({
            "tenant_code": program.tenant.code,
            "subscription_status": program.subscription_status,
            "subscription_expires_at": str(program.subscription_expires_at),
            "days_remaining": program.days_remaining,
        })


class AdminInvoiceListView(generics.ListAPIView):
    """
    GET /api/v1/billing/admin/invoices/
    전체 인보이스 목록 (플랫폼 관리자 전용).
    """
    permission_classes = [IsAuthenticated, IsSuperuserOnly]
    serializer_class = InvoiceListSerializer

    def get_queryset(self):
        status_filter = self.request.query_params.get("status", "").upper()
        if status_filter == "ATTENTION":
            qs = dashboard.invoices_needing_attention()
        else:
            qs = Invoice.objects.all()
            if status_filter:
                qs = qs.filter(status=status_filter)
        tenant_code = self.request.query_params.get("tenant")
        if tenant_code:
            qs = qs.filter(tenant__code=tenant_code)
        return qs.select_related("tenant", "bank_transfer_notice").order_by("-created_at", "-id")


class AdminInvoiceDetailView(generics.RetrieveAPIView):
    """
    GET /api/v1/billing/admin/invoices/{pk}/
    인보이스 상세 (플랫폼 관리자 전용).
    """
    permission_classes = [IsAuthenticated, IsSuperuserOnly]
    serializer_class = InvoiceDetailSerializer
    queryset = Invoice.objects.select_related("tenant")


class AdminMarkInvoicePaidView(APIView):
    """
    POST /api/v1/billing/admin/invoices/{pk}/mark-paid/
    수동 입금 확인 (플랫폼 관리자 전용).
    """
    permission_classes = [IsAuthenticated, IsSuperuserOnly]

    def post(self, request, pk):
        try:
            inv = Invoice.objects.get(pk=pk)
        except Invoice.DoesNotExist:
            return Response({"detail": "Invoice not found"}, status=status.HTTP_404_NOT_FOUND)

        if inv.status == "PAID":
            return Response(
                {"detail": f"이미 결제 완료 (paid_at: {inv.paid_at})"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if inv.status not in ("PENDING", "OVERDUE", "FAILED"):
            return Response(
                {"detail": f"입금 확인 불가 상태: {inv.status}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if BankTransferNotice.objects.filter(invoice=inv).exists():
            return Response(
                {
                    "detail": (
                        "입금 신고가 연결된 청구서는 입금 신고 탭에서 "
                        "확인해 주세요."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )

        try:
            inv = invoice_service.confirm_manual_payment(inv.pk)
        except invoice_service.InvoiceTransitionError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        record_audit(
            request,
            action="billing.invoice_paid",
            target_tenant=getattr(inv, "tenant", None),
            summary=f"Invoice marked PAID: {inv.invoice_number} ({inv.total_amount}원)",
            payload={"invoice_id": inv.pk, "amount": inv.total_amount},
        )
        return Response(InvoiceDetailSerializer(inv).data)


class AdminBankTransferNoticeListView(generics.ListAPIView):
    """GET /api/v1/billing/admin/bank-transfer/notices/"""

    permission_classes = [IsAuthenticated, IsPlatformAdmin]
    serializer_class = BankTransferNoticeSerializer

    def get_queryset(self):
        qs = BankTransferNotice.objects.select_related(
            "invoice",
            "invoice__tenant",
            "invoice__tax_invoice_issue__popbill",
            "reviewed_by",
        ).order_by("-submitted_at", "-id")
        if parse_query_bool(
            self.request.query_params,
            "actionable",
            default=False,
        ):
            qs = qs.filter(
                Q(status="SUBMITTED")
                | Q(invoice__tax_invoice_issue__status="READY")
                | Q(invoice__tax_invoice_issue__popbill__next_attempt_at__isnull=False)
            )
        status_filter = self.request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter.upper())
        tax_status = self.request.query_params.get("tax_invoice_status")
        if tax_status:
            qs = qs.filter(invoice__tax_invoice_issue__status=tax_status.upper())
        return qs


class AdminBankTransferNoticeConfirmView(APIView):
    """POST /api/v1/billing/admin/bank-transfer/notices/{pk}/confirm/"""

    permission_classes = [IsAuthenticated, IsPlatformAdmin]

    @extend_schema(request=None, responses=BankTransferNoticeSerializer)
    def post(self, request, pk):
        try:
            notice = bank_transfer_service.confirm_notice(
                pk,
                reviewer=request.user,
            )
        except BankTransferNotice.DoesNotExist:
            return Response(
                {"detail": "입금 신고를 찾을 수 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except (
            bank_transfer_service.BankTransferConflict,
            invoice_service.InvoiceTransitionError,
        ) as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        record_audit(
            request,
            action="billing.bank_transfer_confirmed",
            target_tenant=notice.invoice.tenant,
            summary=(
                f"Bank transfer confirmed: "
                f"{notice.invoice.invoice_number} ({notice.amount}원)"
            ),
            payload={
                "notice_id": notice.pk,
                "invoice_id": notice.invoice_id,
                "amount": notice.amount,
                "tax_invoice_requested": notice.tax_invoice_requested,
            },
        )
        notice = (
            BankTransferNotice.objects.select_related(
                "invoice",
                "invoice__tenant",
                "invoice__tax_invoice_issue__popbill",
                "reviewed_by",
            )
            .get(pk=pk)
        )
        return Response(BankTransferNoticeSerializer(notice).data)


class AdminBankTransferNoticeRejectView(APIView):
    """POST /api/v1/billing/admin/bank-transfer/notices/{pk}/reject/"""

    permission_classes = [IsAuthenticated, IsPlatformAdmin]

    def post(self, request, pk):
        serializer = BankTransferRejectSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            notice = bank_transfer_service.reject_notice(
                pk,
                reviewer=request.user,
                reason=serializer.validated_data["reason"],
            )
        except BankTransferNotice.DoesNotExist:
            return Response(
                {"detail": "입금 신고를 찾을 수 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except bank_transfer_service.BankTransferConflict as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        record_audit(
            request,
            action="billing.bank_transfer_rejected",
            target_tenant=notice.invoice.tenant,
            summary=f"Bank transfer rejected: {notice.invoice.invoice_number}",
            payload={
                "notice_id": notice.pk,
                "invoice_id": notice.invoice_id,
                "reason": serializer.validated_data["reason"],
            },
        )
        notice = (
            BankTransferNotice.objects.select_related(
                "invoice",
                "invoice__tenant",
                "invoice__tax_invoice_issue__popbill",
                "reviewed_by",
            )
            .get(pk=pk)
        )
        return Response(BankTransferNoticeSerializer(notice).data)


class AdminTaxInvoiceMarkIssuedView(APIView):
    """POST /api/v1/billing/admin/tax-invoices/{pk}/mark-issued/"""

    permission_classes = [IsAuthenticated, IsPlatformAdmin]

    def post(self, request, pk):
        serializer = TaxInvoiceMarkIssuedSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            issue = bank_transfer_service.mark_tax_invoice_issued(
                pk,
                issue_number=serializer.validated_data["issue_number"],
                issued_at=serializer.validated_data.get("issued_at"),
            )
        except TaxInvoiceIssue.DoesNotExist:
            return Response(
                {"detail": "세금계산서 발행 건을 찾을 수 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except bank_transfer_service.BankTransferConflict as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        record_audit(
            request,
            action="billing.tax_invoice_issued",
            target_tenant=issue.tenant,
            summary=f"Tax invoice issued: {issue.invoice.invoice_number}",
            payload={
                "tax_invoice_issue_id": issue.pk,
                "invoice_id": issue.invoice_id,
                "issue_number": issue.issue_number,
            },
        )
        notice = (
            BankTransferNotice.objects.select_related(
                "invoice",
                "invoice__tenant",
                "invoice__tax_invoice_issue__popbill",
                "reviewed_by",
            )
            .filter(invoice_id=issue.invoice_id)
            .first()
        )
        if notice:
            return Response(BankTransferNoticeSerializer(notice).data)
        return Response(
            {
                "id": issue.pk,
                "invoice_id": issue.invoice_id,
                "status": issue.status,
                "issue_number": issue.issue_number,
                "issued_at": issue.issued_at,
            }
        )


class AdminDashboardView(APIView):
    """
    GET /api/v1/billing/admin/dashboard/
    결제 대시보드 요약 (플랫폼 관리자 전용).
    """
    permission_classes = [IsAuthenticated, IsSuperuserOnly]

    def get(self, request):
        from datetime import timedelta
        from django.conf import settings
        from django.db.models import Count
        from django.utils import timezone

        today = timezone.localdate()
        exempt = settings.BILLING_EXEMPT_TENANT_IDS
        programs = Program.objects.exclude(tenant_id__in=exempt).filter(
            tenant__is_active=True,
            is_active=True,
        )

        # MRR (active 테넌트 기준)
        active_programs = [
            program
            for program in programs.filter(
                subscription_status="active",
                plan=Program.Plan.ALL,
            ).only("plan", "monthly_price", "created_at", "uses_legacy_contract_price")
            if program.is_billing_price_ready
        ]
        mrr_amounts = Program.aggregate_monthly_amounts(active_programs)

        # 상태별 테넌트 수
        status_counts = dict(
            programs.values_list("subscription_status").annotate(c=Count("id")).values_list("subscription_status", "c")
        )

        # 만료 임박 (7일 이내)
        expiring_soon = programs.filter(
            subscription_status="active",
            subscription_expires_at__lte=today + timedelta(days=7),
            subscription_expires_at__gte=today,
        ).count()

        # 연체/실패 인보이스
        overdue_invoices = Invoice.objects.filter(
            status__in=["OVERDUE", "FAILED"],
        ).exclude(tenant_id__in=exempt).count()

        # 플랜별 분포
        plan_dist = dict(
            programs.values_list("plan").annotate(c=Count("id")).values_list("plan", "c")
        )

        return Response({
            "mrr": mrr_amounts["supply_amount"],
            "mrr_supply_amount": mrr_amounts["supply_amount"],
            "mrr_tax_amount": mrr_amounts["tax_amount"],
            "mrr_total_amount": mrr_amounts["total_amount"],
            "mrr_includes_tax": False,
            # The aggregate can mix fixed-tax legacy/August contracts with
            # 10% VAT standard contracts, so only explicit totals are canonical.
            "vat_rate_percent": None,
            "status_counts": status_counts,
            "expiring_soon": expiring_soon,
            "overdue_invoices": overdue_invoices,
            "plan_distribution": plan_dist,
            "total_tenants": programs.count(),
        })


# ══════════════════════════════════════════════
# 2. 원장 API (각 테넌트)
# ══════════════════════════════════════════════

class MyInvoiceListView(generics.ListAPIView):
    """
    GET /api/v1/billing/invoices/
    내 테넌트 인보이스 목록.
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]
    serializer_class = InvoiceListSerializer

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        return Invoice.objects.filter(tenant=tenant).order_by("-created_at", "-id")


class MyInvoiceDetailView(generics.RetrieveAPIView):
    """
    GET /api/v1/billing/invoices/{pk}/
    내 테넌트 인보이스 상세.
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]
    serializer_class = InvoiceDetailSerializer

    def get_queryset(self):
        tenant = getattr(self.request, "tenant", None)
        return Invoice.objects.filter(tenant=tenant)


class MyBillingKeyListView(APIView):
    """
    GET /api/v1/billing/cards/
    등록된 카드 목록.
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndOwner]

    def get(self, request):
        tenant = request.tenant
        keys = BillingKey.objects.filter(tenant=tenant, is_active=True)
        serializer = BillingKeySerializer(keys, many=True)
        return Response(serializer.data)


class MyBillingProfileView(APIView):
    """
    GET/PATCH /api/v1/billing/profile/
    결제자 정보 조회/수정.
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndOwner]

    def get(self, request):
        tenant = request.tenant
        try:
            profile = BillingProfile.objects.get(tenant=tenant)
        except BillingProfile.DoesNotExist:
            return Response({
                "id": None,
                "provider": "tosspayments",
                "payer_name": "",
                "payer_email": "",
                "payer_phone": "",
            })
        return Response(BillingProfileSerializer(profile).data)

    def patch(self, request):
        tenant = request.tenant
        profile, _ = BillingProfile.objects.get_or_create(tenant=tenant)
        serializer = BillingProfileSerializer(profile, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class MyBusinessProfileView(APIView):
    """GET/PATCH /api/v1/billing/business-profile/"""

    permission_classes = [IsAuthenticated, TenantResolvedAndOwner]

    def get(self, request):
        profile = BusinessProfile.objects.filter(tenant=request.tenant).first()
        if profile is None:
            return Response(
                {
                    "id": None,
                    "business_name": "",
                    "representative_name": "",
                    "business_registration_number": "",
                    "address": "",
                    "business_type": "",
                    "business_item": "",
                    "tax_invoice_email": "",
                    "manager_name": "",
                    "manager_phone": "",
                    "manager_email": "",
                }
            )
        return Response(BusinessProfileSerializer(profile).data)

    def patch(self, request):
        profile = BusinessProfile.objects.filter(tenant=request.tenant).first()
        serializer = BusinessProfileSerializer(
            profile,
            data=request.data,
            partial=profile is not None,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(tenant=request.tenant)
        return Response(serializer.data)


def _bank_transfer_summary(tenant) -> dict:
    tenant_invoices = Invoice.objects.filter(
        tenant=tenant,
        billing_mode="INVOICE_REQUEST",
    )
    recent_ids = tenant_invoices.order_by("-period_start", "-pk").values("pk")[:12]
    invoices = list(
        tenant_invoices.filter(
            Q(status__in=("PENDING", "OVERDUE")) | Q(pk__in=recent_ids)
        )
        .select_related(
            "bank_transfer_notice",
            "tax_invoice_issue__popbill",
        )
        .order_by("-period_start", "-pk")
    )
    invoices.sort(
        key=lambda invoice: (
            0 if invoice.status in ("PENDING", "OVERDUE") else 1,
            invoice.period_start,
        )
    )
    invoice_rows = []
    for invoice in invoices:
        row = dict(InvoiceListSerializer(invoice).data)
        try:
            notice = invoice.bank_transfer_notice
        except BankTransferNotice.DoesNotExist:
            notice = None
        row["bank_transfer_notice"] = (
            BankTransferNoticeSerializer(notice).data if notice else None
        )
        invoice_rows.append(row)

    profile = BusinessProfile.objects.filter(tenant=tenant).first()
    return {
        "bank_account": bank_transfer_service.get_bank_account(),
        "popbill_enabled": popbill_receipts.enabled(),
        "billing_mode": tenant.program.billing_mode,
        "business_profile": (
            BusinessProfileSerializer(profile).data if profile else None
        ),
        "invoices": invoice_rows,
    }


class MyBankTransferSummaryView(APIView):
    """GET /api/v1/billing/bank-transfer/"""

    permission_classes = [IsAuthenticated, TenantResolvedAndOwner]

    def get(self, request):
        return Response(_bank_transfer_summary(request.tenant))


class MyBankTransferActivateView(APIView):
    """POST /api/v1/billing/bank-transfer/activate/"""

    permission_classes = [IsAuthenticated, TenantResolvedAndOwner]

    def post(self, request):
        try:
            invoice = bank_transfer_service.activate_for_tenant(
                request.tenant.id
            )
        except bank_transfer_service.BankTransferUnavailable as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except bank_transfer_service.BankTransferConflict as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        record_audit(
            request,
            action="billing.bank_transfer_activated",
            target_tenant=request.tenant,
            summary=f"Bank transfer billing activated: {invoice.invoice_number}",
            payload={"invoice_id": invoice.pk},
        )
        request.tenant.program.refresh_from_db()
        return Response(_bank_transfer_summary(request.tenant))


class MyBankTransferNoticeSubmitView(APIView):
    """POST /api/v1/billing/bank-transfer/notices/"""

    permission_classes = [IsAuthenticated, TenantResolvedAndOwner]

    @extend_schema(request=BankTransferNoticeSubmitSerializer, responses={201: BankTransferNoticeSerializer})
    def post(self, request):
        serializer = BankTransferNoticeSubmitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            notice = bank_transfer_service.submit_notice(
                tenant_id=request.tenant.id,
                **serializer.validated_data,
            )
        except Invoice.DoesNotExist:
            return Response(
                {"detail": "청구서를 찾을 수 없습니다."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except bank_transfer_service.BankTransferUnavailable as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except bank_transfer_service.BankTransferConflict as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        notice = (
            BankTransferNotice.objects.select_related(
                "invoice",
                "invoice__tenant",
                "invoice__tax_invoice_issue__popbill",
                "reviewed_by",
            )
            .get(pk=notice.pk)
        )
        return Response(
            BankTransferNoticeSerializer(notice).data,
            status=status.HTTP_201_CREATED,
        )


class CardRegisterPrepareView(APIView):
    """
    POST /api/v1/billing/card/register/prepare/
    카드 등록 준비 — Toss SDK v2 requestBillingAuth() 호출에 필요한 파라미터 반환.
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndOwner]

    def post(self, request):
        from datetime import date

        from django.conf import settings as django_settings

        if not enrollment.configured():
            return Response({"detail": "현재 계좌이체로 결제할 수 있습니다."}, status=503)
        if not isinstance(request.data, dict):
            return Response({"detail": "등록 요청을 확인해 주세요."}, status=400)
        amount = request.data.get("monthly_total_amount")
        if request.data.get("consent") is not True or type(amount) is not int:
            return Response({"detail": "자동결제 금액과 첫 결제일을 확인하고 동의해 주세요."}, status=400)
        try:
            start = date.fromisoformat(request.data.get("next_period_start", ""))
        except (ValueError, TypeError):
            return Response({"detail": "첫 결제일을 확인해 주세요."}, status=400)
        tenant = request.tenant
        domains = tenant.domains.filter(is_active=True)
        origin = request.headers.get("Origin")
        if origin:
            from urllib.parse import urlsplit

            try:
                host = urlsplit(origin).hostname
            except ValueError:
                host = None
            if not host or origin != f"https://{host}" or not domains.filter(host=host).exists():
                return Response({"detail": "학원 주소를 확인해 주세요."}, status=400)
            base_url = origin
        else:
            primary = domains.filter(is_primary=True).first()
            if not primary:
                return Response({"detail": "학원 주소를 확인해 주세요."}, status=400)
            base_url = f"https://{primary.host}"
        try:
            customer, state = enrollment.prepare(tenant.pk, request.user.pk, amount, start)
        except enrollment.EnrollmentConflict as exc:
            return Response({"detail": str(exc)}, status=409)
        callback = f"{base_url}/workspace/billing/card/callback"
        return Response({
            "clientKey": django_settings.TOSS_PAYMENTS_CLIENT_KEY,
            "customerKey": customer,
            "successUrl": f"{callback}?status=success&state={state}",
            "failUrl": f"{callback}?status=fail&state={state}",
        })


class CardRegisterCallbackView(APIView):
    """
    POST /api/v1/billing/card/register/callback/
    Toss redirect 후 authKey로 빌링키 발급.
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndOwner]

    def post(self, request):
        if not isinstance(request.data, dict):
            return Response({"detail": "등록 요청을 확인해 주세요."}, status=400)
        auth_key = request.data.get("authKey")
        if not isinstance(auth_key, str) or not auth_key.strip() or len(auth_key) > 1024:
            return Response({"detail": "authKey is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            state = enrollment.consume(
                request.tenant.pk, request.user.pk,
                request.data.get("customerKey"), request.data.get("state"),
            )
            bk = billing_key_service.issue_billing_key(
                request.tenant.id, auth_key, enrollment_state=state,
                customer_key=request.data["customerKey"],
            )
        except enrollment.EnrollmentConflict as exc:
            return Response({"detail": str(exc)}, status=409)
        except billing_key_service.BillingCredentialUnavailable as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except billing_key_service.BillingProviderOutcomeUnknown as exc:
            return Response(
                {"detail": str(exc), "reconciliation_required": True},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "id": bk.id,
            "card_company": bk.card_company,
            "card_number_masked": bk.card_number_masked,
            "is_active": bk.is_active,
            "message": "카드가 등록되었습니다.",
        })


class CardDeleteView(APIView):
    """
    DELETE /api/v1/billing/cards/{pk}/
    카드 삭제 (Toss 빌링키 삭제 + 로컬 비활성화).
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndOwner]

    def delete(self, request, pk):
        # 테넌트 격리 확인
        try:
            bk = BillingKey.objects.get(pk=pk, tenant=request.tenant, is_active=True)
        except BillingKey.DoesNotExist:
            return Response({"detail": "Card not found"}, status=status.HTTP_404_NOT_FOUND)

        try:
            success = billing_key_service.delete_billing_key(bk.id)
        except billing_key_service.BillingCredentialUnavailable as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except billing_key_service.BillingProviderOutcomeUnknown as exc:
            return Response(
                {"detail": str(exc), "reconciliation_required": True},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except ValueError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        if not success:
            return Response(
                {"detail": "카드 삭제에 실패했습니다. 잠시 후 다시 시도해 주세요."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response({"message": "카드가 삭제되었습니다."})


class CancelSubscriptionView(APIView):
    """
    POST /api/v1/billing/cancel/
    해지 예약.
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndOwner]

    def post(self, request):
        program = request.tenant.program
        try:
            program = subscription_service.schedule_cancel(program.pk)
        except subscription_service.SubscriptionTransitionError as e:
            return Response({"detail": str(e)}, status=e.status_code)

        return Response({
            "cancel_at_period_end": program.cancel_at_period_end,
            "canceled_at": str(program.canceled_at) if program.canceled_at else None,
            "subscription_expires_at": str(program.subscription_expires_at),
            "message": "해지가 예약되었습니다. 현재 구독 기간이 종료되면 자동으로 해지됩니다.",
        })


class RevokeCancelView(APIView):
    """
    POST /api/v1/billing/cancel/revoke/
    해지 예약 철회.
    """
    permission_classes = [IsAuthenticated, TenantResolvedAndOwner]

    def post(self, request):
        program = request.tenant.program
        try:
            program = subscription_service.revoke_cancel(program.pk)
        except subscription_service.SubscriptionTransitionError as exc:
            return Response({"detail": str(exc)}, status=exc.status_code)
        return Response({
            "cancel_at_period_end": program.cancel_at_period_end,
            "message": "해지 예약이 철회되었습니다.",
        })


# ══════════════════════════════════════════════
# 3. Toss 웹훅 (공개 이벤트 힌트, Toss Payment Query로 검증)
# ══════════════════════════════════════════════

@method_decorator(csrf_exempt, name="dispatch")
class TossWebhookView(APIView):
    """
    POST /api/v1/billing/webhooks/toss/

    Toss 결제 상태 변경 웹훅.
    - 신뢰 경계: payload는 orderId 힌트로만 사용하고 Toss API로 재조회
    - 멱등성: orderId 기준 PaymentTransaction 조회 + 종단 상태 보호
    - 공급사 조회 실패는 503으로 반환해 공식 webhook 재시도를 유도
    """
    permission_classes = [AllowAny]
    authentication_classes: list = []
    from apps.api.common.throttles import TossWebhookThrottle
    throttle_classes = [TossWebhookThrottle]

    def post(self, request):
        raw_body = request.body or b""
        try:
            event = json.loads(raw_body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            logger.warning("Toss webhook body not JSON: %s", e)
            return Response({"detail": "Invalid JSON"}, status=status.HTTP_400_BAD_REQUEST)

        if not isinstance(event, dict):
            return Response({"detail": "Invalid event payload"}, status=status.HTTP_400_BAD_REQUEST)

        event_type = event.get("eventType", event.get("type", ""))
        if not isinstance(event_type, str) or len(event_type) > 128:
            return Response({"detail": "Invalid event type"}, status=status.HTTP_400_BAD_REQUEST)
        data = event.get("data", event)
        if not isinstance(data, dict):
            return Response({"detail": "Invalid payment payload"}, status=status.HTTP_400_BAD_REQUEST)

        normalized_event_type = event_type.upper()
        if normalized_event_type == "BILLING_DELETED":
            provider_billing_key = data.get("billingKey")
            if (
                not isinstance(provider_billing_key, str)
                or not provider_billing_key
                or len(provider_billing_key) > 200
            ):
                return Response(
                    {"detail": "billingKey is required"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            result = billing_key_service.deactivate_billing_key_from_webhook(
                provider_billing_key
            )
            return Response({"ok": True, "result": result})

        if normalized_event_type == "PAYMENT_STATUS_CHANGED":
            order_id = data.get("orderId")
            if not isinstance(order_id, str):
                return Response({"detail": "orderId is required"}, status=status.HTTP_400_BAD_REQUEST)
            order_id = order_id.strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", order_id):
                return Response(
                    {"detail": "Invalid orderId"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # This endpoint is intentionally unauthenticated.  Reject unknown
            # orders before the provider query so random input cannot consume
            # Toss API capacity.  The webhook remains only a hint: known local
            # orders are still verified authoritatively below.
            local_order_exists = (
                PaymentTransaction.objects.filter(
                    provider_order_id=order_id,
                ).exists()
                or Invoice.objects.filter(provider_order_id=order_id).exists()
            )
            if not local_order_exists:
                logger.info("Toss webhook unmatched local order")
                return Response({"ok": True, "result": "unmatched"})
            from apps.billing.adapters.toss_payments import TossPaymentsClient

            verified = TossPaymentsClient().get_payment_by_order_id(order_id)
            if not verified.get("success"):
                logger.error(
                    "Toss webhook query failed: orderId=%s code=%s",
                    order_id,
                    verified.get("error_code", ""),
                )
                return Response(
                    {"detail": "Payment verification unavailable"},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            result = webhook_service.handle_payment_status(verified)
            return Response({"ok": True, **result})

        # 알 수 없는 이벤트: 200 OK (Toss가 재시도하지 않도록) + 로그만
        logger.info("Toss webhook unhandled event")
        return Response({"ok": True, "result": "unhandled_event_type", "event_type": event_type})
