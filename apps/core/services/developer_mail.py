"""DB outbox. The API and workers never need a mail recipient or publish permission."""
import hashlib
import json
from collections import Counter
from datetime import timedelta
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.core.models import DeveloperMailEvent

REQUEST_KINDS = frozenset({"feedback", "design", "bug", "followup", "contact", "demo", "incident", "billing"})
LEASE = timedelta(minutes=15)
BATCH_SIZE = 500


def enqueue_mail(*, kind: str, key: str, tenant_id: int | None) -> None:
    if kind not in REQUEST_KINDS or not key:
        raise ValueError("Unknown developer mail event")
    # IDs are globally unique within a source, including for public reports.
    DeveloperMailEvent.objects.get_or_create(kind=kind, key=key, defaults={"tenant_id": tenant_id})


def _health_key(day, row):
    # Separate new issues under the same rule, without storing customer data or
    # sending another reminder every time a counter or balance changes.
    fields = (
        "tenant", "tenant_id", "invoice", "invoice_id", "transaction_id", "billing_key_id",
        "id", "job_id", "work_record_ids", "at", "state", "status", "worker", "instance",
        "last_seen", "circuit", "action", "source", "provider_balance_check", "expires_at",
    )
    identity = json.dumps([row.get(field) for field in fields], default=str)
    return day + ":" + hashlib.sha256(identity.encode()).hexdigest()


def queue_alerts(triggered) -> None:
    """Reuse the 15-minute incident groups. Remind once a day for ongoing issues."""
    events = []
    day = timezone.localdate().isoformat()
    for rule, data in triggered:
        if rule.key == "user_incidents":
            # Explicit reports and tickets already have their own creation events.
            events.extend(
                DeveloperMailEvent(kind=rule.key, key=row["fingerprint"], tenant_id=row["tenant_id"])
                for row in data["rows"] if row["source"] in {"frontend", "backend"}
            )
        else:
            events.extend(
                DeveloperMailEvent(kind=rule.key, key=_health_key(day, row))
                for row in data.get("rows") or [{}]
            )
    if events:
        DeveloperMailEvent.objects.bulk_create(events, ignore_conflicts=True, batch_size=200)


@transaction.atomic
def claim_mail(*, only_ids=None) -> dict:
    now = timezone.now()
    due = DeveloperMailEvent.objects.filter(sent_at__isnull=True, available_at__lte=now)
    if only_ids is not None:
        due = due.filter(pk__in=only_ids)
    rows = list(
        due.select_for_update(skip_locked=True)
        .order_by("available_at", "id")
        .values_list("id", "kind")[:BATCH_SIZE]
    )
    if not rows:
        return {}
    claim = uuid4()
    DeveloperMailEvent.objects.filter(pk__in=[pk for pk, _ in rows]).update(
        claim_id=claim, available_at=now + LEASE, attempts=F("attempts") + 1,
    )
    return {"claim": claim.hex, "counts": dict(Counter(kind for _, kind in rows))}


@transaction.atomic
def acknowledge_mail(claim: str) -> int:
    """Repeated receipts are safe. A reclaimed event never matches an old receipt."""
    batch = DeveloperMailEvent.objects.filter(claim_id=UUID(hex=claim))
    batch.filter(sent_at__isnull=True).update(sent_at=timezone.now())
    return batch.count()
