from collections.abc import Mapping

from django.views.decorators.debug import sensitive_variables
try:
    from drf_spectacular.utils import extend_schema
except ModuleNotFoundError as exc:
    if exc.name != "drf_spectacular":
        raise

    def extend_schema(**kwargs):
        return lambda method: method

from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from apps.api.common.throttles import AlimtalkEndpointThrottle
from apps.core.permissions import TenantResolved
from apps.core.services import owner_recovery


class OwnerProofThrottle(SimpleRateThrottle):
    scope = "owner_proof"
    rate = "30/hour"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class OwnerRecoveryInfoThrottle(OwnerProofThrottle):
    scope = "owner_recovery_info"
    rate = "60/minute"


class RecoveryFields(serializers.Serializer):
    mode = serializers.ChoiceField(choices=("username", "password"))

    def to_internal_value(self, data):
        if not isinstance(data, Mapping) or any(
            key not in self.fields or not isinstance(value, str) for key, value in data.items()
        ):
            raise serializers.ValidationError({"detail": "입력값을 확인해 주세요."})
        return super().to_internal_value(data)


class OwnerCodeRequestSerializer(RecoveryFields):
    name = serializers.CharField(max_length=50)
    phone = serializers.RegexField(r"\A010[0-9]{8}\Z")


class OwnerCodeVerificationSerializer(RecoveryFields):
    challenge = serializers.UUIDField()
    code = serializers.RegexField(r"\A[0-9]{8}\Z")
    password = serializers.CharField(required=False, write_only=True, trim_whitespace=False,
                                     min_length=10, max_length=128)

    def validate(self, attrs):
        if attrs["mode"] == "password":
            if not attrs.get("password", "").strip():
                raise serializers.ValidationError({"password": "새 비밀번호를 입력해 주세요."})
        elif "password" in attrs:
            raise serializers.ValidationError({"detail": "복구 항목을 확인해 주세요."})
        return attrs


class OwnerRecoveryAvailabilitySerializer(serializers.Serializer):
    available = serializers.BooleanField()


class OwnerRecoveryChallengeSerializer(serializers.Serializer):
    challenge = serializers.UUIDField()


class RecoveredOwnerSerializer(serializers.Serializer):
    username = serializers.CharField()


class OwnerRecoveryView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny, TenantResolved]
    throttle_classes = [AlimtalkEndpointThrottle]

    def get_throttles(self):
        return super().get_throttles() if self.request.method == "POST" else [OwnerRecoveryInfoThrottle()]

    @extend_schema(responses=OwnerRecoveryAvailabilitySerializer)
    def get(self, request):
        return Response({"available": owner_recovery.recovery_ready(request.tenant)},
                        headers={"Cache-Control": "no-store"})

    @extend_schema(request=OwnerCodeRequestSerializer, responses=OwnerRecoveryChallengeSerializer)
    @sensitive_variables()
    def post(self, request):
        fields = OwnerCodeRequestSerializer(data=request.data)
        fields.is_valid(raise_exception=True)
        challenge = owner_recovery.start(request.tenant, **fields.validated_data)
        return Response({"challenge": str(challenge)}, headers={"Cache-Control": "no-store"})


class OwnerRecoveryConfirmView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny, TenantResolved]
    throttle_classes = [OwnerProofThrottle]

    @extend_schema(request=OwnerCodeVerificationSerializer, responses=RecoveredOwnerSerializer)
    @sensitive_variables()
    def post(self, request):
        fields = OwnerCodeVerificationSerializer(data=request.data)
        fields.is_valid(raise_exception=True)
        username = owner_recovery.finish(request.tenant, **fields.validated_data)
        if not username:
            return Response({"detail": "인증번호를 확인해 주세요. 만료됐다면 새 번호를 받아 주세요."},
                            status=400, headers={"Cache-Control": "no-store"})
        return Response({"username": username}, headers={"Cache-Control": "no-store"})
