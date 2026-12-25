"""Read issued invoice items consistently across lists, details and totals."""

from django.db.models import Case, F, Q, Value, When
from django.db.models.functions import Coalesce

from .models import FeeTemplate, InvoiceItem


def classified_items(tenant):
    kinds = FeeTemplate.FeeType
    other = Value(kinds.OTHER)
    # Only an unchanged source can establish a legacy textbook. Keep the
    # existing catalog fallback for other legacy types without a snapshot.
    fee_type = Case(
        When(issued_fee_type__isnull=False, then="issued_fee_type"),
        When(
            fee_template__fee_type=kinds.TEXTBOOK,
            fee_template__updated_at__lt=F("created_at"),
            fee_template__name=F("description"),
            then=Value(kinds.TEXTBOOK),
        ),
        When(fee_template__fee_type=kinds.TEXTBOOK, then=other),
        default=Coalesce("fee_template__fee_type", other),
    )
    return InvoiceItem.objects.filter(tenant=tenant).filter(
        Q(fee_template__isnull=True) | Q(fee_template__tenant=tenant)
    ).annotate(fee_type=fee_type)
