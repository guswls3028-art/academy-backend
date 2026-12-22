from rest_framework import serializers
from rest_framework.exceptions import ValidationError


class WeeklyOmrDayInput(serializers.Serializer):
    week = serializers.IntegerField(min_value=1, max_value=52)
    day = serializers.IntegerField(min_value=1, max_value=7)
    first_number = serializers.IntegerField(min_value=1, max_value=9900)
    answer_key = serializers.RegexField(r"\A[1-5]{1,100}\Z", trim_whitespace=False)
    question_types = serializers.ListField(
        child=serializers.CharField(max_length=160, allow_blank=True, trim_whitespace=False),
        required=False, max_length=100,
    )
    threshold = serializers.IntegerField(min_value=0, max_value=100)
    online = serializers.BooleanField()
    revision = serializers.CharField(required=True, allow_null=True)

    def validate(self, data):
        labels = data.get("question_types")
        if labels and len(labels) != len(data["answer_key"]):
            raise ValidationError({"question_types": "문항 수와 같은 개수의 유형을 입력해 주세요."})
        return data


class WeeklyOmrAnswerInput(serializers.Serializer):
    enrollment_id = serializers.IntegerField(min_value=1)
    revision = serializers.CharField()
    choices = serializers.RegexField(r"\A[1-5]{1,100}\Z", required=False, trim_whitespace=False)
    photo_id = serializers.IntegerField(min_value=1, required=False)
    previous_revision = serializers.CharField(required=False)

    def validate(self, data):
        if ("choices" in data) == ("photo_id" in data):
            raise ValidationError("직접 입력한 답이나 제출할 사진 하나를 선택해 주세요.")
        return data


class WeeklyOmrPhotoGrade(serializers.Serializer):
    enrollment_id = serializers.IntegerField(min_value=1)
    revision = serializers.CharField()
    day_revision = serializers.CharField()
    # Only a staff member reviewing the actual photo can record an explicit
    # blank (-) or multiple marks (*). An unfinished review stays empty.
    choices = serializers.RegexField(r"\A[1-5*-]{1,100}\Z", trim_whitespace=False)


class WeeklyOmrDayInfo(serializers.Serializer):
    homework_id = serializers.IntegerField()
    title = serializers.CharField()
    week = serializers.IntegerField()
    day = serializers.IntegerField()
    first_number = serializers.IntegerField()
    count = serializers.IntegerField()
    threshold = serializers.IntegerField()
    online = serializers.BooleanField()
    due_date = serializers.DateField(allow_null=True)
    past_due = serializers.BooleanField()
    revision = serializers.DateTimeField()


class WeeklyOmrStaffDay(WeeklyOmrDayInfo):
    answer_key = serializers.CharField()
    question_types = serializers.ListField(child=serializers.CharField(allow_blank=True))


class WeeklyOmrGrade(serializers.Serializer):
    mode = serializers.ChoiceField(choices=["manual", "photo"])
    photo_id = serializers.IntegerField(allow_null=True)
    choices = serializers.CharField(allow_blank=True)
    correct = serializers.IntegerField(allow_null=True)
    attempt = serializers.IntegerField()
    achieved = serializers.BooleanField(allow_null=True)
    submitted_at = serializers.DateTimeField()
    first_submitted_at = serializers.DateTimeField()
    late = serializers.BooleanField()
    revision = serializers.DateTimeField()


class WeeklyOmrStudentDay(WeeklyOmrDayInfo):
    enrollment_id = serializers.IntegerField()
    session_id = serializers.IntegerField()
    teacher_locked = serializers.BooleanField()
    class_assigned = serializers.IntegerField()
    class_submitted = serializers.IntegerField()
    class_late = serializers.IntegerField()
    lecture = serializers.CharField()
    response = WeeklyOmrGrade(allow_null=True)


class WeeklyOmrRosterRow(serializers.Serializer):
    enrollment_id = serializers.IntegerField()
    student_name = serializers.CharField()
    response = WeeklyOmrGrade(allow_null=True)


class WeeklyOmrStaffState(serializers.Serializer):
    day = WeeklyOmrStaffDay(allow_null=True)
    rows = WeeklyOmrRosterRow(many=True)
    distribution = serializers.ListField(child=serializers.ListField(child=serializers.IntegerField()))


class WeeklyOmrReportDay(serializers.Serializer):
    achieved = serializers.BooleanField(allow_null=True)
    homework_id = serializers.IntegerField()
    day = serializers.IntegerField()
    title = serializers.CharField()
    count = serializers.IntegerField()
    correct = serializers.IntegerField(allow_null=True)
    personal_pct = serializers.FloatField(allow_null=True)
    class_average_pct = serializers.FloatField(allow_null=True)
    class_graded = serializers.IntegerField()


class WeeklyOmrWrongQuestion(serializers.Serializer):
    source = serializers.CharField(allow_blank=True)
    homework_id = serializers.IntegerField()
    day = serializers.IntegerField()
    number = serializers.IntegerField()
    question_type = serializers.CharField(allow_blank=True)


class WeeklyOmrQuestion(WeeklyOmrWrongQuestion):
    correct = serializers.BooleanField()
    class_correct_pct = serializers.FloatField(allow_null=True)


class WeeklyOmrCommentInput(serializers.Serializer):
    enrollment_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    comment_version = serializers.IntegerField(min_value=0, max_value=2**31 - 2)
    comment = serializers.CharField(allow_blank=True, max_length=2000)


class WeeklyOmrTypeResult(serializers.Serializer):
    class_wrong_pct = serializers.FloatField(allow_null=True)
    personal_pct = serializers.FloatField()
    question_type = serializers.CharField(allow_blank=True)
    correct = serializers.IntegerField()
    attempted = serializers.IntegerField()


class WeeklyOmrWeekStatus(serializers.Serializer):
    number = serializers.IntegerField()
    complete = serializers.BooleanField()


class WeeklyOmrReport(serializers.Serializer):
    rounds = WeeklyOmrWeekStatus(many=True)
    student_name = serializers.CharField()
    school = serializers.CharField(allow_blank=True)
    grade = serializers.IntegerField(allow_null=True)
    date = serializers.DateField(allow_null=True)
    cumulative_types = WeeklyOmrTypeResult(many=True)
    sources = WeeklyOmrTypeResult(many=True)
    cumulative_sources = WeeklyOmrTypeResult(many=True)
    session_id = serializers.IntegerField()
    comment = serializers.CharField(allow_blank=True)
    comment_version = serializers.IntegerField()
    questions = WeeklyOmrQuestion(many=True)
    lecture_id = serializers.IntegerField()
    lecture = serializers.CharField()
    week = serializers.IntegerField()
    enrollment_id = serializers.IntegerField()
    days = WeeklyOmrReportDay(many=True)
    wrong = WeeklyOmrWrongQuestion(many=True)
    types = WeeklyOmrTypeResult(many=True)
    weak_types = serializers.ListField(child=serializers.CharField())
