# apps/support/messaging/serializers.py
import hashlib
import json

from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound
from drf_spectacular.utils import extend_schema_field

from apps.core.services.jsw_academy import default_recipient
from apps.core.models import Tenant
from apps.domains.messaging.effective_templates import resolve_effective_template_status
from apps.domains.messaging.models import (
    MAX_MESSAGE_TEMPLATE_BODY_LENGTH,
    AutoSendConfig,
    MessageTemplate,
    MessageTemplateCreateRequest,
    ScheduledNotification,
)


def template_delete_block_reason(template, *, can_manage_system=False):
    if template.solapi_template_id or template.solapi_status:
        return "provider_bound"
    if bool(template.auto_send_configs.all()):
        return "auto_send_linked"
    if template.is_system and not can_manage_system:
        return "system_permission"
    return ""


class MessagingInfoSerializer(serializers.ModelSerializer):
    """GET/PATCH 응답: 테넌트 메시징 정보"""

    # 레거시 호환 필드. 응답 조립 단계에서 빈 값으로 고정한다.
    own_solapi_api_key = serializers.SerializerMethodField()
    own_solapi_api_secret = serializers.SerializerMethodField()
    own_ppurio_api_key = serializers.SerializerMethodField()
    own_ppurio_account = serializers.SerializerMethodField()
    has_own_credentials = serializers.SerializerMethodField()
    channel_source = serializers.CharField(read_only=True)
    resolved_pf_id = serializers.CharField(read_only=True)
    delivery_policy = serializers.CharField(read_only=True)
    alimtalk_available = serializers.BooleanField(read_only=True)
    tenant_messaging_enabled = serializers.BooleanField(
        source="messaging_is_active",
        read_only=True,
    )
    messaging_ops_hold = serializers.BooleanField(read_only=True)
    can_manage_messaging = serializers.BooleanField(read_only=True)
    messaging_disabled = serializers.BooleanField(read_only=True)
    messaging_disabled_reason = serializers.CharField(read_only=True)
    custom_channel_status = serializers.CharField(read_only=True)
    custom_channel_registered = serializers.BooleanField(read_only=True)
    custom_channel_reference = serializers.CharField(read_only=True)
    custom_channel_approved_templates = serializers.IntegerField(read_only=True)
    custom_channel_required_templates = serializers.IntegerField(read_only=True)
    custom_channel_test_available = serializers.BooleanField(read_only=True)
    custom_channel_last_test_status = serializers.CharField(read_only=True)
    custom_channel_last_tested_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
    )

    class Meta:
        model = Tenant
        fields = [
            "kakao_pfid", "messaging_sender", "messaging_provider",
            "own_solapi_api_key", "own_solapi_api_secret",
            "own_ppurio_api_key", "own_ppurio_account",
            "has_own_credentials",
            "channel_source", "resolved_pf_id", "delivery_policy",
            "alimtalk_available", "tenant_messaging_enabled",
            "messaging_ops_hold", "can_manage_messaging",
            "messaging_disabled", "messaging_disabled_reason",
            "custom_channel_status", "custom_channel_registered",
            "custom_channel_reference", "custom_channel_approved_templates",
            "custom_channel_required_templates", "custom_channel_test_available",
            "custom_channel_last_test_status", "custom_channel_last_tested_at",
        ]

    def get_own_solapi_api_key(self, _obj) -> str:
        return ""

    def get_own_solapi_api_secret(self, _obj) -> str:
        return ""

    def get_own_ppurio_api_key(self, _obj) -> str:
        return ""

    def get_own_ppurio_account(self, _obj) -> str:
        return ""

    def get_has_own_credentials(self, _obj) -> bool:
        return False


class MessagingActivationSerializer(serializers.Serializer):
    """학원 대표/관리자가 직접 제어하는 알림톡 전체 사용 설정."""

    tenant_messaging_enabled = serializers.BooleanField()


class NotificationLogSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    sent_at = serializers.DateTimeField()
    success = serializers.BooleanField()
    status = serializers.CharField()
    claimed_at = serializers.DateTimeField(allow_null=True)
    amount_deducted = serializers.DecimalField(max_digits=10, decimal_places=2)
    recipient_summary = serializers.CharField()
    template_summary = serializers.CharField()
    failure_reason = serializers.CharField()
    message_body = serializers.CharField()
    message_mode = serializers.CharField()
    source_tenant_id = serializers.IntegerField(allow_null=True)
    target_type = serializers.CharField()
    target_id = serializers.CharField()
    target_name = serializers.CharField()


class MessageTemplateConflict(APIException):
    status_code = 409
    default_detail = "다른 선생님이 문구를 변경했습니다. 최신 문구를 확인해 주세요."
    default_code = "template_conflict"

    def __init__(self, template):
        self.template = template
        super().__init__()


class MessageTemplateCreateConflict(APIException):
    status_code = 409
    default_detail = "같은 생성 요청으로 다른 문구를 저장할 수 없습니다. 새 저장 요청으로 다시 시도해 주세요."
    default_code = "template_request_conflict"

    def __init__(self, *, deleted=False):
        self.code = "template_create_deleted" if deleted else self.default_code
        detail = "이 저장 요청으로 만든 문구는 삭제되었습니다. 새 문구로 명시적으로 저장해 주세요." if deleted else self.default_detail
        super().__init__(detail)


