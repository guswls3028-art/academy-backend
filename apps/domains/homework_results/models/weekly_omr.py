from django.db import models

from apps.api.common.models import TimestampModel


class WeeklyOmrDay(TimestampModel):
    """One configured booklet day, attached to its ordinary session homework."""

    homework = models.OneToOneField("homework_results.Homework", on_delete=models.CASCADE)
    week = models.PositiveSmallIntegerField()
    day = models.PositiveSmallIntegerField()
    first_number = models.PositiveSmallIntegerField()
    answer_key = models.CharField(max_length=100)
    question_types = models.JSONField(null=True, blank=True)
    threshold = models.PositiveSmallIntegerField(default=80)
    online = models.BooleanField(default=True)


class WeeklyOmrResponse(TimestampModel):
    day = models.ForeignKey(WeeklyOmrDay, related_name="responses", on_delete=models.CASCADE)
    enrollment = models.ForeignKey("enrollment.Enrollment", on_delete=models.CASCADE)
    choices = models.CharField(max_length=100, blank=True)
    attempt = models.PositiveIntegerField(default=1)
    via_photo = models.BooleanField(default=False)
    photo = models.ForeignKey("submissions.SubmissionMedia", null=True, on_delete=models.SET_NULL)
    confirmed_by = models.ForeignKey("core.User", null=True, on_delete=models.SET_NULL)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["day", "enrollment", "attempt"], name="uniq_weekly_omr_response"),
        ]


class WeeklyOmrComment(TimestampModel):
    """A published revision, shared across booklet days for one student and class session."""

    session = models.ForeignKey("lectures.Session", on_delete=models.CASCADE)
    enrollment = models.ForeignKey("enrollment.Enrollment", on_delete=models.CASCADE)
    version = models.PositiveIntegerField()
    comment = models.TextField(blank=True)
    author = models.ForeignKey("core.User", null=True, on_delete=models.SET_NULL)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["session", "enrollment", "version"], name="uniq_weekly_omr_comment"),
        ]
