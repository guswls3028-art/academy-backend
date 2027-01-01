"""Confirm actual administration independently of score edits and representative selection."""
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.domains.results.permissions import IsTeacherOrAdmin
from apps.domains.results.services.exam_sitting import confirm_sitting


class SittingSelectionSerializer(serializers.Serializer):
    session_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), allow_empty=False)
    revision = serializers.RegexField(r"^[0-9a-f]{64}$")
    confirmed = serializers.BooleanField()

    def to_internal_value(self, data):
        if not isinstance(data, dict) or set(data) != set(self.fields) or data.get("confirmed") is not True:
            raise ValidationError({"detail": "실제로 시험을 실시한 차시를 확인해 주세요."})
        ids = data["session_ids"]
        if (not isinstance(ids, list) or not ids or any(type(i) is not int or not 0 < i < 2**63 for i in ids)
                or len(ids) != len(set(ids)) or not isinstance(data["revision"], str)):
            raise ValidationError({"detail": "차시와 응시 내역을 다시 확인해 주세요."})
        return super().to_internal_value(data)


class SittingSessionSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    lecture_title = serializers.CharField()
    section_label = serializers.CharField(allow_null=True)
    title = serializers.CharField(allow_blank=True)
    order = serializers.IntegerField()
    session_type = serializers.CharField()
    date = serializers.DateField(allow_null=True)


class SittingSerializer(serializers.Serializer):
    kind = serializers.CharField()
    sessions = SittingSessionSerializer(many=True)
    choices = SittingSessionSerializer(many=True)
    revision = serializers.CharField(allow_null=True)


class ConfirmedSittingSerializer(serializers.Serializer):
    attempt_id = serializers.IntegerField()
    sitting = SittingSerializer()


class AdminExamSittingView(APIView):
    permission_classes = [IsAuthenticated, IsTeacherOrAdmin]

    @extend_schema(request=SittingSelectionSerializer, responses=ConfirmedSittingSerializer)
    def post(self, request, exam_id, enrollment_id, attempt_id):
        if not all(0 < value < 2**63 for value in (exam_id, enrollment_id, attempt_id)):
            raise NotFound()
        payload = SittingSelectionSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        sitting = confirm_sitting(
            tenant=request.tenant, actor_id=request.user.pk, exam_id=exam_id,
            enrollment_id=enrollment_id, attempt_id=attempt_id,
            session_ids=payload.validated_data["session_ids"], revision=payload.validated_data["revision"],
        )
        return Response({"attempt_id": attempt_id, "sitting": sitting})
