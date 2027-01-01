"""Durable acknowledgement for the synchronous quick-grade projection."""
from __future__ import annotations

import logging
from datetime import timedelta
from uuid import uuid4

from django.db import connection, transaction
from django.db.models import F, Q
from django.db.models.functions import Now
from django.http import Http404
from django.utils import timezone

from apps.domains.progress.models import ClinicLink, PendingHomeworkProgress
from apps.domains.progress.services.progress_pipeline import ProgressPipelineService

logger = logging.getLogger(__name__)
OVERDUE = timedelta(minutes=5)
MAX_FAILURES_BEFORE_ALERT = 3


def needs_attention() -> Q:
    return Q(failures__gte=MAX_FAILURES_BEFORE_ALERT) | Q(pending_since__lte=timezone.now() - OVERDUE)


def _consistent_scope(*, tenant_id: int, enrollment_id: int, session_id: int) -> bool:
    # Both resolved and open links can be touched by a later recalculation.
    return PendingHomeworkProgress.objects.filter(
        tenant_id=tenant_id, enrollment_id=enrollment_id, session_id=session_id,
        enrollment__tenant_id=tenant_id, enrollment__student__tenant_id=tenant_id,
        enrollment__lecture_id=F("session__lecture_id"), session__lecture__tenant_id=tenant_id,
    ).exists() and not ClinicLink.objects.filter(
        session_id=session_id, enrollment_id=enrollment_id,
    ).exclude(tenant_id=tenant_id).exists()


def record_pending(*, tenant_id: int, enrollment_id: int, session_id: int) -> None:
    """Called inside the grade transaction, before writing ClinicLink."""
    if not connection.in_atomic_block:
        raise RuntimeError("A progress revision must commit with its grade")
    revision = uuid4()
    scope = dict(tenant_id=tenant_id, enrollment_id=enrollment_id, session_id=session_id)
    PendingHomeworkProgress.objects.update_or_create(
        **scope, defaults={"revision": revision, "due_at": Now()},
    )
    if not _consistent_scope(**scope):
        raise Http404
    transaction.on_commit(lambda: refresh_pending(**scope, revision=revision), robust=True)


def claimable_revisions():
    return PendingHomeworkProgress.objects.select_related("enrollment").select_for_update(
        of=("self", "enrollment"), skip_locked=True,
    )


def refresh_pending(*, tenant_id: int, enrollment_id: int, session_id: int, revision) -> bool:
    """Never replay grade writes. A late callback can only acknowledge its own revision."""
    pending = PendingHomeworkProgress.objects.filter(
        tenant_id=tenant_id, enrollment_id=enrollment_id, session_id=session_id, revision=revision,
    )
    with transaction.atomic():
        # Acquire both locks without waiting behind a concurrent grade, clinic
        # decision or worker. A skipped revision remains visible to the next scan.
        # A competing attempt can defer the same revision after the scan releases
        # its locks. Use the database clock for both writers and both claim paths.
        row = claimable_revisions().filter(
            tenant_id=tenant_id, enrollment_id=enrollment_id, session_id=session_id, revision=revision,
            due_at__lte=Now(),
        ).first()
        if row is None:
            return False
        try:
            # A nested transaction keeps partial projections and notification
            # callbacks out of the commit recording a failed attempt.
            with transaction.atomic():
                if connection.vendor == "postgresql":
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '2s'")
                        cursor.execute("SET LOCAL statement_timeout = '10s'")
                if not _consistent_scope(tenant_id=tenant_id, enrollment_id=enrollment_id, session_id=session_id):
                    raise ValueError("Inconsistent homework progress scope")
                if row.enrollment.status != "ACTIVE" or row.enrollment.student.deleted_at is not None:
                    # A later withdrawal wins. Don't reopen a historical clinic case.
                    pending.delete()
                    return False
                ProgressPipelineService(strict_resolution=True).apply(
                    enrollment_id=enrollment_id, session_id=session_id,
                )
                pending.delete()
        except Exception:
            logger.exception(
                "Homework progress pending tenant=%s enrollment=%s session=%s revision=%s",
                tenant_id, enrollment_id, session_id, revision,
            )
            delay = min(300, 15 * 2 ** min(row.failures, 5))
            pending.update(failures=F("failures") + 1, due_at=Now() + timedelta(seconds=delay))
            return False
    return True
