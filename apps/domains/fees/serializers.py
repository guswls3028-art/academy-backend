# PATH: apps/domains/fees/serializers.py

import re

from rest_framework import serializers

from . import guides
from .models import (
    FeeTemplate,
    StudentFee,
    StudentInvoice,
    InvoiceItem,
    FeePayment,
)


_BILLING_MONTH_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


# ========================================================
# FeeTemplate
# ========================================================

class FeeTemplateSerializer(serializers.ModelSerializer):
    fee_type_display = serializers.CharField(source="get_fee_type_display", read_only=True)
    billing_cycle_display = serializers.CharField(source="get_billing_cycle_display", read_only=True)
    lecture_title = serializers.CharField(source="lecture.title", read_only=True, default=None)

    class Meta:
        model = FeeTemplate
        fields = [
            "id", "name", "fee_type", "fee_type_display",
            "billing_cycle", "billing_cycle_display",
            "amount", "lecture", "lecture_title",
            "auto_assign", "is_active", "memo",
            "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class FeeTemplateCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = FeeTemplate
        fields = [
            "name", "fee_type", "billing_cycle", "amount",
            "lecture", "auto_assign", "is_active", "memo",
        ]


# ========================================================
# StudentFee
# ========================================================

class StudentFeeSerializer(serializers.ModelSerializer):
    student_name = serializers.CharField(source="student.name", read_only=True)
    fee_template_name = serializers.CharField(source="fee_template.name", read_only=True)
    fee_type = serializers.CharField(source="fee_template.fee_type", read_only=True)
    effective_amount = serializers.IntegerField(read_only=True)
    lecture_title = serializers.CharField(source="fee_template.lecture.title", read_only=True, default=None)

    class Meta:
        model = StudentFee
        fields = [
            "id", "student", "student_name",
            "fee_template", "fee_template_name", "fee_type",
            "enrollment", "lecture_title",
            "adjusted_amount", "discount_amount", "discount_reason",
            "billing_start_month", "billing_end_month",
            "effective_amount", "is_active",
            "created_at", "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        instance = self.instance
        if (
            instance is not None
            and "student" in attrs
            and attrs["student"].id != instance.student_id
        ):
            raise serializers.ValidationError({
                "student": "학생 비용의 학생은 생성 후 변경할 수 없습니다.",
            })
        start = attrs.get(
            "billing_start_month",
            instance.billing_start_month if instance else "",
        )
        end = attrs.get(
            "billing_end_month",
            instance.billing_end_month if instance else "",
        )
        errors = {}
        if start and not _BILLING_MONTH_PATTERN.fullmatch(start):
            errors["billing_start_month"] = "YYYY-MM 형식의 유효한 월을 입력하세요."
        if end and not _BILLING_MONTH_PATTERN.fullmatch(end):
            errors["billing_end_month"] = "YYYY-MM 형식의 유효한 월을 입력하세요."
        if not errors and start and end and start > end:
            errors["billing_end_month"] = "청구 종료월은 시작월보다 빠를 수 없습니다."
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class StudentFeeBulkAssignSerializer(serializers.Serializer):
    student_ids = serializers.ListField(
        child=serializers.IntegerField(),
        min_length=1,
        max_length=200,
    )
    fee_template_id = serializers.IntegerField()


class StudentFeeBulkAssignResultSerializer(serializers.Serializer):
    created = serializers.IntegerField(min_value=0)
    skipped = serializers.IntegerField(min_value=0)
    total = serializers.IntegerField(min_value=0)


# ========================================================
# InvoiceItem
# ========================================================

class InvoiceItemSerializer(serializers.ModelSerializer):
    is_textbook = serializers.BooleanField(read_only=True)
    textbook_note = serializers.CharField(read_only=True, allow_null=True)
    class Meta:
        model = InvoiceItem
        fields = ["id", "description", "amount", "fee_template", "is_textbook", "textbook_note"]
        read_only_fields = ["id"]


# ========================================================
# StudentInvoice
# ========================================================

class InvoiceGuideSummarySerializer(serializers.ModelSerializer):
    has_textbooks = serializers.BooleanField(read_only=True)
    version = serializers.SerializerMethodField()
    can_remind = serializers.SerializerMethodField()
    reminder_count = serializers.SerializerMethodField()
    active_reminder_at = serializers.SerializerMethodField()

    def get_version(self, obj) -> str:
        return guides.invoice_version(obj)

    def get_can_remind(self, obj) -> bool:
        return guides.can_remind(obj)

    def get_reminder_count(self, obj) -> int:
        return len(obj.reminder_history or [])

    def get_active_reminder_at(self, obj) -> str | None:
        return guides.active_reminder(obj)


class StudentInvoiceListSerializer(InvoiceGuideSummarySerializer):
    student_name = serializers.CharField(source="student.name", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    outstanding_amount = serializers.IntegerField(read_only=True)

    class Meta:
        model = StudentInvoice
        fields = [
            "id", "invoice_number",
            "student", "student_name",
            "billing_year", "billing_month",
            "total_amount", "paid_amount", "outstanding_amount",
            "status", "status_display",
            "due_date", "paid_at",
            "memo", "created_at", "has_textbooks",
            "version", "can_remind", "reminder_count", "active_reminder_at",
        ]


class ReminderEventSerializer(serializers.Serializer):
    at = serializers.DateTimeField()
    amount = serializers.IntegerField()
    requested_by_id = serializers.IntegerField(allow_null=True, default=None)
    requested_by_name = serializers.CharField(allow_null=True, default=None)


class StudentInvoiceDetailSerializer(InvoiceGuideSummarySerializer):
    student_name = serializers.CharField(source="student.name", read_only=True)
    student_phone = serializers.CharField(source="student.phone", read_only=True, default=None)
    student_parent_phone = serializers.CharField(source="student.parent_phone", read_only=True, default=None)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    outstanding_amount = serializers.IntegerField(read_only=True)
    items = serializers.SerializerMethodField()
    reminder_history = ReminderEventSerializer(many=True, read_only=True, allow_null=True)
    payments = serializers.SerializerMethodField()

    class Meta:
        model = StudentInvoice
        fields = [
            "id", "invoice_number",
            "student", "student_name", "student_phone", "student_parent_phone",
            "billing_year", "billing_month",
            "total_amount", "paid_amount", "outstanding_amount",
            "status", "status_display",
            "due_date", "paid_at",
            "memo", "created_by",
            "items", "payments", "has_textbooks",
            "version", "can_remind", "reminder_count", "active_reminder_at", "reminder_history",
            "created_at", "updated_at",
        ]

    def get_items(self, obj) -> list[dict]:
        rows = guides.visible_items(obj.tenant_id).filter(invoice=obj).order_by("id")
        return InvoiceItemSerializer(rows, many=True).data

    def get_payments(self, obj) -> list[dict]:
        payments = (
            obj.payments.filter(tenant_id=obj.tenant_id, student_id=obj.student_id, status="SUCCESS")
            .select_related("student")
            .order_by("-paid_at", "-id")
        )
        return FeePaymentSerializer(payments, many=True).data


class StudentInvoiceUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = StudentInvoice
        fields = ["due_date", "memo"]


class GenerateInvoicesSerializer(serializers.Serializer):
    billing_year = serializers.IntegerField(min_value=2020, max_value=2100)
    billing_month = serializers.IntegerField(min_value=1, max_value=12)
    due_date = serializers.DateField()


class GenerateInvoicesResultSerializer(serializers.Serializer):
    created = serializers.IntegerField(min_value=0)
    skipped = serializers.IntegerField(min_value=0)
    errors = serializers.ListField(child=serializers.CharField())


# ========================================================
# FeePayment
# ========================================================

class FeePaymentSerializer(serializers.ModelSerializer):
    student_name = serializers.CharField(source="student.name", read_only=True)
    payment_method_display = serializers.CharField(source="get_payment_method_display", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    invoice_number = serializers.CharField(source="invoice.invoice_number", read_only=True)

    class Meta:
        model = FeePayment
        fields = [
            "id", "invoice", "invoice_number",
            "student", "student_name",
            "amount", "payment_method", "payment_method_display",
            "status", "status_display",
            "paid_at", "recorded_by",
            "receipt_note", "memo", "public_receipt",
            "created_at",
        ]
        read_only_fields = ["id", "student", "recorded_by", "created_at"]


class RecordPaymentSerializer(serializers.Serializer):
    invoice_id = serializers.IntegerField()
    amount = serializers.IntegerField(min_value=1)
    expected_paid_amount = serializers.IntegerField(required=False, min_value=0)
    payment_method = serializers.ChoiceField(choices=["CARD", "BANK_TRANSFER", "CASH", "OTHER"])
    paid_at = serializers.DateTimeField(required=False)
    receipt_note = serializers.CharField(required=False, allow_blank=True, default="", max_length=300)
    memo = serializers.CharField(required=False, allow_blank=True, default="", max_length=500)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, default="", max_length=100)


class FeeDepositAccountSerializer(serializers.Serializer):
    bank = serializers.RegexField(r"^[^<>\x00-\x1f]{1,30}$", allow_blank=True)
    number = serializers.RegexField(r"^[0-9]+(?:-[0-9]+)*$", allow_blank=True, max_length=35)
    holder = serializers.RegexField(r"^[^<>\x00-\x1f]{1,60}$", allow_blank=True)

    def validate(self, attrs):
        if any(attrs.get(k) for k in ("bank", "number", "holder")):
            digits = attrs["number"].replace("-", "")
            if not attrs["bank"] or not attrs["holder"] or not 6 <= len(digits) <= 25:
                raise serializers.ValidationError("은행과 예금주, 계좌번호 6~25자리를 모두 입력해 주세요.")
        return attrs


class FeeDepositAccountWriteSerializer(FeeDepositAccountSerializer):
    expected_version = serializers.CharField(max_length=64)


class FeeDepositAccountReadSerializer(FeeDepositAccountSerializer):
    version = serializers.CharField()


class ReminderSelectionSerializer(serializers.Serializer):
    id = serializers.IntegerField(min_value=1)
    expected_version = serializers.CharField(max_length=64)


class InvoiceReminderRequestSerializer(serializers.Serializer):
    request_id = serializers.UUIDField()
    items = ReminderSelectionSerializer(many=True, allow_empty=False, max_length=500)


class InvoiceReminderResultSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    replayed = serializers.BooleanField()


class TextbookNoteSerializer(serializers.Serializer):
    id = serializers.IntegerField(min_value=1)
    textbook_note = serializers.RegexField(r"^[^<>\x00]*$", max_length=300, allow_blank=True)


class PublicReceiptSerializer(serializers.Serializer):
    id = serializers.IntegerField(min_value=1)
    public_receipt = serializers.RegexField(r"^[^<>\x00-\x1f]*$", max_length=100, allow_blank=True)


class InvoiceGuideWriteSerializer(serializers.Serializer):
    expected_version = serializers.CharField(max_length=64)
    memo = serializers.CharField(allow_blank=True, trim_whitespace=False)
    items = TextbookNoteSerializer(many=True)
    payments = PublicReceiptSerializer(many=True)


# Positive allowlists keep staff contact information and private notes out of
# both direct invoice details and the independent student payment history.
class FamilyPaymentSerializer(serializers.ModelSerializer):
    invoice_number = serializers.CharField(source="invoice.invoice_number", read_only=True)
    payment_method_display = serializers.CharField(source="get_payment_method_display", read_only=True)

    class Meta:
        model = FeePayment
        fields = ["id", "invoice_number", "amount", "payment_method_display", "paid_at", "public_receipt"]


class FamilyInvoiceListSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    outstanding_amount = serializers.IntegerField(read_only=True)
    has_textbooks = serializers.BooleanField(read_only=True)
    active_reminder_at = serializers.SerializerMethodField()

    class Meta:
        model = StudentInvoice
        fields = [
            "id", "invoice_number", "billing_year", "billing_month", "due_date", "total_amount",
            "paid_amount", "outstanding_amount", "status", "status_display", "paid_at",
            "created_at", "has_textbooks", "active_reminder_at",
        ]

    def get_active_reminder_at(self, obj) -> str | None:
        return guides.active_reminder(obj)


class FamilyInvoiceItemSerializer(serializers.ModelSerializer):
    is_textbook = serializers.BooleanField(read_only=True)

    class Meta:
        model = InvoiceItem
        fields = ["id", "description", "amount", "is_textbook", "textbook_note"]


class FamilyInvoiceDetailSerializer(FamilyInvoiceListSerializer):
    items = serializers.SerializerMethodField()
    payments = serializers.SerializerMethodField()
    deposit_account = serializers.SerializerMethodField()

    class Meta(FamilyInvoiceListSerializer.Meta):
        fields = [*FamilyInvoiceListSerializer.Meta.fields, "items", "payments", "deposit_account"]

    def get_items(self, obj) -> list[dict]:
        rows = guides.visible_items(obj.tenant_id).filter(invoice=obj).order_by("id")
        return FamilyInvoiceItemSerializer(rows, many=True).data

    def get_payments(self, obj) -> list[dict]:
        rows = obj.payments.filter(tenant_id=obj.tenant_id, student_id=obj.student_id, status="SUCCESS")
        return FamilyPaymentSerializer(rows.order_by("-paid_at", "-id"), many=True).data

    def get_deposit_account(self, obj) -> dict | None:
        if guides.can_remind(obj):
            account = guides.FeeDepositAccount.objects.filter(tenant_id=obj.tenant_id).exclude(number="").first()
            if account:
                return FeeDepositAccountSerializer(account).data
        return None
