from django.db import models


class WeeklyGuide(models.Model):
    session = models.OneToOneField("lectures.Session", on_delete=models.CASCADE)
    common = models.JSONField(default=dict)
    version = models.PositiveIntegerField(default=0)


class WeeklyGuideStudent(models.Model):
    guide = models.ForeignKey(WeeklyGuide, on_delete=models.CASCADE)
    enrollment = models.ForeignKey("enrollment.Enrollment", on_delete=models.CASCADE)
    completion_percent = models.PositiveSmallIntegerField(null=True, blank=True)
    exam_feedback = models.CharField(max_length=400, blank=True, default="")
    homework_feedback = models.CharField(max_length=400, blank=True, default="")
    # Staff-recorded category percentages, independent of assessment scores.
    dimensions = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["guide", "enrollment"], name="weekly_student_unique"),
            models.CheckConstraint(condition=models.Q(completion_percent__lte=100), name="weekly_completion_range"),
        ]


class WeeklyGuideGrant(models.Model):
    lecture = models.ForeignKey("lectures.Lecture", on_delete=models.CASCADE)
    membership = models.ForeignKey("core.TenantMembership", on_delete=models.CASCADE)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["lecture", "membership"], name="weekly_grant_unique")]


class WeeklyGuideDispatch(models.Model):
    token_id = models.UUIDField(primary_key=True)
    session = models.ForeignKey("lectures.Session", on_delete=models.CASCADE)
    actor_id = models.PositiveBigIntegerField()
    schedule_id = models.PositiveBigIntegerField(null=True)
    # Non-PII receipt retained for retries and queued recipient revalidation.
    outbox_ids = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)


class WeeklyGuidePublication(models.Model):
    dispatch = models.ForeignKey(WeeklyGuideDispatch, on_delete=models.CASCADE)
    enrollment = models.ForeignKey("enrollment.Enrollment", on_delete=models.CASCADE)
    body = models.TextField()
    compact_parent_user_id = models.PositiveBigIntegerField(null=True)
    # Positive disclosure permissions that must remain live for this snapshot.
    assessment_scope = models.JSONField(default=list)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["dispatch", "enrollment"], name="weekly_publication_unique")]
