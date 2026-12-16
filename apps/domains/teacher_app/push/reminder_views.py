"""Teacher control of one future device reminder per activity or report period."""

from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndStaff
from apps.support.results.school_reports import SchoolReportTermSerializer
from apps.support.teacher_app.reminder_targets import resolve_target, validate_time

from .models import StudentReminder


class StudentReminderChangeSerializer(serializers.Serializer):
    send_at = serializers.DateTimeField(allow_null=True)
    expected_id = serializers.IntegerField(allow_null=True, min_value=1)
    expected_state = serializers.ChoiceField(choices=["none", *StudentReminder.State.values])


class StudentReminderStatusSerializer(serializers.Serializer):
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


class StudentReminderView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    kind = ""

    def _latest(self, request, *, lock=False):
        key, target = resolve_target(
            request.tenant, self.kind, self.kwargs.get("target_id"), request.query_params, lock=lock,
        )
        scope = {"tenant": request.tenant, "kind": self.kind, "target_key": key}
        reminders = StudentReminder.objects.filter(**scope)
        if lock:
            reminders = reminders.select_for_update()
        return reminders.order_by("-pk").first(), scope, target

    @extend_schema(responses=StudentReminderStatusSerializer)
    def get(self, request, **kwargs):
        current, _, _ = self._latest(request)
        return status_response(current)

    @extend_schema(request=StudentReminderChangeSerializer, responses=StudentReminderStatusSerializer)
    @transaction.atomic
    def put(self, request, **kwargs):
        serializer = StudentReminderChangeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        send_at = data["send_at"]
        current, scope, target = self._latest(request, lock=True)
        state = StudentReminder.State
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
        validate_time(self.kind, target, send_at)
        if StudentReminder.objects.filter(**scope, send_at=send_at).exclude(
            state=state.CANCELLED,
        ).exists():
            return Response({"detail": "이미 처리한 시간이에요. 다른 시각을 선택해 주세요."}, status=409)
        if current and current.state == state.SCHEDULED:
            current.state = state.CANCELLED
            current.save(update_fields=["state", "updated_at"])
        reminder = StudentReminder.objects.create(
            **scope, teacher=request.user, send_at=send_at,
        )
        return status_response(reminder)


@extend_schema_view(
    get=extend_schema(parameters=[SchoolReportTermSerializer]),
    put=extend_schema(parameters=[SchoolReportTermSerializer]),
)
class SchoolReportReminderView(StudentReminderView):
    kind = "school-report"
