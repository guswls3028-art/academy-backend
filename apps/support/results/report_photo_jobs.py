"""Keep OCR job transport outside the submission transaction and domain projections."""

import logging

from django.utils import timezone

logger = logging.getLogger(__name__)


def publish_ocr(tenant_id, photo_id, attempt):
    from apps.domains.ai.models import AIJobModel
    from apps.domains.ai.queueing.publisher import publish_ai_job_sqs
    from apps.domains.results.models import SchoolReportPhoto

    job_id = f"report-photo-{attempt.hex}"
    try:
        job = AIJobModel.objects.create(
            job_id=job_id, job_type="school_report_photo_ocr", tenant_id=str(tenant_id),
            source_domain="school_report_photo", source_id=str(photo_id), tier="basic",
            payload={"attempt": str(attempt)},
        )
        if publish_ai_job_sqs(job):
            return
    except Exception:
        # Never expose storage keys, image bytes, or recognized text in failure reports.
        pass
    logger.error("school_report_photo_ocr_publish_failed tenant=%s job=%s", tenant_id, job_id)
    AIJobModel.objects.filter(tenant_id=str(tenant_id), job_id=job_id, status="PENDING").update(
        status="FAILED", completed_at=timezone.now(), last_error="Report photo enqueue unavailable",
        error_message="Report photo enqueue unavailable",
    )
    SchoolReportPhoto.objects.filter(
        tenant_id=tenant_id, pk=photo_id, ocr_attempt=attempt, ocr_status="pending",
    ).update(ocr_status="failed")
