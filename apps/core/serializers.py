# PATH: apps/core/serializers.py
from rest_framework import serializers
from django.contrib.auth import get_user_model
from django.db import transaction

from apps.core.models import Attendance, Expense, Program
from academy.adapters.db.django import repositories_core as core_repo
from apps.infrastructure.storage import r2 as r2_storage

User = get_user_model()


class UserSerializer(serializers.ModelSerializer):
    tenantRole = serializers.SerializerMethodField()
    linkedStudents = serializers.SerializerMethodField()
    first_login_guide_required = serializers.SerializerMethodField()
    subscription_notice = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "name",
            "phone",
            "is_staff",
            "is_superuser",
            "tenantRole",
            "linkedStudents",
            "must_change_password",
            "first_login_guide_required",
            "subscription_notice",
        ]

    def get_tenantRole(self, user):
        request = self.context.get("request")
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return None
        membership = core_repo.membership_get(tenant=tenant, user=user, is_active=True)
        return membership.role if membership else None

    def get_linkedStudents(self, user):
        """학부모일 때 연결된 자녀 목록 (삭제되지 않은 학생만). [{ id, name }, ...]"""
        request = self.context.get("request")
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return None
        membership = core_repo.membership_get(tenant=tenant, user=user, is_active=True)
        if not membership or membership.role != "parent":
            return None
        parent = core_repo.parent_get_by_user(user)
        if not parent or parent.tenant_id != tenant.id:
            return None
        students = list(
            parent.students.filter(
                tenant=tenant,
                deleted_at__isnull=True,
            )
            .order_by("id")
            .values_list("id", "name")
        )
        return [{"id": sid, "name": (name or "").strip() or "학생"} for sid, name in students]

    def get_first_login_guide_required(self, user):
        """현재 테넌트의 활성 계정이 첫 접속 안내를 아직 확인하지 않았는지 반환."""
        request = self.context.get("request")
        tenant = getattr(request, "tenant", None)
        if not tenant:
            return False
        membership = core_repo.membership_get(tenant=tenant, user=user, is_active=True)
        return bool(membership and user.first_login_guide_completed_at is None)

    def get_subscription_notice(self, user):
        if self.get_tenantRole(user) not in {"owner", "admin", "teacher", "staff"}:
            return None
        tenant = self.context["request"].tenant
        program = core_repo.program_get_by_tenant(tenant)
        return program.subscription_notice if program else None


class ProgramPublicSerializer(serializers.ModelSerializer):
    learning_features_enabled = serializers.SerializerMethodField()
    tenantCode = serializers.SerializerMethodField()
    isPlatformAdmin = serializers.SerializerMethodField()

    class Meta:
        model = Program
        fields = [
            "tenantCode",
            "isPlatformAdmin",
            "learning_features_enabled",
            "display_name",
            "brand_key",
            "login_variant",
            "feature_flags",
            "ui_config",
            "is_active",
        ]

    def get_learning_features_enabled(self, obj: Program) -> bool:
        from apps.core.services.learning_features import learning_features_enabled

        return learning_features_enabled(obj.tenant, program=obj)

    def get_tenantCode(self, obj: Program) -> str:
        tenant = getattr(obj, "tenant", None)
        return getattr(tenant, "code", "") or ""

    def get_isPlatformAdmin(self, obj: Program) -> bool:
        from django.conf import settings
        tenant = getattr(obj, "tenant", None)
        if not tenant:
            return False
        owner_tenant_id = getattr(settings, "OWNER_TENANT_ID", None)
        return tenant.id == owner_tenant_id

    def to_representation(self, instance):
        from apps.core.services.student_home import HOME_KEY, valid_home

        data = super().to_representation(instance)
        cfg = dict(instance.ui_config) if isinstance(instance.ui_config, dict) else {}
        if HOME_KEY in cfg and not valid_home(cfg[HOME_KEY]):
            cfg.pop(HOME_KEY)
        resolved = r2_storage.resolve_admin_logo_url(
            logo_key=cfg.get("logo_key"),
            logo_url=cfg.get("logo_url"),
        )
        if resolved is not None:
            cfg["logo_url"] = resolved
        data["ui_config"] = cfg
        return data


class ProgramUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Program
        fields = [
            "display_name",
            "brand_key",
            "login_variant",
            "plan",
            "feature_flags",
            "ui_config",
            "is_active",
        ]

    def _is_owner_or_superuser(self):
        request = self.context.get("request")
        if not request:
            return False
        from apps.core.models import TenantMembership
        tenant = getattr(request, "tenant", None)
        user = getattr(request, "user", None)
        if not tenant or not user:
            return False
        if getattr(user, "is_superuser", False):
            return True
        return TenantMembership.objects.filter(
            user=user, tenant=tenant, is_active=True, role="owner"
        ).exists()

    def validate_plan(self, value):
        """플랜 변경은 owner만 가능."""
        if not self._is_owner_or_superuser():
            raise serializers.ValidationError("플랜 변경은 대표만 가능합니다.")
        return value

    def validate_is_active(self, value):
        """프로그램 활성화/비활성화는 owner만 가능."""
        if not self._is_owner_or_superuser():
            raise serializers.ValidationError("프로그램 활성화/비활성화는 대표만 가능합니다.")
        return value

    def validate_feature_flags(self, value):
        """기능 플래그 변경은 owner만 가능. clinic_mode="regular"는 section_mode=true 필수."""
        if not self._is_owner_or_superuser():
            raise serializers.ValidationError("기능 설정 변경은 대표만 가능합니다.")
        if not isinstance(value, dict):
            raise serializers.ValidationError("기능 설정은 객체 형식이어야 합니다.")
        if isinstance(value, dict):
            if value.get("clinic_mode") == "regular" and not value.get("section_mode"):
                raise serializers.ValidationError(
                    "정규형 클리닉 모드(clinic_mode=regular)는 반 편성 모드(section_mode)가 "
                    "활성화되어야 사용할 수 있습니다."
                )
        return value

    def validate_ui_config(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("화면 설정은 객체 형식이어야 합니다.")
        return value

    @transaction.atomic
    def update(self, instance, validated_data):
        # Branding/settings and billing share Program. Save against the current
        # row so an unrelated partial edit cannot undo a committed cancellation.
        locked = Program.objects.select_for_update().get(
            pk=instance.pk, tenant_id=instance.tenant_id,
        )
        if "feature_flags" in validated_data:
            # Operational cutover is never writable via a branding/preferences update.
            flags = validated_data["feature_flags"]
            current = locked.feature_flags if isinstance(locked.feature_flags, dict) else {}
            key = "jsw_receipt_enabled_since"
            if key in flags and (key not in current or flags[key] != current[key]):
                raise serializers.ValidationError({"feature_flags": "수납 안내 시작 시각은 변경할 수 없습니다."})
            if key in current:
                flags[key] = current[key]
        if "ui_config" in validated_data:
            from apps.core.services.student_home import HOME_KEY

            current = locked.ui_config if isinstance(locked.ui_config, dict) else {}
            config = validated_data["ui_config"]
            if HOME_KEY in config and (HOME_KEY not in current or config[HOME_KEY] != current[HOME_KEY]):
                raise serializers.ValidationError({"ui_config": "학생 홈은 테마의 학생 홈 설정에서 변경해 주세요."})
            if HOME_KEY in current:
                config[HOME_KEY] = current[HOME_KEY]
        return super().update(locked, validated_data)


class ProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "name", "phone"]


class AttendanceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Attendance
        fields = "__all__"
        read_only_fields = ["user", "tenant", "duration_hours", "amount"]


class ExpenseSerializer(serializers.ModelSerializer):
    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError("금액은 1원 이상이어야 합니다.")
        return value

    class Meta:
        model = Expense
        fields = "__all__"
        read_only_fields = ["user", "tenant"]