class MessageTemplateSerializer(serializers.ModelSerializer):
    expected_updated_at = serializers.DateTimeField(required=False, write_only=True)
    client_request_id = serializers.UUIDField(required=False, write_only=True)

    def validate_client_request_id(self, value):
        if not isinstance(self.initial_data.get("client_request_id"), str):
            raise serializers.ValidationError("UUID 문자열이어야 합니다.")
        return value

    def validate(self, attrs):
        if self.instance is not None and "client_request_id" in attrs:
            raise serializers.ValidationError({"client_request_id": "새 문구 생성에만 사용할 수 있습니다."})
        if self.instance is None and "expected_updated_at" in attrs:
            raise serializers.ValidationError({"expected_updated_at": "기존 문구 수정에만 사용할 수 있습니다."})
        return attrs

    def create(self, validated_data):
        from django.db import transaction

        request_id = validated_data.pop("client_request_id", None)
        fingerprint = ""
        if request_id is not None:
            # Compare the original normalized creation intent, never the current
            # template body: later legitimate edits must survive a create retry.
            payload = {
                key: validated_data.get(key, MessageTemplate._meta.get_field(key).get_default())
                for key in ("name", "subject", "body", "category", "is_user_default")
            }
            fingerprint = hashlib.sha256(json.dumps(
                payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
        with transaction.atomic():
            Tenant.objects.select_for_update().get(pk=validated_data["tenant"].pk)
            if request_id is not None:
                receipt = MessageTemplateCreateRequest.objects.select_related("template").filter(
                    tenant=validated_data["tenant"], client_request_id=request_id,
                ).first()
                if receipt is not None:
                    if receipt.payload_fingerprint != fingerprint:
                        raise MessageTemplateCreateConflict()
                    if receipt.template_id is None:
                        raise MessageTemplateCreateConflict(deleted=True)
                    if receipt.template.tenant_id != validated_data["tenant"].pk:
                        raise MessageTemplateCreateConflict()
                    self.creation_replayed = True
                    self.creation_content_changed = any(
                        getattr(receipt.template, key) != payload[key]
                        for key in ("name", "subject", "body", "category")
                    )
                    return receipt.template
            if validated_data.get("is_user_default", False):
                MessageTemplate.objects.filter(
                    tenant=validated_data["tenant"],
                    category=validated_data.get("category", MessageTemplate.Category.DEFAULT),
                    is_user_default=True,
                ).update(is_user_default=False)
            template = super().create(validated_data)
            if request_id is not None:
                MessageTemplateCreateRequest.objects.create(
                    tenant=validated_data["tenant"], client_request_id=request_id,
                    payload_fingerprint=fingerprint, template=template,
                )
            return template

    def update(self, instance, validated_data):
        from django.db import transaction

        expected = validated_data.pop("expected_updated_at", None)
        with transaction.atomic():
            Tenant.objects.select_for_update().get(pk=instance.tenant_id)
            # Re-read after the shared tenant lock; another editor may have
            # changed the default or category while this request was validating.
            try:
                instance = MessageTemplate.objects.get(pk=instance.pk, tenant_id=instance.tenant_id)
            except MessageTemplate.DoesNotExist:
                raise NotFound("문구가 삭제되었거나 더 이상 사용할 수 없습니다.") from None
            # A committed response may have been lost. An identical conditional
            # retry succeeds without rewriting the row or bumping updated_at.
            unchanged = all(getattr(instance, key) == value for key, value in validated_data.items())
            if expected is not None:
                if unchanged:
                    return instance
                if expected != instance.updated_at:
                    raise MessageTemplateConflict(instance)
            if validated_data.get("is_user_default", instance.is_user_default):
                MessageTemplate.objects.filter(
                    tenant=instance.tenant,
                    category=validated_data.get("category", instance.category), is_user_default=True,
                ).exclude(pk=instance.pk).update(is_user_default=False)
            return super().update(instance, validated_data)

    body = serializers.CharField(max_length=MAX_MESSAGE_TEMPLATE_BODY_LENGTH)
    category = serializers.ChoiceField(
        choices=[*MessageTemplate.Category.choices, ("student", "학생")],
        required=False,
    )
    has_content_var = serializers.SerializerMethodField()
    alimtalk_envelope_type = serializers.SerializerMethodField()
    alimtalk_readiness = serializers.SerializerMethodField()
    can_delete = serializers.SerializerMethodField()
    delete_block_reason = serializers.SerializerMethodField()

    class Meta:
        model = MessageTemplate
        fields = [
            "id",
            "category",
            "name",
            "subject",
            "body",
            "is_system",
            "is_user_default",
            "solapi_template_id",
            "solapi_status",
            "has_content_var",
            "alimtalk_envelope_type",
            "alimtalk_readiness",
            "can_delete",
            "delete_block_reason",
            "created_at",
            "updated_at",
            "expected_updated_at",
            "client_request_id",
        ]
        read_only_fields = [
            "id",
            "is_system",
            "solapi_template_id",
            "solapi_status",
            "has_content_var",
            "can_delete",
            "delete_block_reason",
            "created_at",
            "updated_at",
        ]

    def get_delete_block_reason(self, obj) -> str:
        return template_delete_block_reason(
            obj, can_manage_system=bool(self.context.get("can_manage_system")),
        )

    def get_can_delete(self, obj) -> bool:
        return not self.get_delete_block_reason(obj)

    @staticmethod
    def _alimtalk_envelope(obj) -> tuple[str, str]:
        from apps.domains.messaging.alimtalk_content_builders import get_unified_for_category

        template_type, template_id = get_unified_for_category(
            obj.category,
            obj.name or "",
        )
        return template_type or "", (template_id or "").strip()

    def get_alimtalk_envelope_type(self, obj) -> str:
        return self._alimtalk_envelope(obj)[0]

    def get_alimtalk_readiness(self, obj) -> str:
        template_type, template_id = self._alimtalk_envelope(obj)
        if template_type and template_id:
            return "ready"
        if template_type:
            return "provider_template_missing"
        if obj.is_system:
            return "system_managed"
        return "envelope_selection_required"

    @staticmethod
    def get_has_content_var(obj) -> bool:
        """본문에 #{공지내용} 또는 #{내용} 변수가 있는지 — 자유양식 발송 가능 여부"""
        body = obj.body or ""
        return "#{공지내용}" in body or "#{내용}" in body

    @staticmethod
    def validate_category(value: str) -> str:
        # Frontend blockCategory has "student"; persisted template categories do not.
        if value == "student":
            return MessageTemplate.Category.DEFAULT
        return value


@extend_schema_field(
    {"type": "string", "enum": ["student", "parent"]},
    component_name="ManualSendRecipientScope",
)
class ManualSendRecipientScopeField(serializers.ChoiceField):
    """Document supported scopes while preserving the legacy staff rejection."""


class MessageTemplateCreateResponseSerializer(MessageTemplateSerializer):
    creation_content_changed = serializers.SerializerMethodField()

    class Meta(MessageTemplateSerializer.Meta):
        fields = [*MessageTemplateSerializer.Meta.fields, "creation_content_changed"]

    def get_creation_content_changed(self, _obj) -> bool:
        return bool(self.context.get("creation_content_changed", False))


class SendMessageRequestSerializer(serializers.Serializer):
    """알림톡 발송 요청: 학생/학부모 수신자 + 직접 입력 본문 또는 템플릿 ID."""

    video_makeup_homework = serializers.BooleanField(required=False, default=False)
    video_makeup_homework_fingerprint = serializers.RegexField(
        r"\A[0-9a-f]{64}\Z", required=False,
    )
    session_id = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    client_request_id = serializers.UUIDField(
        required=False,
        help_text="동일 발송 내용의 재시도와 학생/학부모 부분 요청에서 유지하는 UUID.",
    )
    student_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        max_length=200,
        allow_empty=True,
        required=False,
        default=list,
        help_text="수신 대상 학생 ID 목록 (send_to가 student/parent일 때 사용)",
    )
    staff_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        max_length=200,
        allow_empty=True,
        required=False,
        default=list,
        help_text="legacy field. 직원 대상 범용 발송은 비활성화됨.",
    )
    send_to = ManualSendRecipientScopeField(
        choices=[("student", "학생"), ("parent", "학부모"), ("staff", "직원")],
        default="parent",
        help_text="학생/학부모 번호로 보낼지",
    )
    message_mode = serializers.ChoiceField(
        choices=[("alimtalk", "알림톡만")],
        default="alimtalk",
        required=False,
        help_text="alimtalk",
    )
    template_id = serializers.IntegerField(required=False, allow_null=True)
    raw_body = serializers.CharField(required=False, allow_blank=True, max_length=5000)
    raw_subject = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=200,
    )
    scheduled_send_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text="예약 발송 시각. 비어 있으면 즉시 발송합니다.",
    )
    block_category = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=40,
        help_text=(
            "frontend 발송 진입점의 블록 카테고리 (grades/attendance/clinic 등). "
            "template_id 누락 또는 t.category 매핑 안 될 때 unified 봉투 fallback 매칭에 사용. "
            "학원장 본문 어떻게 수정해도 봉투(검수 양식)는 유지되어 발송 (domain.md §5)."
        ),
    )
    alimtalk_extra_vars = serializers.DictField(
        child=serializers.CharField(allow_blank=True, max_length=1000),
        required=False,
        default=dict,
        help_text="알림톡 추가 치환 변수 (예: {시험명: '수학', 시험성적: '80/100'})",
    )
    alimtalk_extra_vars_per_student = serializers.DictField(
        required=False,
        default=dict,
        help_text="학생별 개별 치환 변수 (key: student_id, value: {변수명: 값})",
    )

    def validate(self, attrs):
        if "request_id" in self.initial_data:
            raise serializers.ValidationError({"request_id": "요청 본문에는 client_request_id를 사용해 주세요."})
        if "send_to" not in self.initial_data:
            attrs["send_to"] = default_recipient(self.context.get("tenant"))
        send_to = attrs["send_to"]
        student_ids = attrs.get("student_ids") or []
        if send_to == "staff":
            raise serializers.ValidationError(
                {"send_to": "직원 대상 범용 발송은 비활성화되었습니다. 알림톡 운영/계정 경로만 사용할 수 있습니다."}
            )
        if not student_ids:
            raise serializers.ValidationError(
                {"student_ids": "학생/학부모 수신 시 최소 1명의 학생을 선택해 주세요."}
            )
        video_makeup = attrs.get("video_makeup_homework")
        if video_makeup:
            if attrs.get("block_category") != "assignment" or not attrs.get("session_id"):
                raise serializers.ValidationError({
                    "video_makeup_homework": "영상보강 과제 안내에는 차시와 과제 안내 유형이 필요합니다.",
                })
            if any(attrs.get(field) for field in (
                "raw_body", "raw_subject", "template_id", "alimtalk_extra_vars", "alimtalk_extra_vars_per_student",
            )):
                raise serializers.ValidationError({
                    "video_makeup_homework": "영상보강 과제 안내의 본문과 발송 양식은 차시 과제에서 생성됩니다.",
                })
            if self.context.get("allow_elapsed_schedule_for_replay") and not attrs.get("video_makeup_homework_fingerprint"):
                raise serializers.ValidationError({
                    "video_makeup_homework_fingerprint": "영상보강 과제 안내를 미리 본 뒤 발송해 주세요.",
                })
        elif attrs.get("video_makeup_homework_fingerprint"):
            raise serializers.ValidationError({"video_makeup_homework_fingerprint": "영상보강 과제 안내에만 사용할 수 있습니다."})
        per_student = attrs.get("alimtalk_extra_vars_per_student") or {}
        if len(attrs.get("alimtalk_extra_vars") or {}) > 50:
            raise serializers.ValidationError({
                "alimtalk_extra_vars": "치환값은 최대 50개까지 보낼 수 있습니다.",
            })
        if len(per_student) > 200:
            raise serializers.ValidationError({
                "alimtalk_extra_vars_per_student": "학생별 치환값은 최대 200명까지 보낼 수 있습니다.",
            })
        for student_key, values in per_student.items():
            if len(str(student_key)) > 20 or not isinstance(values, dict):
                raise serializers.ValidationError({
                    "alimtalk_extra_vars_per_student": "학생별 치환값 형식이 올바르지 않습니다.",
                })
            reviewed_states = values.get("_homework_notice_states")
            if "_homework_notice_states" in values and (
                attrs.get("block_category") != "grades" or not attrs.get("session_id")
                or not isinstance(reviewed_states, str)
            ):
                raise serializers.ValidationError({"alimtalk_extra_vars_per_student": "과제 상태는 차시 성적 화면에서 확인해 주세요."})
            # The review snapshot is not a template substitution or provider field.
            # The resolver bounds it against the session's actual referenced assignments.
            if len(values) - int(reviewed_states is not None) > 50 or any(
                len(str(key)) > 50 or len(str(value)) > 1000
                for key, value in values.items() if key != "_homework_notice_states"
            ):
                raise serializers.ValidationError({
                    "alimtalk_extra_vars_per_student": "학생별 치환값의 항목 또는 길이가 허용 범위를 초과했습니다.",
                })
        if len(json.dumps(attrs, ensure_ascii=False, default=str).encode("utf-8")) > 200_000:
            raise serializers.ValidationError({
                "detail": "발송 요청 크기가 너무 큽니다. 대상을 나누어 다시 시도해 주세요.",
            })
        if "raw_body" in attrs and not attrs["raw_body"].strip():
            raise serializers.ValidationError({"raw_body": "발송할 본문이 비어 있습니다. 내용을 작성해 주세요."})
        if not video_makeup and not attrs.get("template_id") and not (attrs.get("raw_body") or "").strip():
            raise serializers.ValidationError(
                {"raw_body": "직접 입력 본문을 넣거나 템플릿을 선택해 주세요."}
            )
        if not attrs.get("template_id") and (attrs.get("raw_body") or "").strip():
            if not (attrs.get("block_category") or "").strip():
                raise serializers.ValidationError(
                    {
                        "block_category": (
                            "템플릿 없이 직접 발송할 때는 발송 진입점 카테고리가 필요합니다. "
                            "미리보기/확인 발송 경로를 사용해 주세요."
                        )
                    }
                )
        scheduled_send_at = attrs.get("scheduled_send_at")
        if (
            scheduled_send_at is not None
            and scheduled_send_at <= timezone.now()
            and not self.context.get("allow_elapsed_schedule_for_replay")
        ):
            raise serializers.ValidationError(
                {"scheduled_send_at": "예약 발송 시각은 현재 이후여야 합니다."}
            )
        return attrs


