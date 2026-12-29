# PATH: apps/domains/homework_results/serializers/homework_score.py

from __future__ import annotations

from math import isfinite
from typing import Optional

from rest_framework import serializers

from apps.domains.homework_results.models import HomeworkScore


class _ScoreNumberField(serializers.FloatField):
    def to_internal_value(self, data):
        if isinstance(data, bool):
            self.fail("invalid")
        value = super().to_internal_value(data)
        if not isfinite(value):
            self.fail("invalid")
        return value


class _StatusField(serializers.CharField):
    """
    PATCH /homework/scores/{id}/ 에서 status 입력 계약(write-only).
    - 미제출 저장: "NOT_SUBMITTED"
    - 미제출 해제: status=null 또는 status를 생략하고 숫자 점수 입력(0점 포함)
    """

    def to_internal_value(self, data):
        if data is None:
            return None
        s = str(data).strip()
        return s or None


class HomeworkScoreSerializer(serializers.ModelSerializer):
    enrollment_id = serializers.IntegerField(read_only=True)
    updated_by_user_id = serializers.IntegerField(read_only=True)
    score = _ScoreNumberField(allow_null=True, required=False, min_value=0)
    max_score = _ScoreNumberField(allow_null=True, required=False, min_value=0)

    # write-only convenience field (DB 컬럼 추가 아님)
    status = _StatusField(required=False, allow_null=True, allow_blank=True, write_only=True)

    class Meta:
        model = HomeworkScore
        fields = [
            "id",
            "enrollment_id",
            "session",
            "homework",
            "score",
            "max_score",
            "teacher_approved",
            "passed",
            "clinic_required",
            "is_locked",
            "lock_reason",
            "updated_by_user_id",
            "meta",
            "created_at",
            "updated_at",
            # input-only
            "status",
        ]
        read_only_fields = [
            "id",
            "enrollment_id",
            "session",
            "homework",
            "passed",
            "clinic_required",
            "is_locked",
            "lock_reason",
            "updated_by_user_id",
            "meta",
            "created_at",
            "updated_at",
        ]

    def validate_status(self, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if value == HomeworkScore.MetaStatus.NOT_SUBMITTED:
            return value
        raise serializers.ValidationError(
            "status must be NOT_SUBMITTED or null/empty",
            code="INVALID",
        )


class HomeworkQuickPatchSerializer(serializers.Serializer):
    """
    Quick Patch (LOCKED SPEC)

    지원 입력:
    - percent: score=85, max_score 생략 (None)
    - raw/max: score=18, max_score=20
    - 미제출: meta_status="NOT_SUBMITTED", score=null
    - 영상 보강: meta_status="VIDEO_MAKEUP", score=null, max_score=null
    """

    homework_id = serializers.IntegerField()
    enrollment_id = serializers.IntegerField()
    session_id = serializers.IntegerField(required=False)

    score = _ScoreNumberField(allow_null=True, required=False, min_value=0)
    max_score = _ScoreNumberField(required=False, allow_null=True, min_value=0)

    meta_status = serializers.ChoiceField(
        choices=[HomeworkScore.MetaStatus.NOT_SUBMITTED, HomeworkScore.MetaStatus.VIDEO_MAKEUP],
        allow_null=True,
        required=False,
    )
    expected_updated_at = serializers.DateTimeField(
        allow_null=True,
        required=False,
    )

    def validate(self, attrs):
        score = attrs.get("score")
        max_score = attrs.get("max_score")
        if attrs.get("meta_status") == HomeworkScore.MetaStatus.VIDEO_MAKEUP and (
            score is not None or max_score is not None
        ):
            raise serializers.ValidationError(
                {"score": "영상 보강은 점수 없이 검사 보류로 기록해 주세요."}
            )
        if score is not None and max_score is not None and max_score > 0:
            if score > max_score:
                raise serializers.ValidationError(
                    {"score": f"점수({score})가 만점({max_score})을 초과할 수 없습니다."},
                    code="SCORE_EXCEEDS_MAX",
                )
        if score is not None and score < 0:
            raise serializers.ValidationError(
                {"score": "점수는 0 이상이어야 합니다."},
                code="NEGATIVE_SCORE",
            )
        if max_score is not None and max_score < 0:
            raise serializers.ValidationError(
                {"max_score": "만점은 0 이상이어야 합니다."},
                code="NEGATIVE_MAX_SCORE",
            )
        return attrs
