"""Route-level fee dependencies for the student app."""

from __future__ import annotations

from apps.domains.fees.views import (
    StudentFeeInvoiceDetailView,
    StudentFeeInvoiceListView,
    StudentFeePaymentListView,
)


def review_payment_routes():
    from django.conf import settings
    from django.urls import path

    if not getattr(settings, "JSW_REVIEW_FEE_PAYMENTS", False):
        return []
    from apps.domains.fees.review_payment import ReviewFeePaymentView

    return [path("fees/invoices/<int:pk>/test-payment/", ReviewFeePaymentView.as_view())]


__all__ = [
    "review_payment_routes",
    "StudentFeeInvoiceDetailView",
    "StudentFeeInvoiceListView",
    "StudentFeePaymentListView",
]

