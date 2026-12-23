"""Teacher control of one future device reminder per activity or report period."""

from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndStaff
from apps.api.common.query_params import parse_query_bool
from apps.support.results.school_reports import SchoolReportTermSerializer
from apps.support.teacher_app.reminder_targets import exam_ready, reminder_candidates, resolve_target, validate_time

from .models import StudentReminder, StudentReminderSelection


class StudentReminderChangeSerializer(serializers.Serializer):
    send_at = serializers.DateTimeField(allow_null=True)
    expected_id = serializers.IntegerField(allow_null=True, min_value=1)
    expected_state = serializers.ChoiceField(choices=["none", *StudentReminder.State.values])


class StudentReminderSelectionSerializer(StudentReminderChangeSerializer):
    selected_student_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=2**63 - 1),
        allow_null=True, allow_empty=False, max_length=500,
    )

    def validate_selected_student_ids(self, value):
        if value is not None and len(set(value)) != len(value):
            raise serializers.ValidationError("한 학생을 두 번 선택할 수 없습니다.")
        return sorted(value) if value is not None else None


class ReminderCandidateSerializer(serializers.Serializer):
    student_id = serializers.IntegerField()
    student_name = serializers.CharField()
    school = serializers.CharField(required=False, allow_null=True)
    grade = serializers.IntegerField(required=False, allow_null=True)


class StudentReminderStatusSerializer(serializers.Serializer):
    id = serializers.IntegerField(allow_null=True)
    state = serializers.CharField()
    send_at = serializers.DateTimeField(allow_null=True)
    accepted = serializers.IntegerField()
    failed = serializers.IntegerField()
    selected_student_ids = serializers.ListField(child=serializers.IntegerField(), allow_null=True)
    selected_count = serializers.IntegerField(allow_null=True)
    candidates = ReminderCandidateSerializer(many=True, required=False)
    exam_ready = serializers.BooleanField(required=False)


def _selected_ids(reminder):
    if not reminder or reminder.selected_count is None:
        return None
    if reminder.public_state not in (StudentReminder.State.SCHEDULED, StudentReminder.State.RUNNING):
        return []
    return list(reminder.selection.filter(
        student__tenant_id=reminder.tenant_id, student__deleted_at__isnull=True,
    ).order_by("student_id").values_list("student_id", flat=True))


def status_response(reminder, **extra):
    counts = {} if reminder is None else dict(
        reminder.deliveries.values("state").annotate(total=Count("pk")).values_list("state", "total")
    )
    return Response({
        "id": reminder.pk if reminder else None,
        "state": reminder.public_state if reminder else "none",
        "send_at": reminder.send_at if reminder else None,
        "accepted": counts.get("accepted", 0),
        "failed": counts.get("failed", 0),
        "selected_count": reminder.selected_count if reminder else None,
        "selected_student_ids": _selected_ids(reminder),
        **extra,
    })


def _cancel(reminder):
    reminder.state = StudentReminder.State.CANCELLED
    reminder.save(update_fields=["state", "updated_at"])
    if reminder.selected_count is not None:
        reminder.selection.all().delete()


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

    @extend_schema(parameters=[OpenApiParameter("preview", bool)], responses=StudentReminderStatusSerializer)
    def get(self, request, **kwargs):
        current, _, target = self._latest(request)
        if parse_query_bool(request.query_params, "preview"):
            return status_response(
                current,
                candidates=reminder_candidates(request.tenant, self.kind, target),
                **({"exam_ready": exam_ready(target)} if self.kind == "exam" else {}),
            )
        return status_response(current)

    @extend_schema(request=StudentReminderChangeSerializer, responses=StudentReminderStatusSerializer)
    @transaction.atomic
    def put(self, request, **kwargs):
        if isinstance(request.data, dict) and "selected_student_ids" in request.data:
            raise serializers.ValidationError({"detail": "미제출 명단을 새로 조회한 후 선택 예약을 사용해 주세요."})
        serializer = StudentReminderChangeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return self._save(request, serializer.validated_data)

    def _save(self, request, data):
        send_at = data["send_at"]
        current, scope, target = self._latest(request, lock=True)
        state = StudentReminder.State
        selection = data.get("selected_student_ids")
        if current and current.send_at == send_at and current.state != state.CANCELLED:
            if "selected_student_ids" not in data or selection == _selected_ids(current):
                return status_response(current)
        if (
            (current.pk if current else None) != data["expected_id"]
            or (current.public_state if current else "none") != data["expected_state"]
        ):
            return Response({"detail": "예약이 바뀌었어요. 다시 확인해 주세요."}, status=409)
        if current and current.public_state == state.RUNNING:
            return Response({"detail": "이미 발송을 시작했어요."}, status=409)
        if send_at is None:
            if current and current.public_state == state.SCHEDULED:
                _cancel(current)
            return status_response(current)
        replacing = current and current.public_state == state.SCHEDULED
        if replacing and current.selected_count is not None and "selected_student_ids" not in data:
            return Response({"detail": "선택한 학생을 다시 확인한 뒤 변경해 주세요."}, status=409)
        if not settings.STUDENT_VAPID_PRIVATE_KEY or not settings.STUDENT_VAPID_PUBLIC_KEY:
            return Response({"detail": "기기 알림을 아직 사용할 수 없어요."}, status=503)
        if send_at <= timezone.now():
            return Response({"detail": "현재보다 늦은 시각을 선택해 주세요."}, status=400)
        validate_time(self.kind, target, send_at)
        previous = StudentReminder.objects.filter(**scope, send_at=send_at).exclude(state=state.CANCELLED)
        if replacing:
            previous = previous.exclude(pk=current.pk)
        if previous.exists():
            return Response({"detail": "이미 처리한 시간이에요. 다른 시각을 선택해 주세요."}, status=409)
        if selection is not None:
            candidates = reminder_candidates(request.tenant, self.kind, target, student_ids=selection, lock=True)
            if {row["student_id"] for row in candidates} != set(selection):
                return Response({"detail": "미제출 대상이 바뀌었습니다. 명단을 새로 확인해 주세요."}, status=409)
        if replacing:
            _cancel(current)
        reminder = StudentReminder.objects.create(
            **scope, teacher=request.user, send_at=send_at,
            selected_count=len(selection) if selection is not None else None,
            state=state.RUNNING if selection is not None else state.SCHEDULED,
        )
        if selection is not None:
            StudentReminderSelection.objects.bulk_create([
                StudentReminderSelection(reminder=reminder, student_id=student_id) for student_id in selection
            ])
        return status_response(reminder)


class StudentReminderSelectionView(StudentReminderView):
    # Old deployments return 404 for this path instead of ignoring a new
    # request field and scheduling an unrestricted reminder.
    http_method_names = ["put", "options"]

    @extend_schema(request=StudentReminderSelectionSerializer, responses=StudentReminderStatusSerializer)
    @transaction.atomic
    def put(self, request, **kwargs):
        serializer = StudentReminderSelectionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return self._save(request, serializer.validated_data)


@extend_schema_view(
    get=extend_schema(parameters=[SchoolReportTermSerializer]),
    put=extend_schema(parameters=[SchoolReportTermSerializer]),
)
class SchoolReportReminderView(StudentReminderView):
    kind = "school-report"
