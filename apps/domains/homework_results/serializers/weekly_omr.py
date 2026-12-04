from rest_framework import serializers
from rest_framework.exceptions import ValidationError


class WeeklyOmrDayInput(serializers.Serializer):
    week = serializers.IntegerField(min_value=1, max_value=52)
    day = serializers.IntegerField(min_value=1, max_value=7)
    first_number = serializers.IntegerField(min_value=1, max_value=9900)
    answer_key = serializers.RegexField(r"\A[1-5]{1,100}\Z", trim_whitespace=False)
    threshold = serializers.IntegerField(min_value=0, max_value=100)
    online = serializers.BooleanField()
    revision = serializers.CharField(required=True, allow_null=True)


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
    choices = serializers.RegexField(r"\A[1-5]{1,100}\Z", trim_whitespace=False)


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
