"""Coordinate source replacement between direct attachments and segmentation."""

from apps.domains.exams.models import Exam, ExamAsset


SOURCE_TYPES = (
    ExamAsset.AssetType.PROBLEM_SOURCE,
    ExamAsset.AssetType.PROBLEM_PDF,
    ExamAsset.AssetType.ANSWER_SOURCE,
    ExamAsset.AssetType.TEACHER_EXPLANATION_SOURCE,
)
SOURCE_CONFLICT = "자료를 올리는 동안 시험이나 원본이 변경됐습니다. 새로고침 후 다시 확인해 주세요."


class SourceChanged(Exception):
    pass


def source_keys(exam: Exam) -> dict[str, str]:
    return dict(ExamAsset.objects.filter(
        exam=exam, asset_type__in=SOURCE_TYPES,
    ).values_list("asset_type", "file_key"))


def lock_unchanged_sources(exam: Exam, expected: dict[str, str]) -> Exam:
    """Both writers acquire this lock *after* the upload, before linking it."""
    locked = Exam.objects.select_for_update().filter(pk=exam.pk, tenant_id=exam.tenant_id).first()
    if (
        not locked or locked.updated_at != exam.updated_at
        or locked.segmentation_status != exam.segmentation_status
        or source_keys(locked) != expected
    ):
        raise SourceChanged
    return locked
