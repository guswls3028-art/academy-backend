from rest_framework import serializers


class ReviewQuestionType(serializers.Serializer):
    id = serializers.IntegerField(min_value=1)
    label = serializers.CharField(allow_blank=True, trim_whitespace=False, max_length=80)


class ReviewQuestionSetting(ReviewQuestionType):
    number = serializers.IntegerField()
    points = serializers.FloatField()


class ReviewSettingsInput(serializers.Serializer):
    version = serializers.IntegerField(min_value=0)
    enabled = serializers.BooleanField()
    questions = ReviewQuestionType(many=True)


class ReviewSettingsOutput(serializers.Serializer):
    version = serializers.IntegerField()
    enabled = serializers.BooleanField()
    questions = ReviewQuestionSetting(many=True)


class ReviewBenchmark(serializers.Serializer):
    count = serializers.IntegerField(allow_null=True)
    rate = serializers.FloatField(allow_null=True)


class ReviewTrend(serializers.Serializer):
    exam_id = serializers.IntegerField()
    title = serializers.CharField()
    round = serializers.IntegerField()
    score = serializers.FloatField()
    max_score = serializers.FloatField()
    rate = serializers.FloatField()
    school = ReviewBenchmark()

    def get_fields(self):
        return {**super().get_fields(), "class": ReviewBenchmark()}


class ReviewItem(serializers.Serializer):
    number = serializers.IntegerField()
    points = serializers.FloatField()
    label = serializers.CharField(allow_blank=True)
    correct = serializers.BooleanField(allow_null=True)
    school = ReviewBenchmark()

    def get_fields(self):
        return {**super().get_fields(), "class": ReviewBenchmark()}


class ReviewTypeTotals(serializers.Serializer):
    label = serializers.CharField(allow_blank=True)
    correct = serializers.IntegerField()
    attempted = serializers.IntegerField()
    cumulative_correct = serializers.IntegerField()
    cumulative_attempted = serializers.IntegerField()


class ReviewExamReport(serializers.Serializer):
    status = serializers.ChoiceField(choices=["ready", "unconfigured", "unpublished", "ungraded", "ambiguous_session"])
    student_name = serializers.CharField(required=False)
    lecture = serializers.CharField(required=False)
    school = serializers.CharField(required=False, allow_blank=True)
    exam = serializers.CharField(required=False)
    trends = ReviewTrend(many=True, required=False)
    questions = ReviewItem(many=True, required=False)
    types = ReviewTypeTotals(many=True, required=False)
