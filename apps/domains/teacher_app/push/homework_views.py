"""Teacher control of one future device reminder per homework."""

from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndStaff
from apps.support.messaging.assignment_not_submitted_dependencies import missing_homework_target

from .models import HomeworkPush


class HomeworkPushChangeSerializer(serializers.Serializer):
    send_at = serializers.DateTimeField(allow_null=True)
    expected_id = serializers.IntegerField(allow_null=True, min_value=1)
    expected_state = serializers.ChoiceField(choices=["none", *HomeworkPush.State.values])


class HomeworkPushStatusSerializer(serializers.Serializer):
    id = serializers.IntegerField(allow_null=True)
    state = serializers.CharField()
    send_at = serializers.DateTimeField(allow_null=True)
    accepted = serializers.IntegerField()
    failed = serializers.IntegerField()


def status_response(reminder):
    counts = {} if reminder is None else dict(
        reminder.deliveries.values("state").annotate(total=Count("pk")).values_list("state", "total")
    )
    return Response({
        "id": reminder.pk if reminder else None,
        "state": reminder.state if reminder else "none",
        "send_at": reminder.send_at if reminder else None,
        "accepted": counts.get("accepted", 0),
        "failed": counts.get("failed", 0),
    })


class HomeworkPushView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    def _latest(self, request, homework_id, *, lock=False):
        homework = missing_homework_target(request.tenant, homework_id, lock=lock)
        if not homework:
            raise NotFound()
        reminders = HomeworkPush.objects.filter(tenant=request.tenant, homework=homework)
        if lock:
            reminders = reminders.select_for_update()
        return reminders.order_by("-pk").first()

    @extend_schema(responses=HomeworkPushStatusSerializer)
    def get(self, request, homework_id: int):
        return status_response(self._latest(request, homework_id))

    @extend_schema(request=HomeworkPushChangeSerializer, responses=HomeworkPushStatusSerializer)
    @transaction.atomic
    def put(self, request, homework_id: int):
        serializer = HomeworkPushChangeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        send_at = data["send_at"]
        current = self._latest(request, homework_id, lock=True)
        state = HomeworkPush.State
        if current and current.send_at == send_at and current.state != state.CANCELLED:
            return status_response(current)
        if (
            (current.pk if current else None) != data["expected_id"]
            or (current.state if current else "none") != data["expected_state"]
        ):
            return Response({"detail": "예약이 바뀌었어요. 다시 확인해 주세요."}, status=409)
        if current and current.state == state.RUNNING:
            return Response({"detail": "이미 발송을 시작했어요."}, status=409)
        if send_at is None:
            if current and current.state == state.SCHEDULED:
                current.state = state.CANCELLED
                current.save(update_fields=["state", "updated_at"])
            return status_response(current)
        if not settings.STUDENT_VAPID_PRIVATE_KEY or not settings.STUDENT_VAPID_PUBLIC_KEY:
            return Response({"detail": "기기 알림을 아직 사용할 수 없어요."}, status=503)
        if send_at <= timezone.now():
            return Response({"detail": "현재보다 늦은 시각을 선택해 주세요."}, status=400)
        if HomeworkPush.objects.filter(tenant=request.tenant, homework_id=homework_id, send_at=send_at).exclude(
            state=state.CANCELLED,
        ).exists():
            return Response({"detail": "이미 처리한 시간이에요. 다른 시각을 선택해 주세요."}, status=409)
        if current and current.state == state.SCHEDULED:
            current.state = state.CANCELLED
            current.save(update_fields=["state", "updated_at"])
        reminder = HomeworkPush.objects.create(
            tenant=request.tenant, homework_id=homework_id, teacher=request.user, send_at=send_at,
        )
        return status_response(reminder)