class SendMessageResponseSerializer(serializers.Serializer):
    detail = serializers.CharField()
    request_id = serializers.UUIDField()
    accepted_count = serializers.IntegerField(min_value=0)
    enqueued = serializers.IntegerField(min_value=0)
    scheduled = serializers.IntegerField(min_value=0)
    enqueue_failed = serializers.IntegerField(min_value=0)
    cancelled_count = serializers.IntegerField(min_value=0)
    skipped_no_phone = serializers.IntegerField(min_value=0)
    replayed = serializers.BooleanField()


class ManualSendRequestTraceSerializer(serializers.Serializer):
    request_id = serializers.UUIDField()
    accepted_count = serializers.IntegerField(min_value=0)
    enqueued = serializers.IntegerField(min_value=0)
    scheduled = serializers.IntegerField(min_value=0)
    enqueue_failed = serializers.IntegerField(min_value=0)
    cancelled_count = serializers.IntegerField(min_value=0)
    skipped_no_phone = serializers.IntegerField(min_value=0)
    provider_accepted_count = serializers.IntegerField(min_value=0)
    provider_pending_count = serializers.IntegerField(min_value=0)
    provider_failed_count = serializers.IntegerField(min_value=0)
    provider_ambiguous_count = serializers.IntegerField(min_value=0)
    delivered_count = serializers.IntegerField(min_value=0, allow_null=True)


