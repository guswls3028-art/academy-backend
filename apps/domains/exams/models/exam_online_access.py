from django.db import models

from apps.api.common.models import BaseModel


class ExamOnlineAccess(BaseModel):
    """A student's next ordinary sitting, independent of replaceable enrollment rows."""

    exam = models.ForeignKey("exams.Exam", on_delete=models.CASCADE, related_name="online_access_rules")
    student = models.ForeignKey("students.Student", on_delete=models.CASCADE, related_name="exam_online_access_rules")
    attempt_number = models.PositiveIntegerField()
    online_allowed = models.BooleanField(default=True)

    class Meta:
        db_table = "exams_exam_online_access"
        constraints = [
            models.UniqueConstraint(fields=["exam", "student"], name="uniq_exam_online_access_student"),
        ]
