"""Owned cross-domain reads for the weekly homework answer sheet."""


def weekly_omr_assignments():
    from apps.domains.homework.models import HomeworkAssignment

    return HomeworkAssignment.objects.all()


def submitted_photo(tenant, homework_id, enrollment_id, student_user_id, media_id):
    from apps.domains.submissions.models import Submission, SubmissionMedia

    return SubmissionMedia.objects.filter(
        pk=media_id, tenant=tenant, submission__tenant=tenant, submission__enrollment_id=enrollment_id,
        submission__target_type=Submission.TargetType.HOMEWORK, submission__target_id=homework_id,
        submission__user_id=student_user_id, media_kind=SubmissionMedia.Kind.IMAGE, mime_type__startswith="image/",
        status=SubmissionMedia.Status.UPLOADED, removed_at__isnull=True,
    ).exclude(submission__status=Submission.Status.SUPERSEDED).first()
