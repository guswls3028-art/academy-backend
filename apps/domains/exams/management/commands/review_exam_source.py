"""Stage an exact stored source for review without resubmitting or replacing the original."""
import json
from pathlib import PurePosixPath

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.domains.exams.models import Exam, ExamAsset, ExamQuestionProposal
from apps.domains.exams.services.image_review import _digest, image_targets
from apps.domains.exams.services.segmentation_sources import source_keys
from apps.domains.exams.services.source_upload_policy import AUTO_SEGMENT_SUFFIXES
from apps.infrastructure.storage.r2 import generate_presigned_get_url_storage
from apps.support.exams.segmentation_proposals import build_proposals
from apps.support.exams.view_dependencies import dispatch_ai_job, get_exam_ai_job_model


DOMAIN = "exam_source_review"
JOB_TYPE = "question_segmentation"


def _plan(exam):
    if exam.template_exam_id or exam.segmentation_status == Exam.SegmentationStatus.PROCESSING:
        raise CommandError("The exam is busy or inherits a sheet.")
    sources = source_keys(exam)
    key = sources.get(ExamAsset.AssetType.PROBLEM_SOURCE)
    if (not key or not key.startswith(f"tenants/{exam.tenant_id}/exams/pdf-extract/")
            or PurePosixPath(key).suffix.lower() not in AUTO_SEGMENT_SUFFIXES
            or any(other != key for other in sources.values())
            or any(role not in ("problem_source", "problem_pdf") for role in sources)):
        raise CommandError("Expected one tenant-owned primary document without separate attachments.")
    previous = list(exam.question_proposals.select_for_update().order_by("pk"))
    if any(p.engine == "manual" or (not p.included and not (p.region_meta or {}).get("outside_sheet"))
           or not p.source_job_id
           or any((p.region_meta or {}).get(k) for k in ("manual_images", "manual_explanation"))
           for p in previous):
        raise CommandError("Cannot replace edited or excluded review work.")
    rows, editable, stamp = image_targets(exam, lock=True)
    if rows and not editable:
        raise CommandError("No eligible question images.")
    version = _digest([
        exam.pk, exam.tenant_id, exam.updated_at, exam.segmentation_status, stamp,
        [(p.pk, p.updated_at, p.source_job_id) for p in previous],
    ])
    return key, version, stamp, editable, len(rows), len(previous)


def _stage(exam, key, version, previous, retry_job):
    same_plan = previous and previous.payload.get("source_review_version") == version
    if retry_job is not None:
        if not same_plan or not retry_job:
            raise CommandError("The retry must name the latest completed job for this plan.")
        # A repeated request names the parent, never the new job. Even a fast
        # completion between two requests must not launch another worker.
        if previous.payload.get("source_review_retry_of") == retry_job:
            return previous.job_id
        if previous.job_id != retry_job or previous.status != "DONE":
            raise CommandError("The retry must name the latest completed job for this plan.")
    elif same_plan and previous.status not in ("FAILED", "REJECTED_BAD_INPUT"):
        return previous.job_id
    # Save the worker fact independently. A late or failed delivery cannot
    # change the live exam. Only a guarded publish can replace proposals.
    result = dispatch_ai_job(
        job_type=JOB_TYPE, source_domain=DOMAIN, source_id=str(exam.pk),
        tenant_id=str(exam.tenant_id), tier="basic",
        idempotency_key=f"{DOMAIN}:{version}:{previous.pk if previous else 0}",
        payload={
            "tenant_id": str(exam.tenant_id), "exam_id": str(exam.pk),
            "download_url": generate_presigned_get_url_storage(key=key),
            "filename": PurePosixPath(key).name, "source_review_version": version,
            **({"source_review_retry_of": retry_job} if retry_job else {}),
        },
    )
    if not result or not result.get("ok") or not result.get("job_id"):
        raise CommandError("Could not enqueue source review. No changes applied.")
    return result["job_id"]


def _candidates(exam, job):
    result = job.result.payload or {}
    if str(result.get("exam_id")) != str(exam.pk) or result.get("conversion_required"):
        raise CommandError("Source review did not produce a usable result for this exam.")
    proposals = build_proposals(exam, job.job_id, result, ExamQuestionProposal)
    prefix = f"tenants/{exam.tenant_id}/exams/"
    def owned(value, *roles):
        return (isinstance(value, str) and ".." not in PurePosixPath(value).parts
                and value.startswith(tuple(f"{prefix}{role}/{exam.pk}/" for role in roles)))

    if not proposals or len({p.number for p in proposals}) != len(proposals):
        raise CommandError("Empty or duplicate candidates. Existing candidates retained.")
    for p in proposals:
        attachment = p.region_meta.get("source_attachment_image_key")
        answer = p.region_meta.get("answer_source_image_key")
        if (not owned(p.problem_image_key, "questions")
                or (p.explanation_image_key and not owned(p.explanation_image_key, "explanations", "explanation-sources"))
                or (attachment and not owned(attachment, "explanation-sources", "explanations-review"))
                or (answer and not owned(answer, "answer-sources", "explanation-sources"))):
            raise CommandError("Missing or invalid source images. Existing candidates retained.")
    return proposals


