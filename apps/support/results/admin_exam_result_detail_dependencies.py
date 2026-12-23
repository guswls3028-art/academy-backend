"""Cross-domain dependencies for admin exam result detail views."""

from __future__ import annotations

from typing import Any


def get_answer_key_answers(*, template_exam_id: int | None) -> dict:
    from apps.domains.exams.models import AnswerKey

    try:
        answer_key = AnswerKey.objects.get(exam_id=template_exam_id)
    except AnswerKey.DoesNotExist:
        return {}
    return answer_key.answers or {}


def get_exam_questions_for_sheet(*, sheet_id: int | None) -> list[Any]:
    if not sheet_id:
        return []

    from apps.domains.exams.models import ExamQuestion

    return list(
        ExamQuestion.objects
        .filter(sheet_id=sheet_id)
        .only("id", "number", "score")
        .order_by("number")
    )


def get_omr_submission_for_tenant(*, submission_id: int, tenant: Any) -> Any | None:
    from apps.domains.submissions.models import Submission

    return (
        Submission.objects
        .filter(id=submission_id, tenant=tenant)
        .only("id", "file_key", "status", "meta", "source")
        .first()
    )


def verified_rotation_source(scan, result, tenant):
    from apps.domains.submissions.models import Submission

    # Reprocessing reuses the original immutable object. Follow only server-written lineage.
    for _ in range(12):
        if scan.file_key.startswith(f"tenants/{tenant.pk}/ai/submissions/{scan.pk}/"):
            return True
        rotation = scan.meta.get("rotation_rescan") if isinstance(scan.meta, dict) else None
        source_id = rotation.get("source_submission_id") if isinstance(rotation, dict) else None
        if type(source_id) is not int or not 0 < source_id < scan.pk:
            return False
        scan = Submission.objects.filter(
            pk=source_id, tenant=tenant, file_key=scan.file_key, target_id=result.target_id,
            source=Submission.Source.OMR_SCAN, target_type=Submission.TargetType.EXAM,
        ).only("file_key", "meta").first()
        if not scan:
            return False
    return False


def completed_exam_scan(*, tenant_id, submission_id, exam_id, enrollment_id):
    from apps.domains.submissions.models import Submission

    return Submission.objects.filter(
        tenant_id=tenant_id, pk=submission_id, enrollment_id=enrollment_id,
        target_type=Submission.TargetType.EXAM, target_id=exam_id, source=Submission.Source.OMR_SCAN,
        status=Submission.Status.DONE,
    ).only("file_key", "payload", "meta", "updated_at").first()


def is_omr_scan_submission(submission: Any) -> bool:
    from apps.domains.submissions.models import Submission

    return bool(
        getattr(submission, "file_key", "")
        and getattr(submission, "source", None) == Submission.Source.OMR_SCAN
    )


def get_omr_answer_meta_by_question_id(*, submission_id: int) -> dict[int, dict]:
    from apps.domains.submissions.models import SubmissionAnswer

    omr_by_qid: dict[int, dict] = {}
    answers = SubmissionAnswer.objects.filter(submission_id=submission_id).only(
        "exam_question_id",
        "meta",
    )
    for answer in answers:
        meta = answer.meta or {}
        omr = meta.get("omr") if isinstance(meta, dict) else None
        if isinstance(omr, dict) and omr:
            omr_by_qid[int(answer.exam_question_id)] = omr
    return omr_by_qid