class NotificationLogListResponseSerializer(serializers.Serializer):
    results = serializers.ListField(child=serializers.DictField())
    count = serializers.IntegerField(min_value=0)
    request_trace = ManualSendRequestTraceSerializer(required=False, allow_null=True)


class ScheduledNotificationSerializer(serializers.ModelSerializer):
    recipient_summary = serializers.SerializerMethodField()
    message_preview = serializers.SerializerMethodField()
    target_type = serializers.SerializerMethodField()
    target_id = serializers.SerializerMethodField()
    target_name = serializers.SerializerMethodField()
    message_mode = serializers.SerializerMethodField()

    class Meta:
        model = ScheduledNotification
        fields = [
            "id",
            "dispatch_key",
            "trigger",
            "send_at",
            "status",
            "recipient_summary",
            "message_preview",
            "target_type",
            "target_id",
            "target_name",
            "message_mode",
            "created_at",
            "sent_at",
            "attempt_count",
            "next_attempt_at",
            "last_attempt_at",
            "error_message",
        ]

    @staticmethod
    def _payload(obj) -> dict:
        return obj.payload if isinstance(obj.payload, dict) else {}

    def get_recipient_summary(self, obj) -> str:
        payload = self._payload(obj)
        target_name = (payload.get("target_name") or "").strip()
        to = (payload.get("to") or "").strip()
        return " / ".join(part for part in [target_name, to] if part)

    def get_message_preview(self, obj) -> str:
        from apps.domains.messaging.security import (
            SENSITIVE_MESSAGE_PLACEHOLDER,
            is_sensitive_notification,
        )

        payload = self._payload(obj)
        if is_sensitive_notification(trigger=obj.trigger, payload=payload):
            return SENSITIVE_MESSAGE_PLACEHOLDER
        text = (payload.get("text") or "").strip()
        return text[:160]

    def get_target_type(self, obj) -> str:
        return (self._payload(obj).get("target_type") or "").strip()

    def get_target_id(self, obj) -> str:
        from apps.domains.messaging.security import sanitize_notification_target_id

        return sanitize_notification_target_id(self._payload(obj).get("target_id"))

    def get_target_name(self, obj) -> str:
        return (self._payload(obj).get("target_name") or "").strip()

    def get_message_mode(self, obj) -> str:
        return (self._payload(obj).get("message_mode") or "").strip()