@transaction.atomic
def review_source(*, tenant_id, exam_id, stage=None, retry_job=None, inspect_job=None, publish=None,
                  expected_questions=None, expected_explanations=None):
    if retry_job is not None and (not stage or inspect_job or publish):
        raise CommandError("--retry-job requires --stage PLAN_VERSION.")
    exam = Exam.objects.select_for_update().filter(
        pk=exam_id, tenant_id=tenant_id, exam_type=Exam.ExamType.REGULAR,
    ).first()
    if not exam:
        raise CommandError("Exam not found in the selected tenant.")
    # The exam lock serializes staging and publication, including first use
    # when no job exists yet. Only the latest attempt may replace proposals.
    job = None
    if stage or inspect_job or publish:
        job = get_exam_ai_job_model().objects.select_for_update().filter(
            job_type=JOB_TYPE, source_domain=DOMAIN, source_id=str(exam.pk), tenant_id=str(tenant_id),
        ).order_by("-pk").first()
    if publish and job and job.job_id == publish and job.status == "DONE" and (
        exam.question_proposals.filter(source_job_id=publish).exists()
        and not exam.question_proposals.exclude(source_job_id=publish).exists()
    ):
        return {"exam": exam.pk, "state": "already_published"}
    key, version, stamp, editable, existing, prior = _plan(exam)
    info = {"tenant": tenant_id, "exam": exam_id, "sheet": existing, "previous": prior,
            "editable": len(editable), "state": "plan", "version": version}
    if stage:
        if stage != version:
            raise CommandError("The source or reviewed data changed. Recheck the plan.")
        return {**info, "state": "staged", "job": _stage(exam, key, version, job, retry_job)}
    if not (inspect_job or publish):
        return info

    if (not job or job.job_id != (inspect_job or publish)
            or job.payload.get("source_review_version") != version):
        raise CommandError("Unknown, changed or superseded source review.")
    info.update(state=job.status, job=job.job_id)
    if job.status != "DONE":
        if publish:
            raise CommandError("The source review has not succeeded.")
        return info
    proposals = _candidates(exam, job)
    count = len(proposals)
    full_pages = {
        p.number for p in proposals if p.explanation_image_key and (
            p.region_meta["source_render_mode"] == "source_page_preserved"
            or p.explanation_image_key.startswith(f"tenants/{tenant_id}/exams/explanation-sources/")
        )
    }
    solutions = sum(bool(p.explanation_image_key) for p in proposals) - len(full_pages)
    issues = proposals[0].region_meta["source_issues"]
    info.update(questions=count, explanations=solutions,
                full_page_explanations=sorted(full_pages), source_issues=issues,
                shared=sum("shared_passage_v1" in p.region_meta for p in proposals),
                warnings=sum(bool(p.region_meta["quality_flags"]) or p.number in full_pages for p in proposals),
                outside_sheet=[p.number for p in proposals if existing and p.number not in editable])
    if not publish:
        return info
    if full_pages or any(issue in issues for issue in (
        "explanation_source_processing_failed", "answer_source_processing_failed",
        "explanation_source_preserved_manual_review",
    )):
        raise CommandError("Source images failed or contain full-page fallbacks. Inspect and retry this job.")
    if (count, solutions) != (expected_questions, expected_explanations):
        raise CommandError("The expected question or solution count differs.")
    if existing:
        for p in proposals:
            p.region_meta["image_review_stamp"] = stamp
            p.included = p.number in editable
            if not p.included:
                p.region_meta["outside_sheet"] = True
        if not any(p.included for p in proposals):
            raise CommandError("None of the candidates match eligible question numbers.")
    exam.question_proposals.all().delete()
    ExamQuestionProposal.objects.bulk_create(proposals)
    if not existing or exam.segmentation_status != Exam.SegmentationStatus.READY:
        exam.segmentation_status = Exam.SegmentationStatus.REVIEW_REQUIRED
    exam.save(update_fields=["segmentation_status", "updated_at"])
    return {**info, "state": "published", "status": exam.segmentation_status}


class Command(BaseCommand):
    help = "Plan one exact source review. Staging does not change the exam. Publishing creates proposals only."

    def add_arguments(self, parser):
        parser.add_argument("--tenant-id", required=True, type=int)
        parser.add_argument("--exam-id", required=True, type=int)
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--stage", metavar="PLAN_VERSION")
        parser.add_argument("--retry-job", metavar="JOB_ID",
                            help="With --stage, retry the latest completed result for this plan.")
        mode.add_argument("--inspect-job", metavar="JOB_ID")
        mode.add_argument("--publish", metavar="JOB_ID")
        parser.add_argument("--expected-questions", type=int)
        parser.add_argument("--expected-explanations", type=int)

    def handle(self, *args, **options):
        keys = ("tenant_id", "exam_id", "stage", "retry_job", "inspect_job", "publish",
                "expected_questions", "expected_explanations")
        result = review_source(**{k: options[k] for k in keys})
        self.stdout.write(json.dumps(result, sort_keys=True))
