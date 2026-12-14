"""Operational state audit records, isolated from business writers."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
from uuid import uuid4

from django.db import connection
from django.utils import timezone

from apps.core.models import OpsAuditLog
from apps.support.progress.state_detector_dependencies import RULE, InspectionFailure, inspect_session_exam_state

TRANSITION_ACTION = "monitor.state_integrity.transition"
CHECK_ACTION = "monitor.state_integrity.check"


def _lock_key(tenant_id):
    return int.from_bytes(hashlib.sha256(f"{RULE}:{tenant_id}".encode()).digest()[:8], "big", signed=True)


@contextmanager
def _exclusive_monitor(tenant_id):
    # Serialize the read-only snapshot, comparison and audit insert per tenant and rule.
    # No product row is locked. PostgreSQL is required for cross-process dedup.
    if connection.vendor != "postgresql" or connection.in_atomic_block:
        raise InspectionFailure("postgresql_autocommit_required")
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [_lock_key(tenant_id)])
        if not cursor.fetchone()[0]:
            raise InspectionFailure("monitor_busy")
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [_lock_key(tenant_id)])


def public_report(report):
    # Keep the former CLI field readable without claiming delivery.
    public = {key: value for key, value in report.items() if not key.startswith("_")}
    return {**public, "delivery_status": "not_attempted"}


def _receipt(tenant_id, report, *, event=None):
    payload = {**public_report(report), "audit_status": "recorded"}
    if event:
        payload.update(event=event, event_id=uuid4().hex, finding_subjects=report["_finding_subjects"])
    try:
        OpsAuditLog.objects.create(
            action=TRANSITION_ACTION if event else CHECK_ACTION,
            target_tenant_id=tenant_id,
            summary="State detector " + (event or "inspection"),
            result="failed" if report["inspection_status"] == "failed" else "success",
            payload=payload,
        )
    except Exception as exc:
        report["audit_status"] = "failed"
        report["errors"].append("audit_error:" + type(exc).__name__)
        return report
    report["audit_status"] = "recorded"
    if event:
        report.update(event=event, event_id=payload["event_id"])
    return report


def _process_observation(report, *, tenant_id):
    if report["inspection_status"] != "complete":
        return _receipt(tenant_id, report)
    # A legacy transition records the observation even if its external delivery
    # never completed. No historical row needs reconciliation or modification.
    previous = (
        OpsAuditLog.objects.filter(action=TRANSITION_ACTION, target_tenant_id=tenant_id, payload__rule=RULE)
        .order_by("-id")
        .values_list("payload", flat=True)
        .first()
    )
    if previous and previous["state"] == "contradiction":
        subjects = previous.get("finding_subjects")
        if not subjects or not set(subjects).issubset(report["_covered_subjects"]):
            report.update(inspection_status="failed", state="unknown")
            report["errors"].append("previous_subject_missing")
            return _receipt(tenant_id, report)
    if previous and previous["state"] == report["state"] and previous["fingerprint"] == report["fingerprint"]:
        report.update(audit_status="suppressed", event=previous["event"], event_id=previous["event_id"])
        return report
    if not previous and report["state"] == "healthy":
        report["audit_status"] = "not_required"
        return report
    if report["state"] == "healthy":
        event = "recovered"
    elif previous and previous["state"] == "contradiction":
        event = "changed"
    else:
        event = "opened"
    return _receipt(tenant_id, report, event=event)


def run_state_detector(*, tenant_id, dry_run=False, limit=200):
    report = None
    try:
        if dry_run:
            report = inspect_session_exam_state(tenant_id=tenant_id, limit=limit, now=timezone.now())
            report["audit_status"] = "not_attempted"
            return public_report(report)
        if isinstance(tenant_id, bool) or not isinstance(tenant_id, int) or tenant_id <= 0:
            raise InspectionFailure("tenant_required")
        with _exclusive_monitor(tenant_id):
            report = inspect_session_exam_state(tenant_id=tenant_id, limit=limit, now=timezone.now())
            # Unknown tenant must not become a ledger FK or default tenant.
            if "tenant_not_found" in report["errors"]:
                report["audit_status"] = "not_attempted"
            else:
                report = _process_observation(report, tenant_id=tenant_id)
    except InspectionFailure as exc:
        report = report or {"rule": RULE, "state": "unknown", "finding_count": 0, "errors": []}
        report.update(inspection_status="failed", audit_status="not_attempted")
        report["errors"].append(str(exc))
    except Exception as exc:
        report = report or {"rule": RULE, "state": "unknown", "finding_count": 0, "errors": []}
        report["inspection_status"] = "failed"
        report.setdefault("audit_status", "not_attempted")
        report["errors"].append("monitor_error:" + type(exc).__name__)
    return public_report(report)
