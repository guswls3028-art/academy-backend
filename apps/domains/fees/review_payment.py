"""Settle a review invoice without invoking a payment gateway."""

from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.response import Response

from apps.api.config.settings import jeongseongwon_review_env as review
from .models import StudentInvoice
from .serializers import FeePaymentSerializer
from .services import record_payment
from .views import StudentFeeInvoiceDetailView, _resolve_student_or_children


class TestPaymentRequest(serializers.Serializer):
    amount = serializers.IntegerField(min_value=1)
    expected_paid_amount = serializers.IntegerField(min_value=0)
    attempt = serializers.UUIDField()


class ReviewFeePaymentView(StudentFeeInvoiceDetailView):
    http_method_names = ["post", "options"]

    @transaction.atomic
    def post(self, request, pk):
        tenant = request.tenant
        if (not getattr(settings, "JSW_REVIEW_FEE_PAYMENTS", False) or tenant.id != review.TENANT_ID
                or tenant.code != review.TENANT_CODE or request.get_host() != review.HOST):
            raise NotFound()
        students = _resolve_student_or_children(request, tenant)
        if not students:
            raise PermissionDenied("본인 또는 선택한 자녀의 청구서에서 결제해 주세요.")
        invoice = get_object_or_404(StudentInvoice.objects.select_for_update().exclude(status="CANCELLED"),
                                    pk=pk, tenant=tenant, student__in=students)
        form = TestPaymentRequest(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        if data["expected_paid_amount"] + data["amount"] != invoice.total_amount:
            return Response({"detail": "청구 금액이 변경되었습니다. 청구서를 다시 열어 주세요."}, status=409)
        try:
            payment = record_payment(tenant, invoice.pk, data["amount"], "OTHER",
                                     expected_paid_amount=data["expected_paid_amount"],
                                     idempotency_key=f"jsw-fee-{data['attempt']}",
                                     receipt_note="테스트 결제 · 실제 청구 없음")
        except ValueError as error:
            return Response({"detail": str(error)}, status=status.HTTP_409_CONFLICT)
        return Response(FeePaymentSerializer(payment).data)
