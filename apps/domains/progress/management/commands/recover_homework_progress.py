"""Retry interrupted homework projections on the existing operational schedule."""
import logging
from time import monotonic

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, transaction
from django.db.models import Count, Max, Min
from django.db.models.functions import Now
from django.utils import timezone

from apps.domains.progress.models import PendingHomeworkProgress
from apps.domains.progress.services.homework_recovery import claimable_revisions, needs_attention, refresh_pending

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Retry a bounded set of due homework progress revisions."

    def handle(self, *args, **options):
        deadline = monotonic() + 30
        pending = PendingHomeworkProgress.objects
        # Don't let a locked first page starve other tenants. Release the scan
        # locks immediately, then recheck each revision in its own transaction.
        with transaction.atomic():
            batch = list(claimable_revisions().filter(due_at__lte=Now()).order_by(
                "due_at", "pk",
            ).only("tenant_id", "session_id", "revision", "enrollment__id")[:50])
        recovered = errors = 0
        for row in batch:
            if monotonic() >= deadline:
                break
            try:
                recovered += int(refresh_pending(
                    tenant_id=row.tenant_id, enrollment_id=row.enrollment_id,
                    session_id=row.session_id, revision=row.revision,
                ))
            except DatabaseError:
                # Deferred FK checks can still fail at the outer commit.
                errors += 1
                logger.exception("Homework progress commit failed revision=%s", row.revision)
        summary = pending.aggregate(
            alerts=Count("pk", filter=needs_attention()), oldest=Min("pending_since"), failures=Max("failures"),
        )
        oldest = summary["oldest"]
        age = int((timezone.now() - oldest).total_seconds()) if oldest else 0
        self.stdout.write(
            f"homework_progress recovered={recovered} overdue_or_repeated={summary['alerts']} "
            f"oldest_seconds={age} max_failures={summary['failures'] or 0} errors={errors}"
        )
        if summary["alerts"] or errors:
            raise CommandError("Homework progress requires attention")
