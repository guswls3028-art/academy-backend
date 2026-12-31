"""Staff-only, read-only lesson drilldown. Does not start a score edit session."""
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndStaff
from apps.domains.results.services.session_work_roster import session_work_roster
from apps.support.results.session_scores_dependencies import Session


class SessionWorkMarkSerializer(serializers.Serializer):
    enrollment_id = serializers.IntegerField()
    student_name = serializers.CharField()
    attendance_id = serializers.IntegerField()


class SessionWorkGradeSerializer(serializers.Serializer):
    enrollment_id = serializers.IntegerField()
    student_name = serializers.CharField()
    exam_id = serializers.IntegerField()
    exam_title = serializers.CharField()
    submission_id = serializers.IntegerField(required=False)
    reason = serializers.ChoiceField(choices=(
        "subjective_pending", "objective_pending", "manual_review_required", "unknown",
    ))


class SessionWorkRosterSerializer(serializers.Serializer):
    lecture_id = serializers.IntegerField()
    session_id = serializers.IntegerField()
    schedule_id = serializers.IntegerField(allow_null=True)
    unset = SessionWorkMarkSerializer(many=True)
    grading = SessionWorkGradeSerializer(many=True)


class SessionWorkRosterView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(
        parameters=[OpenApiParameter(
            "schedule", type=int, location=OpenApiParameter.QUERY,
            description="Omit for all, use 0 for unassigned, or supply a schedule ID from this session.",
        )],
        responses=SessionWorkRosterSerializer,
    )
    def get(self, request, session_id: int):
        if not 0 < session_id < 2**63:
            raise NotFound()
        if len(request.query_params.getlist("schedule")) > 1:
            raise ValidationError({"schedule": "수업일을 하나만 선택해 주세요."})
        session = get_object_or_404(
            Session, pk=session_id, lecture__tenant=request.tenant, lecture__is_active=True,
        )
        data = session_work_roster(
            tenant=request.tenant, session=session, schedule=request.query_params.get("schedule"),
        )
        return Response(data, headers={"Cache-Control": "private, no-store"})
