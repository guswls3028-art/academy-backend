from django.db import models

from apps.core.models.base import TimestampModel


class QnaLectureOwner(TimestampModel):
    """One current routing decision per lecture. It never grants post access."""

    lecture = models.OneToOneField("lectures.Lecture", on_delete=models.CASCADE, related_name="qna_owner")
    membership = models.ForeignKey(
        "core.TenantMembership", null=True, on_delete=models.SET_NULL, related_name="+",
    )


class QnaPostEnrollment(models.Model):
    """Private question context, independent of the audience in PostMapping."""

    post = models.OneToOneField("community.PostEntity", on_delete=models.CASCADE, related_name="qna_context")
    enrollment = models.ForeignKey("enrollment.Enrollment", on_delete=models.CASCADE, related_name="+")
