"""Student-initiated subscriptions, separate from staff and platform endpoints."""

from base64 import b64decode
from binascii import Error

from django.conf import settings
from django.db import IntegrityError, transaction
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.services.jsw_academy import jsw_enabled
from apps.core.services.tenant_access import get_authorized_tenant_role
from apps.support.student_app.permission_dependencies import student_for_tenant_user

from .models import ChatPushDevice, PushSubscription, StudentPushDevice
from .serializers import PushSubscribeSerializer, PushUnsubscribeSerializer


class StudentDeviceSerializer(PushSubscribeSerializer):
    def validate(self, attrs):
        from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, EllipticCurvePublicKey

        def decode(value):
            return b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)

        try:
            public = decode(attrs["p256dh_key"])
            if len(public) != 65 or len(decode(attrs["auth_key"])) != 16:
                raise ValueError
            EllipticCurvePublicKey.from_encoded_point(SECP256R1(), public)
        except (Error, ValueError):
            raise serializers.ValidationError("이 기기의 알림 정보를 다시 확인해 주세요.")
        return attrs


class StudentDeviceStatusSerializer(serializers.Serializer):
    subscribed = serializers.BooleanField()


class StudentPushKeySerializer(serializers.Serializer):
    public_key = serializers.CharField()


CHAT_PARAMETERS = [
    OpenApiParameter("chat", str, enum=["1"], required=False,
                     description="정성원영어 학생·학부모 본인의 메시지 알림 기기 설정"),
]


class StudentPushView(APIView):
    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if getattr(request, "student_support_session_id", None):
            raise PermissionDenied()
        role = get_authorized_tenant_role(request.user, getattr(request, "tenant", None))
        self.chat = request.query_params.get("chat") == "1"
        if self.chat and not jsw_enabled(request.tenant):
            raise PermissionDenied()
        if role == "parent" and self.chat:
            from apps.support.community.review_chat_access import linked_parent

            if not linked_parent(request.tenant, request.user):
                raise PermissionDenied()
            self.student = None
            return
        if role != "student":
            raise PermissionDenied()
        self.student = student_for_tenant_user(request.tenant, request.user)
        if not self.student:
            raise PermissionDenied()

    def device(self, request):
        serializer = PushUnsubscribeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if self.student is None:
            return ChatPushDevice.objects.filter(
                tenant=request.tenant, user=request.user, learning_device=None,
                endpoint=serializer.validated_data["endpoint"],
            )
        return StudentPushDevice.objects.filter(
            tenant=request.tenant, user=request.user, student=self.student,
            endpoint=serializer.validated_data["endpoint"],
        )


class StudentPushKeyView(StudentPushView):
    @extend_schema(parameters=CHAT_PARAMETERS, responses=StudentPushKeySerializer)
    def get(self, request):
        if not settings.STUDENT_VAPID_PRIVATE_KEY or not settings.STUDENT_VAPID_PUBLIC_KEY:
            return Response({"detail": "현재 기기 알림을 설정할 수 없어요."}, status=503)
        return Response({"public_key": settings.STUDENT_VAPID_PUBLIC_KEY})


class StudentPushStatusView(StudentPushView):
    @extend_schema(parameters=CHAT_PARAMETERS, request=PushUnsubscribeSerializer, responses=StudentDeviceStatusSerializer)
    def post(self, request):
        devices = self.device(request)
        if self.chat:
            if not settings.STUDENT_VAPID_PRIVATE_KEY or not settings.STUDENT_VAPID_PUBLIC_KEY:
                return Response({"detail": "현재 기기 알림을 설정할 수 없어요."}, status=503)
            if self.student:
                devices = devices.filter(chatpushdevice__user=request.user, chatpushdevice__tenant=request.tenant)
        return Response({"subscribed": devices.exists()})


class StudentPushSubscribeView(StudentPushView):
    @extend_schema(parameters=CHAT_PARAMETERS, request=StudentDeviceSerializer, responses=StudentDeviceStatusSerializer)
    def post(self, request):
        data = StudentDeviceSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        if not settings.STUDENT_VAPID_PRIVATE_KEY or not settings.STUDENT_VAPID_PUBLIC_KEY:
            return Response({"detail": "현재 기기 알림을 설정할 수 없어요."}, status=503)
        attrs = data.validated_data
        if PushSubscription.objects.filter(endpoint=attrs["endpoint"]).exists():
            return Response({"detail": "이 기기에서 알림을 다시 등록해 주세요."}, status=409)
        try:
            with transaction.atomic():
                keys = {"auth_key": attrs["auth_key"], "p256dh_key": attrs["p256dh_key"]}
                owner = dict(tenant=request.tenant, user=request.user, endpoint=attrs["endpoint"])
                if self.student:
                    if ChatPushDevice.objects.filter(endpoint=attrs["endpoint"], learning_device=None).exists():
                        raise IntegrityError()
                    device, _ = StudentPushDevice.objects.update_or_create(
                        **owner, student=self.student, defaults=keys,
                    )
                    if self.chat:
                        ChatPushDevice.objects.get_or_create(**owner, learning_device=device)
                else:
                    if StudentPushDevice.objects.filter(endpoint=attrs["endpoint"]).exists():
                        raise IntegrityError()
                    ChatPushDevice.objects.update_or_create(**owner, learning_device=None, defaults=keys)
        except IntegrityError:
            return Response({"detail": "이 기기에서 알림을 다시 등록해 주세요."}, status=409)
        return Response({"subscribed": True})


class StudentPushUnsubscribeView(StudentPushView):
    @extend_schema(parameters=CHAT_PARAMETERS, request=PushUnsubscribeSerializer, responses=StudentDeviceStatusSerializer)
    def post(self, request):
        self.device(request).delete()
        return Response({"subscribed": False})
