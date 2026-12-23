from django.db import models

from apps.api.common.models import BaseModel


class ExamChoicePublication(BaseModel):
    """Teacher-authored display settings. Raw scores and marking remain unchanged."""

    exam = models.ForeignKey("exams.Exam", on_delete=models.CASCADE, related_name="+")
    lecture = models.ForeignKey("lectures.Lecture", on_delete=models.CASCADE, related_name="+")
    published = models.BooleanField(default=False)
    grade_boundaries = models.JSONField(default=list)
    reviewed_max_score = models.FloatField()

    class Meta:
        db_table = "results_exam_choice_publication"
        constraints = [
            models.UniqueConstraint(fields=["exam", "lecture"], name="uniq_exam_choice_publication"),
        ]
