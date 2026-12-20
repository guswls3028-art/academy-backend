from django.db import models


class ReviewExamReportProfile(models.Model):
    """Teacher opt-in and manual labels for one regular exam, including legacy shared sheets."""

    exam = models.OneToOneField("exams.Exam", on_delete=models.CASCADE, related_name="review_report_profile")
    enabled = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=1)
    question_types = models.JSONField(default=dict)
