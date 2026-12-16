"""Only one submitted PDF at a time. The worker does not depend on browser polling."""
import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.support.tools.ppt_dependencies import (
    batch_jobs, dispatch_ppt_generation_job, republish_batch_job,
)
from .models import PptBatch, PptBatchItem
from .result_download import verified_ppt_key

logger = logging.getLogger(__name__)
SOURCE_TTL = timedelta(days=7)
CHECK_INTERVAL = timedelta(seconds=45)
REPUBLISH_INTERVAL = timedelta(minutes=5)
TERMINAL = {"DONE", "FAILED", "REJECTED_BAD_INPUT", "REVIEW_REQUIRED", "FALLBACK_TO_GPU"}


def owned_items(batch):
    return batch.items.filter(tenant_id=batch.tenant_id, owner_id=batch.owner_id)


def jobs_for(batch, items):
    jobs = batch_jobs(str(batch.tenant_id), str(batch.pk), [item.job_id for item in items])
    return {job.job_id: job for job in jobs if (
        str(job.payload.get("owner_user_id")) == str(batch.owner_id)
        and str(job.payload.get("tenant_id")) == str(batch.tenant_id)
    )}


def output(item, job):
    if (not job or job.status != "DONE" or job.error_message or job.last_error
            or job.payload.get("r2_key") != item.source_key):
        return None
    payload = getattr(getattr(job, "result", None), "payload", None)
    if not isinstance(payload, dict) or not verified_ppt_key(item.tenant_id, payload):
        return None
    return payload


def _schedule(batch, when):
    batch.check_at = when
    batch.save(update_fields=["check_at"])


def _failed(item, now):
    item.status = "FAILED"
    item.source_expires_at = now + SOURCE_TTL
    if PptBatchItem.objects.filter(batch_id=item.batch_id, tenant_id=item.tenant_id,
                                   owner_id=item.owner_id, status="FAILED").exclude(pk=item.pk).exists():
        logger.error("PPT_BATCH_REPEATED_FAILURE tenant=%s batch=%s", item.tenant_id, item.batch_id)
    logger.error("PPT_BATCH_ITEM_FAILED tenant=%s batch=%s item=%s attempt=%d job_id=%s",
                 item.tenant_id, item.batch_id, item.pk, item.attempt, item.job_id)


def advance_locked(batch, *, expected_job_id=None):
    """Caller owns the batch lock through job creation. SQS publish is on_commit."""
    now = timezone.now()
    items = owned_items(batch)
    active = items.filter(status="RUNNING").first()
    if expected_job_id and (not active or active.job_id != expected_job_id):
        return
    if active:
        job = jobs_for(batch, [active]).get(active.job_id)
        if job and job.status not in TERMINAL:
            # Crash between the DB commit and SendMessage, or a lost delivery.
            # Send the very same job. The normal worker claim fences duplicates.
            stalled = (
                (job.status == "PENDING" and job.created_at <= now - REPUBLISH_INTERVAL)
                or (job.status == "RUNNING" and job.lease_expires_at and job.lease_expires_at <= now)
            )
            if stalled:
                transaction.on_commit(lambda: republish_batch_job(job), robust=True)
            _schedule(batch, now + (REPUBLISH_INTERVAL if stalled else CHECK_INTERVAL))
            return
        result = output(active, job)
        if result:
            active.status = "DONE"
            active.slide_count = result.get("slide_count")
            active.mode = result.get("mode", "")
            active.source_expires_at = now
        else:
            _failed(active, now)
        active.save()

    for item in items.filter(status="WAITING"):
        item.attempt += 1
        result = dispatch_ppt_generation_job(
            job_type="ppt_generation",
            tenant_id=str(batch.tenant_id),
            source_domain="tools_ppt_batch",
            source_id=str(batch.pk),
            idempotency_key=f"ppt:{batch.pk}:{item.pk}:{item.attempt}",
            payload={
                "tenant_id": str(batch.tenant_id), "owner_user_id": str(batch.owner_id),
                "mode": "pdf", "r2_key": item.source_key, **item.options,
            },
        )
        if result.get("ok"):
            item.job_id = result["job_id"]
            item.status = "RUNNING"
            item.save()
            _schedule(batch, now + CHECK_INTERVAL)
            return
        _failed(item, now)
        item.save()
    _schedule(batch, None)


@transaction.atomic
def settle_job(job_id, batch_id):
    # Never use a message-provided batch ID alone as authority.
    item = PptBatchItem.objects.filter(batch_id=batch_id, job_id=job_id, status="RUNNING").first()
    if item:
        batch = PptBatch.objects.select_for_update().filter(
            pk=batch_id, tenant_id=item.tenant_id, owner_id=item.owner_id,
        ).first()
        if batch:
            advance_locked(batch, expected_job_id=job_id)


def _cleanup_source(pk, tenant_id, now):
    from apps.infrastructure.storage.r2 import delete_object_r2_storage

    with transaction.atomic():
        item = PptBatchItem.objects.select_for_update(skip_locked=True).filter(
            pk=pk, tenant_id=tenant_id, source_expires_at__lte=now,
            status__in=["UPLOADING", "STAGED", "DONE", "CANCELLED", "FAILED"],
        ).first()
        if not item:
            return
        # Only server-generated temporary keys. A failed deletion remains due.
        delete_object_r2_storage(key=item.source_key, timeout_seconds=3)
        if item.batch_id:
            item.source_expires_at = None
            item.save(update_fields=["source_expires_at"])
        else:
            item.delete()


def maintain_batches():
    """Bounded Tools-only sweep, including submissions made during rolling replacement."""
    now = timezone.now()
    due = PptBatch.objects.filter(check_at__lte=now).order_by("check_at")
    for pk, tenant_id in due.values_list("pk", "tenant_id")[:8]:
        try:
            with transaction.atomic():
                batch = PptBatch.objects.select_for_update(skip_locked=True).filter(
                    tenant_id=tenant_id, pk=pk, check_at__lte=now,
                ).first()
                if batch:
                    advance_locked(batch)
        except Exception:
            logger.exception("PPT_BATCH_ADVANCE_FAILED batch=%s", pk)
    expired = PptBatchItem.objects.filter(source_expires_at__lte=now).order_by("source_expires_at")
    for pk, tenant_id in expired.values_list("pk", "tenant_id")[:4]:
        try:
            _cleanup_source(pk, tenant_id, now)
        except Exception:
            logger.exception("PPT_BATCH_SOURCE_CLEANUP_FAILED item=%s", pk)
