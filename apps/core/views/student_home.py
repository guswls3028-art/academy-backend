from django.db import transaction
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.models import Program
from apps.core.permissions import TenantResolvedAndStaff
from apps.core.services.student_home import HOME_DEFAULTS, HOME_KEY, HOME_OPTIONS, student_home_settings, valid_home


class StudentHomeChoicesSerializer(serializers.Serializer):
    accent = serializers.ChoiceField(choices=HOME_OPTIONS["accent"])
    font_family = serializers.ChoiceField(choices=HOME_OPTIONS["font_family"])
    text_size = serializers.ChoiceField(choices=HOME_OPTIONS["text_size"])
    shortcuts = serializers.ChoiceField(choices=HOME_OPTIONS["shortcuts"])

    def to_internal_value(self, data):
        if not valid_home(data):
            raise serializers.ValidationError({"settings": "색상, 글꼴, 글자 크기, 바로가기 배치를 목록에서 선택해 주세요."})
        return super().to_internal_value(data)


class StudentHomeSettingsSerializer(serializers.Serializer):
    version = serializers.CharField()
    settings = StudentHomeChoicesSerializer()


class StudentHomeChangeSerializer(serializers.Serializer):
    expected_version = serializers.CharField(max_length=64)
    settings = StudentHomeChoicesSerializer()

    def to_internal_value(self, data):
        if not isinstance(data, dict) or data.keys() != self.fields.keys():
            raise serializers.ValidationError({"detail": "학생 홈 설정과 저장 기준을 확인해 주세요."})
        return super().to_internal_value(data)


class StudentHomeSettingsView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndStaff]

    @extend_schema(responses=StudentHomeSettingsSerializer)
    def get(self, request):
        program = get_object_or_404(Program, tenant=request.tenant, tenant__is_active=True)
        return Response(student_home_settings(program))

    @extend_schema(request=StudentHomeChangeSerializer, responses=StudentHomeSettingsSerializer)
    @transaction.atomic
    def put(self, request):
        change = StudentHomeChangeSerializer(data=request.data)
        change.is_valid(raise_exception=True)
        program = get_object_or_404(
            Program.objects.select_for_update(of=("self",)), tenant=request.tenant, tenant__is_active=True,
        )
        if not isinstance(program.ui_config, dict):
            return Response({"detail": "기존 학원 설정의 형식을 확인해 주세요."}, status=409)
        if change.validated_data["expected_version"] != student_home_settings(program)["version"]:
            return Response({
                "code": "settings_conflict",
                "detail": "다른 교직원이 학생 홈을 변경했습니다. 최신 설정을 확인해 주세요.",
            }, status=409)
        settings = change.validated_data["settings"]
        config = dict(program.ui_config)
        if settings == HOME_DEFAULTS:
            config.pop(HOME_KEY, None)
        else:
            config[HOME_KEY] = settings
        if config != program.ui_config:
            program.ui_config = config
            program.save(update_fields=["ui_config"])
        return Response(student_home_settings(program))