class AutoSendConfigSerializer(serializers.ModelSerializer):
    template_name = serializers.CharField(source="template.name", read_only=True, default="")
    template_subject = serializers.CharField(source="template.subject", read_only=True, default="")
    template_body = serializers.CharField(source="template.body", read_only=True, default="")
    template_solapi_status = serializers.CharField(
        source="template.solapi_status", read_only=True, default=""
    )
    template_is_system = serializers.BooleanField(
        source="template.is_system", read_only=True, default=False
    )
    effective_solapi_template_id = serializers.SerializerMethodField()
    effective_template_solapi_status = serializers.SerializerMethodField()
    effective_template_source = serializers.SerializerMethodField()
    effective_template_is_approved = serializers.SerializerMethodField()
    effective_template_type = serializers.SerializerMethodField()
    # delay_mode/delay_value — 마이그레이션 전에도 안전하게 동작 (컬럼 미존재 시 기본값)
    delay_mode = serializers.SerializerMethodField()
    delay_value = serializers.SerializerMethodField()

    @staticmethod
    def _effective_status(obj):
        cached = getattr(obj, "_effective_template_status_cache", None)
        if cached is None:
            cached = resolve_effective_template_status(obj)
            obj._effective_template_status_cache = cached
        return cached

    def get_effective_solapi_template_id(self, obj) -> str:
        return self._effective_status(obj).solapi_template_id

    def get_effective_template_solapi_status(self, obj) -> str:
        return self._effective_status(obj).solapi_status

    def get_effective_template_source(self, obj) -> str:
        return self._effective_status(obj).source

    def get_effective_template_is_approved(self, obj) -> bool:
        return self._effective_status(obj).is_approved

    def get_effective_template_type(self, obj) -> str:
        return self._effective_status(obj).template_type

    def get_delay_mode(self, obj) -> str:
        try:
            return (obj.delay_mode or "immediate") if hasattr(obj, "delay_mode") else "immediate"
        except Exception:
            return "immediate"

    def get_delay_value(self, obj):
        try:
            return obj.delay_value if hasattr(obj, "delay_value") else None
        except Exception:
            return None

    class Meta:
        model = AutoSendConfig
        fields = [
            "id",
            "trigger",
            "template",
            "template_name",
            "template_subject",
            "template_body",
            "template_solapi_status",
            "template_is_system",
            "effective_solapi_template_id",
            "effective_template_solapi_status",
            "effective_template_source",
            "effective_template_is_approved",
            "effective_template_type",
            "enabled",
            "message_mode",
            "minutes_before",
            "delay_mode",
            "delay_value",
            "show_actual_time",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class AutoSendConfigUpdateSerializer(serializers.Serializer):
    """PATCH: 개별 config 수정"""
    template_id = serializers.IntegerField(required=False, allow_null=True)
    enabled = serializers.BooleanField(required=False)
    message_mode = serializers.ChoiceField(
        choices=[("alimtalk", "알림톡만")],
        required=False,
    )
    minutes_before = serializers.IntegerField(required=False, allow_null=True, min_value=0)
    delay_mode = serializers.ChoiceField(
        choices=[("immediate", "즉시 발송"), ("delay_minutes", "N분 후 발송"), ("scheduled_hour", "지정 시각 발송")],
        required=False,
    )
    delay_value = serializers.IntegerField(required=False, allow_null=True, min_value=0)
    show_actual_time = serializers.BooleanField(required=False)

    def validate(self, attrs):
        delay_mode = attrs.get("delay_mode")
        delay_value = attrs.get("delay_value")
        if delay_mode == "scheduled_hour" and delay_value is not None and delay_value > 23:
            raise serializers.ValidationError(
                {"delay_value": "지정 시각은 0~23 사이여야 합니다."}
            )
        return attrs
