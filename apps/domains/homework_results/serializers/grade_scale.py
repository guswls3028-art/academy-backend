from rest_framework import serializers

from apps.support.homework_results.grade_scale import (
    HomeworkGradeBandSerializer,
    normalize_grade_scale,
)


class HomeworkGradeScaleSerializer(serializers.Serializer):
    version = serializers.CharField()
    scale = HomeworkGradeBandSerializer(many=True, allow_null=True)


class HomeworkGradeScaleDraftSerializer(serializers.Serializer):
    expected_version = serializers.CharField(max_length=64)
    scale = HomeworkGradeBandSerializer(many=True, allow_null=True, min_length=2, max_length=10)

    def validate_scale(self, value):
        # Reject booleans, numeric strings and unknown keys before DRF coercion.
        try:
            return normalize_grade_scale(self.initial_data["scale"])
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc


class HomeworkGradeScaleApplySerializer(HomeworkGradeScaleDraftSerializer):
    preview_version = serializers.CharField(max_length=64)


class HomeworkGradeScaleExampleSerializer(serializers.Serializer):
    score = serializers.FloatField()
    max_score = serializers.FloatField()
    before = serializers.CharField(allow_null=True)
    after = serializers.CharField(allow_null=True)


class HomeworkGradeScalePreviewSerializer(serializers.Serializer):
    graded_count = serializers.IntegerField()
    changed_count = serializers.IntegerField()
    examples = HomeworkGradeScaleExampleSerializer(many=True)
    preview_version = serializers.CharField()
