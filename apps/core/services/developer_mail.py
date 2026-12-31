"""DB outbox. The API and workers never need a mail recipient or publish permission."""
import hashlib
import json
import re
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
    # Preserve the daily key for an untouched ticket across an upgrade.
    if row.get("source") == "support" and row.get("latest_reply_id"):
        fields += ("inbox_tenant_id", "inbox_id", "latest_reply_id")
    if row.get("rejected_at"):
        # A late poll may cross midnight. A new rejection later the same day
        # must still be distinguishable from the previous burst.
        day = "balance"
        # A worker may finish more claims in the same minute after a poll.
        # Emit the revised minute total once, rather than losing those failures.
        fields += ("rejected_at", "count")
    identity = json.dumps([row.get(field) for field in fields], default=str)
    return day + ":" + hashlib.sha256(identity.encode()).hexdigest()


def _alert_context(kind, row):
    # No customer-provided strings, paths, bill details or error messages in the outbox.
    if kind == "unanswered_inbox" and row.get("source") in {"support", "promo-demo", "promo-contact"}:
        if type(row.get("inbox_id")) is int:
            return {"source": row["source"], "inbox_id": row["inbox_id"]}
    if kind == "user_incidents":
        return {"source": row["source"], "count": int(row["count"])}
    if kind == "messaging_delivery_health":
        if all(re.fullmatch(r"-?\d{1,12}(?:\.\d{1,8})?", str(row.get(k)))
               for k in ("provider_balance", "alert_threshold")):
            return {"balance": str(row["provider_balance"]), "threshold": str(row["alert_threshold"])}
        if row.get("provider_balance_check"):
            return {"state": "balance_unavailable"}
        if row.get("state") in {
            "failed", "retryable_failed", "ambiguous", "worker_dependency_failure",
            "messaging_queue_ack_failed", "class_attendance_admission_failed",
            "observer_delivery_retry_failed",
        }:
            context = {"state": row["state"], "count": int(row.get("count", 1))}
            if row.get("rejected_at"):
                from django.utils.dateparse import parse_datetime

                at = timezone.localtime(parse_datetime(row["rejected_at"]))
                context["rejected_at"] = at.strftime("%Y-%m-%d %H:%M")
            return context
    return None


def queue_alerts(triggered) -> None:
    """Reuse the 15-minute incident groups. Remind once a day for ongoing issues."""
    events = []
    day = timezone.localdate().isoformat()
    for rule, data in triggered:
        if rule.key == "user_incidents":
            # Explicit reports and tickets already have their own creation events.
            events.extend(
                DeveloperMailEvent(kind=rule.key, key=row["fingerprint"], tenant_id=row["tenant_id"],
                                   alert_context=_alert_context(rule.key, row))
                for row in data["rows"] if row["source"] in {"frontend", "backend"}
            )
        else:
            events.extend(
                DeveloperMailEvent(
                    kind=rule.key, key=_health_key(day, row),
                    tenant_id=row.get("inbox_tenant_id") if rule.key == "unanswered_inbox" else None,
                    alert_context=_alert_context(rule.key, row),
                )
                for row in data.get("rows") or [{}]
            )
    if events:
        DeveloperMailEvent.objects.bulk_create(events, ignore_conflicts=True, batch_size=200)


@transaction.atomic
def claim_mail(*, only_ids=None, public_key=None) -> dict:
    now = timezone.now()
    due = DeveloperMailEvent.objects.filter(sent_at__isnull=True, available_at__lte=now)
    if only_ids is not None:
        due = due.filter(pk__in=only_ids)
    rows = list(
        due.select_for_update(skip_locked=True)
        .order_by("available_at", "id")
        .only("id", "kind", "key", "tenant_id", "created_at", "alert_context")[:BATCH_SIZE]
    )
    if not rows:
        return {}
    claim = uuid4()
    result = {"claim": claim.hex}
    if public_key:
        from apps.core.services.developer_mail_content import mail_details, seal_details

        details = mail_details(rows, limit_batch=True)
        if details:
            result["sealed"] = seal_details(public_key, claim.hex, details)
    result["counts"] = dict(Counter(row.kind for row in rows))
    DeveloperMailEvent.objects.filter(pk__in=[row.pk for row in rows]).update(
        claim_id=claim, available_at=now + LEASE, attempts=F("attempts") + 1,
    )
    return result


@transaction.atomic
def acknowledge_mail(claim: str) -> int:
    """Repeated receipts are safe. A reclaimed event never matches an old receipt."""
    batch = DeveloperMailEvent.objects.filter(claim_id=UUID(hex=claim))
    batch.filter(sent_at__isnull=True).update(sent_at=timezone.now())
    return batch.count()
