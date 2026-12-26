"""Read-only subscription billing for the staff workspace and academy owner."""

from datetime import date

from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import generics, serializers
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from apps.api.common.pagination import AcademyPageNumberPagination
from apps.api.common.query_params import parse_query_int
from apps.billing.serializers import PaymentNoticeSerializer
from apps.billing.services import statement
from apps.core.permissions import TenantResolvedAndOwner, TenantResolvedAndStaff


def _today():
    return timezone.localdate(timezone=timezone.get_default_timezone())


class OverdueNoticeSerializer(PaymentNoticeSerializer):
    state = serializers.ChoiceField(choices=("UNPAID", "REJECTED", "FAILED"))
    days_overdue = serializers.SerializerMethodField()

    def get_days_overdue(self, row) -> int:
        return (self.context["view"].today - row["due_date"]).days


class OverdueNoticeListView(generics.ListAPIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]
    serializer_class = OverdueNoticeSerializer

    def get_queryset(self):
        self.today = _today()
        return statement.overdue_notices(self.request.tenant, self.today)


class StatementTransactionSerializer(serializers.Serializer):
    status = serializers.CharField()
    amount = serializers.IntegerField()
    processed_at = serializers.DateTimeField(allow_null=True)
    refunded_amount = serializers.IntegerField()
    refunded_at = serializers.DateTimeField(allow_null=True)


class StatementInvoiceSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    invoice_number = serializers.CharField()
    tenant_name = serializers.CharField()
    period_start = serializers.DateField()
    period_end = serializers.DateField()
    due_date = serializers.DateField()
    total_amount = serializers.IntegerField()
    supply_amount = serializers.IntegerField()
    tax_amount = serializers.IntegerField()
    billing_mode = serializers.CharField()
    status = serializers.CharField()
    created_at = serializers.DateTimeField()
    paid_at = serializers.DateTimeField(allow_null=True)
    paid_amount = serializers.SerializerMethodField()
    refunded_amount = serializers.SerializerMethodField()
    notice_status = serializers.CharField(allow_null=True)
    deposited_at = serializers.DateTimeField(allow_null=True)
    submitted_at = serializers.DateTimeField(allow_null=True)
    reviewed_at = serializers.DateTimeField(allow_null=True)
    days_overdue = serializers.SerializerMethodField()
    transactions = StatementTransactionSerializer(source="statement_transactions", many=True)

    def get_days_overdue(self, invoice) -> int:
        return (self.context["today"] - invoice.due_date).days if invoice.is_overdue else 0

    def get_paid_amount(self, invoice) -> int:
        return statement.gross_received(invoice.statement_transactions)

    def get_refunded_amount(self, invoice) -> int:
        return sum(tx.refunded_amount for tx in invoice.statement_transactions)


class StatementSummarySerializer(serializers.Serializer):
    overdue_count = serializers.IntegerField()
    overdue_amount = serializers.IntegerField()
    review_count = serializers.IntegerField()
    review_amount = serializers.IntegerField()
    paid_amount = serializers.IntegerField()
    refunded_amount = serializers.IntegerField()


class BillingStatementSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    summary = StatementSummarySerializer()
    results = StatementInvoiceSerializer(many=True)


def _period_date(params, key):
    if key not in params:
        return None
    try:
        value = date.fromisoformat(params[key])
        if value.isoformat() == params[key]:
            return value
    except ValueError:
        pass
    raise ValidationError({key: "날짜를 YYYY-MM-DD 형식으로 입력해 주세요."})


def _statement_filters(params):
    allowed = {"status", "q", "from", "to", "page", "page_size", "format"}
    if any(key not in allowed or len(values) != 1 for key, values in params.lists()):
        raise ValidationError({"detail": "지원하지 않거나 중복된 조회 조건입니다."})
    status = params.get("status", "all")
    if status not in statement.STATEMENT_STATUSES:
        raise ValidationError({"status": "올바른 청구 상태를 선택해 주세요."})
    q = params.get("q", "").strip()
    if len(q) > 30 or "\x00" in q:
        raise ValidationError({"q": "청구서 번호를 확인해 주세요."})
    start = _period_date(params, "from")
    end = _period_date(params, "to")
    if start and end and start > end:
        raise ValidationError({"to": "종료일은 시작일보다 빠를 수 없습니다."})
    parse_query_int(params, "page_size", min_value=1, max_value=AcademyPageNumberPagination.max_page_size)
    return {"status": status, "q": q, "start": start, "end": end}


class BillingStatementView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndOwner]

    @extend_schema(
        parameters=[
            OpenApiParameter("page", int),
            OpenApiParameter("page_size", int),
            OpenApiParameter("status", str, enum=statement.STATEMENT_STATUSES, default="all"),
            OpenApiParameter("q", str, description="청구서 번호 일부"),
            OpenApiParameter("from", OpenApiTypes.DATE, description="청구 기간 시작일 하한 (포함)"),
            OpenApiParameter("to", OpenApiTypes.DATE, description="청구 기간 시작일 상한 (포함)"),
        ],
        responses={200: BillingStatementSerializer},
    )
    def get(self, request):
        today = _today()
        scope = statement.statement_invoices(
            request.tenant, today, **_statement_filters(request.query_params),
        )
        paginator = AcademyPageNumberPagination()
        page = paginator.paginate_queryset(statement.statement_rows(scope, request.tenant), request)
        rows = StatementInvoiceSerializer(page, many=True, context={"today": today}).data
        response = paginator.get_paginated_response(rows)
        response.data["summary"] = statement.statement_summary(scope, request.tenant)
        return response
