"""Optional student input for a lecture workbook, separate from grading."""

from django.db import models

from apps.api.common.models import BaseModel


class WrongNoteCollection(BaseModel):
    lecture = models.ForeignKey("lectures.Lecture", on_delete=models.CASCADE)
    exam = models.ForeignKey("exams.Exam", null=True, on_delete=models.CASCADE)
    homework = models.ForeignKey("homework_results.Homework", null=True, on_delete=models.CASCADE)
    enabled = models.BooleanField(default=False)
    revision = models.PositiveIntegerField(default=1)
    sheet_version = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(exam__isnull=False, homework__isnull=True)
                | models.Q(exam__isnull=True, homework__isnull=False),
                name="wrong_note_one_material",
            ),
            models.UniqueConstraint(fields=["lecture", "exam"], name="wrong_note_lecture_exam"),
            models.UniqueConstraint(fields=["lecture", "homework"], name="wrong_note_lecture_homework"),
        ]

    @property
    def source(self):
        return ("exam", self.exam_id) if self.exam_id else ("homework", self.homework_id)


class WrongNoteReport(BaseModel):
    collection = models.ForeignKey(WrongNoteCollection, on_delete=models.CASCADE)
    enrollment = models.ForeignKey("enrollment.Enrollment", on_delete=models.CASCADE)
    sheet_version = models.CharField(max_length=64)
    numbers = models.JSONField()  # An explicitly saved [] means all correct.
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["collection", "enrollment", "sheet_version"], name="wrong_note_report_version",
            ),
        ]
