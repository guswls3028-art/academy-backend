from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import TenantResolvedAndStaff
from ..services.booking_prompt import change, preview


class PromptSelection(serializers.Serializer):
    id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    version = serializers.RegexField(r"\A[0-9a-f]{64}\Z")


class PromptItem(PromptSelection):
    student_id = serializers.IntegerField()
    name = serializers.CharField()
    lecture = serializers.CharField()
    requested = serializers.BooleanField()


class PromptPreview(serializers.Serializer):
    items = PromptItem(many=True)


class PromptWrite(serializers.Serializer):
    active = serializers.BooleanField()
    selections = PromptSelection(many=True, allow_empty=False, max_length=500)


class PromptResult(serializers.Serializer):
    applied = serializers.IntegerField()
    unchanged = serializers.IntegerField()
    skipped = serializers.IntegerField()


class BookingPromptView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(responses=PromptPreview)
    def get(self, request, session_id):
        return Response(preview(request.tenant, session_id))

    @extend_schema(request=PromptWrite, responses=PromptResult)
    def put(self, request, session_id):
        form = PromptWrite(data=request.data)
        form.is_valid(raise_exception=True)
        return Response(change(request.tenant, session_id, actor=request.user, **form.validated_data))
