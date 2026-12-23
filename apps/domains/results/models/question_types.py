"""Teacher-authored catalog and per-exam assignments, independent of grading."""

from django.db import models

from apps.api.common.models import BaseModel


class QuestionTypeDefinition(BaseModel):
    tenant = models.ForeignKey("core.Tenant", on_delete=models.CASCADE, related_name="+")
    subject = models.CharField(max_length=60, blank=True)
    unit = models.CharField(max_length=100)
    name = models.CharField(max_length=100)
    identity_key = models.CharField(max_length=64, editable=False)

    class Meta:
        db_table = "results_question_type"
        constraints = [
            models.UniqueConstraint(fields=["tenant", "identity_key"], name="uniq_question_type_in_tenant"),
        ]


class ExamQuestionTypeAssignment(BaseModel):
    # One structure can be shared by several regular exams.
    exam = models.ForeignKey("exams.Exam", on_delete=models.CASCADE, related_name="+")
    question = models.ForeignKey("exams.ExamQuestion", on_delete=models.CASCADE, related_name="+")
    definition = models.ForeignKey(QuestionTypeDefinition, on_delete=models.RESTRICT, related_name="assignments")

    class Meta:
        db_table = "results_exam_question_type"
        constraints = [
            models.UniqueConstraint(fields=["exam", "question"], name="uniq_question_type_per_exam_question"),
        ]
