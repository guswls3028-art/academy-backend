import uuid

from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import OpenApiTypes, extend_schema, extend_schema_view
from rest_framework import serializers
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.domains.attendance.models import ClassAttendanceAlertRule
from apps.support.attendance import class_alerts


class AlertChanged(APIException):
    status_code = 409
    default_detail = "출결 또는 설정이 바뀌었습니다. 최신 내용으로 다시 확인해 주세요."


class RuleInput(serializers.Serializer):
    enabled = serializers.BooleanField()
    default_time = serializers.TimeField(required=False, allow_null=True)
    version = serializers.IntegerField(min_value=0)


@extend_schema_view(
    get=extend_schema(responses=OpenApiTypes.OBJECT),
    put=extend_schema(request=RuleInput, responses=OpenApiTypes.OBJECT),
)
class ClassAlertView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, session_id):
        return Response(
            class_alerts.state(
                class_alerts.authorized_session(request, session_id), request.query_params.get("schedule")
            )
        )

    @transaction.atomic
    def put(self, request, session_id):
        session = class_alerts.authorized_session(request, session_id, lock=True)
        scope = request.query_params.get("schedule")
        class_alerts.cohort(session, scope)
        data = RuleInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        rule, _ = ClassAttendanceAlertRule.objects.get_or_create(lecture=session.lecture)
        start = values.get("default_time") or rule.default_time
        if values["enabled"] and start is None:
            raise ValidationError({"default_time": "기본 수업 시작 시각을 선택해 주세요."})
        changed = (rule.enabled, rule.default_time) != (values["enabled"], start)
        # Re-saving an unchanged rule must not invalidate an authorized colleague's queued alerts.
        if not changed and rule.enabled and rule.actor_id != request.user.pk:
            changed = not class_alerts.can_schedule_alerts(session, rule.actor_id)
        if changed:
            if rule.version != values["version"]:
                raise AlertChanged()
            rule.enabled, rule.default_time = values["enabled"], start
            rule.activated_at, rule.actor, rule.version = timezone.now(), request.user, rule.version + 1
            rule.save()
        return Response(class_alerts.state(session, scope))


class ClassAlertActionView(APIView):
    permission_classes = [IsAuthenticated]
    confirm = False

    @extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self, request, session_id):
        session = class_alerts.authorized_session(request, session_id, lock=self.confirm)
        scope = request.query_params.get("schedule")
        if not self.confirm:
            return Response(class_alerts.manual_preview(session, scope, request.user))
        try:
            key = uuid.UUID(str(request.data.get("token", "")))
        except ValueError:
            raise ValidationError("출결 미리보기를 다시 열어 주세요.")
        token = class_alerts.preview_receipt(session, request.user, key)
        if token.payload.get("scope") != scope:
            raise AlertChanged()
        if token.used_at:
            return Response({"accepted_count": token.payload["accepted_count"]})
        if token.expires_at <= timezone.now():
            raise AlertChanged("미리보기가 만료되었습니다. 출결을 다시 확인해 주세요.")
        groups = class_alerts.prepare(session, scope, manual=True)
        if class_alerts.fingerprint(groups) != token.payload["digest"]:
            raise AlertChanged()
        count = class_alerts.admit(session, groups, request.user.pk, scope)
        token.used_at = timezone.now()
        token.payload = {"accepted_count": count, "scope": scope}
        token.save(update_fields=["payload", "used_at"])
        return Response({"accepted_count": count})
