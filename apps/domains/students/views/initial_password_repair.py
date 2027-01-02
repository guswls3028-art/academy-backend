"""Explicit staff preview and commit, separate from public account recovery."""
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.api.common.throttles import StaffPasswordResetThrottle
from apps.core.permissions import TenantResolvedAndStaff
from ..services.account_recovery import AccountRecoveryDeliveryError, AccountRecoveryValidationError
from ..services.initial_password_repair import RepairConflict, repair_initial_passwords


class RepairRequest(serializers.Serializer):
    student_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), min_length=1, max_length=20)
    student_password = serializers.CharField(required=False, write_only=True, trim_whitespace=False, min_length=4, max_length=128)
    parent_password = serializers.CharField(required=False, write_only=True, trim_whitespace=False, min_length=4, max_length=128)
    preview_token = serializers.CharField(required=False, trim_whitespace=False, max_length=256)

    def to_internal_value(self, data):
        error = serializers.ValidationError({"detail": "학생을 1~20명 선택하고 정정할 비밀번호를 4~128자로 입력해 주세요."})
        if not isinstance(data, dict) or data.keys() - self.fields.keys():
            raise error
        ids = data.get("student_ids")
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 20
                or any(type(i) is not int or not 0 < i < 2**63 for i in ids)
                or len(set(ids)) != len(ids)
                or not {"student_password", "parent_password"}.intersection(data)
                or any(not isinstance(v, str) or not v.strip() for k, v in data.items() if k != "student_ids")):
            raise error
        try:
            return super().to_internal_value(data)
        except serializers.ValidationError:
            raise error from None


class RepairResponse(serializers.Serializer):
    applied = serializers.BooleanField()
    preview_token = serializers.CharField(allow_blank=True)
    eligible = serializers.IntegerField()
    skipped = serializers.IntegerField()
    notices = serializers.IntegerField()
    rows = serializers.ListField(child=serializers.DictField())


class InitialPasswordRepairView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]
    throttle_classes = [StaffPasswordResetThrottle]

    @extend_schema(request=RepairRequest, responses={200: RepairResponse})
    def post(self, request):
        payload = RepairRequest(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            result = repair_initial_passwords(tenant=request.tenant, actor=request.user, **payload.validated_data)
        except RepairConflict:
            return Response({"detail": "계정 상태가 달라졌거나 확인 시간이 지났습니다. 대상을 다시 확인해 주세요."}, status=409)
        except AccountRecoveryValidationError as exc:
            return Response({"detail": exc.detail}, status=400)
        except AccountRecoveryDeliveryError:
            return Response({"detail": "알림톡 접수에 실패해 전체 정정을 취소했습니다. 발송 설정을 확인한 뒤 다시 시도해 주세요."}, status=503)
        return Response(result, headers={"Cache-Control": "no-store"})
