from rest_framework import serializers


class ReviewQuestionType(serializers.Serializer):
    id = serializers.IntegerField(min_value=1)
    label = serializers.CharField(allow_blank=True, trim_whitespace=False, max_length=160)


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
    date = serializers.DateField(allow_null=True)
    question_count = serializers.IntegerField()
    correct = serializers.IntegerField(allow_null=True)
    top30 = serializers.FloatField(allow_null=True)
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
    source = serializers.CharField(allow_blank=True)
    number = serializers.IntegerField()
    points = serializers.FloatField()
    label = serializers.CharField(allow_blank=True)
    correct = serializers.BooleanField(allow_null=True)
    school = ReviewBenchmark()

    def get_fields(self):
        return {**super().get_fields(), "class": ReviewBenchmark()}


class ReviewRound(serializers.Serializer):
    number = serializers.IntegerField()
    complete = serializers.BooleanField()


class ReviewTypeTotals(serializers.Serializer):
    class_wrong_pct = serializers.FloatField(allow_null=True)
    label = serializers.CharField(allow_blank=True)
    correct = serializers.IntegerField()
    attempted = serializers.IntegerField()
    cumulative_correct = serializers.IntegerField()
    cumulative_attempted = serializers.IntegerField()


class ReviewSourceTotals(serializers.Serializer):
    question_type = serializers.CharField()
    attempted = serializers.IntegerField()
    correct = serializers.IntegerField()
    personal_pct = serializers.FloatField()
    class_wrong_pct = serializers.FloatField(allow_null=True)


class ReviewExamReport(serializers.Serializer):
    rounds = ReviewRound(many=True, required=False)
    sources = ReviewSourceTotals(many=True, required=False)
    percentiles = serializers.DictField(child=serializers.FloatField(allow_null=True), required=False)
    leaders = serializers.ListField(child=serializers.FloatField(), required=False)
    cumulative_leaders = serializers.ListField(child=serializers.FloatField(), required=False)
    date = serializers.DateField(required=False, allow_null=True)
    grade = serializers.IntegerField(required=False, allow_null=True)
    status = serializers.ChoiceField(choices=["ready", "unconfigured", "unpublished", "ungraded", "ambiguous_session"])
    student_name = serializers.CharField(required=False)
    lecture = serializers.CharField(required=False)
    school = serializers.CharField(required=False, allow_blank=True)
    exam = serializers.CharField(required=False)
    trends = ReviewTrend(many=True, required=False)
    questions = ReviewItem(many=True, required=False)
    types = ReviewTypeTotals(many=True, required=False)
