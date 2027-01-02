# PATH: apps/core/views/program.py
import logging
from django.conf import settings

from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.response import Response

from drf_yasg.utils import swagger_auto_schema
from drf_spectacular.utils import extend_schema

from apps.core.permissions import (
    TenantResolved,
    TenantResolvedAndMember,
    TenantResolvedAndStaff,
    is_effective_staff,
)
from apps.core.serializers import (
    ProgramPublicSerializer,
    ProgramUpdateSerializer,
)
from academy.adapters.db.django import repositories_core as core_repo

logger = logging.getLogger(__name__)


# --------------------------------------------------
# Program: /core/program/
# --------------------------------------------------

class ProgramView(APIView):
    """
    ✅ Program SSOT Endpoint (Enterprise)

    GET  /api/v1/core/program/
      - 로그인 전 AllowAny
      - tenant resolve 필수
      - DB write 발생 금지 (read-only 보장)

    PATCH /api/v1/core/program/
      - Staff only
      - tenant resolve 필수
      - 해당 tenant의 Program만 수정 가능 (1:1)
    """

    @extend_schema(responses=ProgramPublicSerializer)
    @swagger_auto_schema(auto_schema=None)
    def get(self, request):
        tenant = getattr(request, "tenant", None)
        if tenant is None:
            return Response({"detail": "tenant must be resolved"}, status=400)

        try:
            program = core_repo.program_get_by_tenant(tenant)
        except Exception as e:
            logger.exception("ProgramView get program_get_by_tenant failed: %s", e)
            payload = {"detail": "서버 오류가 발생했습니다."}
            if getattr(settings, "DEBUG", False):
                payload["error"] = str(e)
            return Response(
                payload,
                status=500,
            )
        if program is None:
            # 운영에서는 Tenant 생성 시 signal으로 Program 생성. 없으면 404 (프론트에서 처리)
            return Response(
                {
                    "detail": "program not initialized for tenant",
                    "code": "program_missing",
                    "tenant": tenant.code,
                },
                status=404,
            )

        try:
            data = ProgramPublicSerializer(program).data
            return Response(data)
        except Exception as e:
            logger.exception("ProgramView get serialize failed: %s", e)
            payload = {"detail": "서버 오류가 발생했습니다."}
            if getattr(settings, "DEBUG", False):
                payload["error"] = str(e)
            return Response(
                payload,
                status=500,
            )

    @extend_schema(request=ProgramUpdateSerializer, responses=ProgramPublicSerializer)
    @swagger_auto_schema(auto_schema=None)
    def patch(self, request):
        tenant = getattr(request, "tenant", None)
        if tenant is None:
            return Response({"detail": "tenant must be resolved"}, status=400)

        program = core_repo.program_get_by_tenant(tenant)
        if program is None:
            return Response(
                {
                    "detail": "program not initialized for tenant",
                    "code": "program_missing",
                    "tenant": tenant.code,
                },
                status=404,
            )

        serializer = ProgramUpdateSerializer(
            program,
            data=request.data,
            partial=True,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(ProgramPublicSerializer(serializer.instance).data)

    def get_permissions(self):
        if self.request.method == "GET":
            return [AllowAny(), TenantResolved()]
        return [IsAuthenticated(), TenantResolvedAndStaff()]


# --------------------------------------------------
# Subscription: /core/subscription/
# --------------------------------------------------

class SubscriptionView(APIView):
    """
    GET /api/v1/core/subscription/
    현재 tenant의 구독 정보 반환.
    인증된 활성 tenant member만 접근 가능하며 가격·청구·일정은 staff에게만 공개한다.
    """

    permission_classes = [IsAuthenticated, TenantResolvedAndMember]

    @swagger_auto_schema(auto_schema=None)
    def get(self, request):
        tenant = getattr(request, "tenant", None)
        if tenant is None:
            return Response({"detail": "tenant must be resolved"}, status=400)

        program = core_repo.program_get_by_tenant(tenant)
        if program is None:
            return Response(
                {"detail": "program not initialized", "code": "program_missing"},
                status=404,
            )

        payload = {
            "is_subscription_active": program.is_subscription_active,
            "tenant_code": tenant.code,
            "tenant_name": tenant.name or "",
        }

        if not is_effective_staff(getattr(request, "user", None), tenant):
            return Response(payload)

        if core_repo.membership_exists_staff(tenant=tenant, user=request.user, staff_roles=("owner",)):
            from apps.billing.services import enrollment

            payload["card_registration_available"] = enrollment.available(program)
            payload["auto_billing_enrolled"] = enrollment.enrolled(program)
            payload["has_saved_card"] = enrollment.has_saved_card(program)

        # monthly_price is a VAT-exclusive compatibility field.  The explicit
        # breakdown below is the canonical staff UI/consumer contract.
        monthly_amounts = program.monthly_amounts
        list_amounts = program.list_monthly_amounts
        is_promo = program.billing_price_policy == "promotion"
        if program.cancel_at_period_end:
            status_display = f"{program.get_subscription_status_display()} (해지 예약)"
        else:
            status_display = program.get_subscription_status_display()

        payload.update({
            "plan": program.billing_plan,
            "plan_display": program.billing_plan_display,
            "monthly_price": program.billing_monthly_price,
            "monthly_supply_amount": monthly_amounts["supply_amount"],
            "monthly_tax_amount": monthly_amounts["tax_amount"],
            "monthly_total_amount": monthly_amounts["total_amount"],
            "monthly_price_includes_tax": False,
            "vat_rate_percent": program.monthly_vat_rate_percent,
            "original_price": program.list_monthly_price,
            "list_monthly_supply_amount": list_amounts["supply_amount"],
            "list_monthly_tax_amount": list_amounts["tax_amount"],
            "list_monthly_total_amount": list_amounts["total_amount"],
            "is_promo": is_promo,
            "discount_rate": program.monthly_discount_rate,
            "subscription_status": program.subscription_status,
            "subscription_status_display": status_display,
            "subscription_started_at": str(program.subscription_started_at) if program.subscription_started_at else None,
            "subscription_expires_at": str(program.subscription_expires_at) if program.subscription_expires_at else None,
            "service_access_expires_at": str(program.service_access_expires_at) if program.service_access_expires_at else None,
            "grace_period_days": program.grace_period_days,
            "grace_expires_at": str(program.grace_expires_at) if program.grace_expires_at else None,
            "days_remaining": program.days_remaining,
            "billing_email": program.billing_email,
            "billing_mode": program.billing_mode,
            "billing_price_policy": program.billing_price_policy,
            "is_contract_price": program.is_contract_price,
            "has_lifetime_price_guarantee": program.has_lifetime_price_guarantee,
            "price_guarantee_code": program.price_guarantee_code,
            "price_guarantee_label": program.price_guarantee_label,
            "billing_price_integrity": program.billing_price_integrity,
            "is_billing_price_ready": program.is_billing_price_ready,
            "next_billing_at": str(program.next_billing_at) if program.next_billing_at else None,
            "cancel_at_period_end": program.cancel_at_period_end,
            "canceled_at": str(program.canceled_at) if program.canceled_at else None,
        })

        return Response(payload)
