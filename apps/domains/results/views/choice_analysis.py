import json
from decimal import Decimal
from math import isfinite

from django.db import transaction
from django.utils.crypto import constant_time_compare, salted_hmac
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from academy.adapters.db.django.repositories_exams import regular_active_exam_for_tenant
from apps.api.common.query_params import parse_query_int
from apps.core.permissions import TenantResolvedAndMember
from apps.domains.results.models import ExamChoicePublication
from apps.domains.results.permissions import IsTeacherOrAdmin
from apps.domains.results.services.choice_analysis import choice_items, choice_publication
from apps.support.results.grading_dependencies import lock_exam_and_score_edit_scope_for_grading


class ExamGradeBoundarySerializer(serializers.Serializer):
    min_score = serializers.FloatField(min_value=0)
    label = serializers.RegexField(r"\A(?:[가-힣ㄱ-ㅎㅏ-ㅣA-Za-z0-9 +−-]{1,12}|[★☆⭐]{1,10})\Z")

    def to_internal_value(self, data):
        if (
            not isinstance(data, dict) or type(data.get("min_score")) not in (int, float)
            or not isinstance(data.get("label"), str)
        ):
            raise ValidationError("등급 기준에 점수와 표시명을 입력해 주세요.")
        return super().to_internal_value(data)

    def validate_min_score(self, value):
        if not isfinite(value) or Decimal(str(value)).as_tuple().exponent < -2:
            raise ValidationError("기준 점수는 소수 둘째 자리까지 입력해 주세요.")
        return value


class ExamChoiceAnalysisUpdateSerializer(serializers.Serializer):
    published = serializers.BooleanField()
    grade_boundaries = ExamGradeBoundarySerializer(many=True, max_length=10, required=False)
    expected_version = serializers.CharField(max_length=64)

    def validate(self, attrs):
        if type(self.initial_data.get("published")) is not bool:
            raise ValidationError({"published": "공개 여부를 확인해 주세요."})
        if attrs["published"] and "grade_boundaries" not in attrs:
            raise ValidationError({"grade_boundaries": "공개할 등급 기준을 확인해 주세요."})
        return attrs

    def validate_grade_boundaries(self, rows):
        if rows:
            if len(rows) < 2 or rows[-1]["min_score"] != 0:
                raise ValidationError("2~10단계를 입력하고 마지막 기준을 0점으로 설정해 주세요.")
            if any(a["min_score"] <= b["min_score"] for a, b in zip(rows, rows[1:])):
                raise ValidationError("기준 점수는 높은 순서로 중복 없이 입력해 주세요.")
            if len({row["label"] for row in rows}) != len(rows):
                raise ValidationError("표시명은 서로 달라야 합니다.")
        return rows


class ChoiceDistributionSerializer(serializers.Serializer):
    question_id = serializers.IntegerField()
    question_number = serializers.IntegerField()
    respondents = serializers.IntegerField()
    marks = serializers.ListField(child=serializers.IntegerField(), min_length=5, max_length=5)
    blank = serializers.IntegerField()
    multiple = serializers.IntegerField()
    other = serializers.IntegerField()


class ExamChoiceAnalysisSerializer(serializers.Serializer):
    lecture_id = serializers.IntegerField()
    max_score = serializers.FloatField()
    published = serializers.BooleanField()
    needs_review = serializers.BooleanField()
    version = serializers.CharField()
    grade_boundaries = ExamGradeBoundarySerializer(many=True)
    items = ChoiceDistributionSerializer(many=True)


def _settings(tenant, exam, lecture_id, publication):
    data = {
        "lecture_id": lecture_id,
        "max_score": exam.max_score,
        "published": bool(publication and publication.published),
        "needs_review": bool(publication and publication.reviewed_max_score != exam.max_score),
        "grade_boundaries": publication.grade_boundaries if publication else [],
    }
    data["version"] = salted_hmac(
        "exam.choice_analysis",
        json.dumps([
            tenant.pk, exam.pk, exam.updated_at.isoformat(), data,
            publication.updated_at.isoformat() if publication else None,
        ], sort_keys=True),
        algorithm="sha256",
    ).hexdigest()
    return data


_PARAMETERS = [OpenApiParameter(name="lecture_id", type=int, required=True)]


@extend_schema_view(
    get=extend_schema(parameters=_PARAMETERS, responses=ExamChoiceAnalysisSerializer),
    put=extend_schema(parameters=_PARAMETERS, request=ExamChoiceAnalysisUpdateSerializer,
                      responses=ExamChoiceAnalysisSerializer),
)
class ExamChoiceAnalysisView(APIView):
    permission_classes = [IsAuthenticated, TenantResolvedAndMember, IsTeacherOrAdmin]

    @staticmethod
    def _scope(request, exam_id):
        lecture_id = parse_query_int(request.query_params, "lecture_id", min_value=1)
        if not lecture_id:
            raise ValidationError({"lecture_id": "강의를 선택해 주세요."})
        exam = regular_active_exam_for_tenant(exam_id, request.tenant)
        if exam is None or not exam.sessions.filter(
            lecture_id=lecture_id, lecture__tenant=request.tenant, lecture__is_system=False,
        ).exists():
            raise NotFound("해당 강의에 연결된 시험을 찾지 못했습니다.")
        return exam, lecture_id

    def get(self, request, exam_id):
        exam, lecture_id = self._scope(request, exam_id)
        tenant = request.tenant
        publication = choice_publication(tenant=tenant, exam=exam, lecture_id=lecture_id)
        data = _settings(tenant, exam, lecture_id, publication)
        data["items"] = choice_items(tenant=tenant, exam=exam, lecture_id=lecture_id)
        return Response(data)

    @transaction.atomic
    def put(self, request, exam_id):
        serializer = ExamChoiceAnalysisUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        draft = serializer.validated_data
        tenant = request.tenant
        lock_exam_and_score_edit_scope_for_grading(exam_id=exam_id, tenant_id=tenant.pk)
        exam, lecture_id = self._scope(request, exam_id)
        publication = choice_publication(tenant=tenant, exam=exam, lecture_id=lecture_id)
        settings = _settings(tenant, exam, lecture_id, publication)
        if not constant_time_compare(settings["version"], draft["expected_version"]):
            return Response({"detail": "설정이 변경됐습니다. 새로고침 후 다시 확인해 주세요."}, status=409)
        boundaries = draft.get("grade_boundaries")
        # A teacher must be able to withdraw an old publication after a change
        # in exam maximum, without rewriting their original boundaries.
        withdraw_only = not draft["published"] and (
            boundaries is None or boundaries == settings["grade_boundaries"]
        )
        if withdraw_only:
            if publication and publication.published:
                publication.published = False
                publication.save(update_fields=["published", "updated_at"])
        else:
            if boundaries and boundaries[0]["min_score"] > exam.max_score:
                raise ValidationError({"grade_boundaries": "기준 점수는 현재 만점을 넘을 수 없습니다."})
            ExamChoicePublication.objects.update_or_create(
                exam=exam, lecture_id=lecture_id,
                defaults={
                    "grade_boundaries": boundaries, "published": draft["published"],
                    "reviewed_max_score": exam.max_score,
                },
            )
        return self.get(request, exam_id)
