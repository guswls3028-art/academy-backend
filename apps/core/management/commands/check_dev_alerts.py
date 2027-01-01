# PATH: apps/core/management/commands/check_dev_alerts.py
"""/dev 운영 규칙 평가와 감사 집계. 정기 점검만 운영자 메일을 예약한다."""
from __future__ import annotations

import json
import hashlib
import logging
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Max, Sum
from django.utils import timezone

logger = logging.getLogger(__name__)

USER_INCIDENT_ACTIONS = (
    "user_incident.manual",
    "user_incident.frontend_exception",
    "user_incident.backend_5xx",
)
CRON_AUDIT_ACTION = "cron.check_dev_alerts"
INCIDENT_RETENTION_DAYS = 2
WORK_RECORD_DATE_ALERT_WINDOW_DAYS = 35


class Rule:
    def __init__(self, key: str, label: str, evaluate, severity: str = "warning"):
        self.key = key
        self.label = label
        self.evaluate = evaluate  # callable() -> dict | None
        self.severity = severity


def _exempt_ids() -> list[int]:
    ids = list(getattr(settings, "BILLING_EXEMPT_TENANT_IDS", []) or [])
    owner_id = getattr(settings, "OWNER_TENANT_ID", None)
    if owner_id is not None and owner_id not in ids:
        ids.append(owner_id)
    return ids


# ── 룰 평가자 ──

def rule_expiring_3d():
    from apps.core.models import Program
    today = timezone.localdate()
    qs = (
        Program.objects.exclude(tenant_id__in=_exempt_ids())
        .filter(
            subscription_status="active",
            subscription_expires_at__gte=today,
            subscription_expires_at__lte=today + timedelta(days=3),
        )
        .select_related("tenant")
        .order_by("subscription_expires_at")
    )
    rows = [
        {
            "tenant": p.tenant.code,
            "name": p.tenant.name,
            "expires_at": str(p.subscription_expires_at),
            "days_remaining": p.days_remaining,
        }
        for p in qs[:50]
    ]
    if not rows:
        return None
    return {
        "title": f"⏰ 만료 3일 이내 — {len(rows)}건",
        "rows": rows,
        "total": len(rows),
    }


def rule_overdue_invoices():
    from apps.billing.models import Invoice
    qs = (
        Invoice.objects.filter(status__in=["OVERDUE", "FAILED"])
        .exclude(tenant_id__in=_exempt_ids())
        .select_related("tenant")
        .order_by("-due_date")
    )
    rows = [
        {
            "tenant": inv.tenant.code if inv.tenant else "—",
            "invoice": inv.invoice_number,
            "amount": int(inv.total_amount or 0),
            "due_date": str(inv.due_date) if inv.due_date else "—",
            "status": inv.status,
        }
        for inv in qs[:50]
    ]
    if not rows:
        return None
    total_amount = qs.aggregate(t=Sum("total_amount"))["t"] or 0
    return {
        "title": f"💸 연체/실패 인보이스 — {len(rows)}건 / {int(total_amount):,}원",
        "rows": rows,
        "total": len(rows),
    }


def rule_stale_processing_payments(min_age_minutes: int | None = None):
    """Provider outcome unknown transactions require manual reconciliation."""
    from django.db.models import Q

    from apps.billing.models import PaymentTransaction

    threshold = int(
        min_age_minutes
        if min_age_minutes is not None
        else getattr(settings, "BILLING_PROCESSING_ALERT_MINUTES", 15)
    )
    cutoff = timezone.now() - timedelta(minutes=threshold)
    qs = (
        PaymentTransaction.objects.filter(status="PROCESSING")
        .exclude(tenant_id__in=_exempt_ids())
        .filter(
            Q(processing_started_at__lte=cutoff)
            | Q(processing_started_at__isnull=True, created_at__lte=cutoff)
        )
        .select_related("tenant", "invoice")
        .order_by("processing_started_at", "id")
    )
    total = qs.count()
    rows = [
        {
            "tenant": tx.tenant.code,
            "transaction_id": tx.id,
            "invoice": tx.invoice.invoice_number,
            "started_at": (
                tx.processing_started_at or tx.created_at
            ).isoformat(timespec="seconds"),
        }
        for tx in qs[:50]
    ]
    if not rows:
        return None
    return {
        "title": (
            f"🚨 결제 공급사 결과 확인 필요 — {total}건 "
            f"({threshold}분+ PROCESSING)"
        ),
        "rows": rows,
        "total": total,
    }


def rule_card_reconciliation_required(max_age_hours: int = 24):
    """Alert immediately when provider card state and local state may diverge."""
    from apps.core.models import OpsAuditLog

    since = timezone.now() - timedelta(hours=max_age_hours)
    qs = (
        OpsAuditLog.objects.filter(
            action="billing.card_reconciliation_required",
            created_at__gte=since,
        )
        .select_related("target_tenant")
        .order_by("-created_at")
    )
    total = qs.count()
    rows = [
        {
            "tenant": log.target_tenant.code if log.target_tenant else "—",
            "operation": (log.payload or {}).get("operation", "unknown"),
            "billing_key_id": (log.payload or {}).get("billing_key_id"),
            "at": log.created_at.isoformat(timespec="seconds"),
        }
        for log in qs[:50]
    ]
    if not rows:
        return None
    return {
        "title": f"🚨 카드 공급사 상태 대사 필요 — {total}건",
        "rows": rows,
        "total": total,
    }


def rule_partial_refund_reconciliation_required(max_age_hours: int = 24):
    from apps.core.models import OpsAuditLog

    since = timezone.now() - timedelta(hours=max_age_hours)
    qs = (
        OpsAuditLog.objects.filter(
            action="billing.partial_refund_reconciliation_required",
            created_at__gte=since,
        )
        .select_related("target_tenant")
        .order_by("-created_at")
    )
    total = qs.count()
    rows = [
        {
            "tenant": log.target_tenant.code if log.target_tenant else "—",
            "transaction_id": (log.payload or {}).get("transaction_id"),
            "invoice_id": (log.payload or {}).get("invoice_id"),
            "refunded_amount": (log.payload or {}).get("refunded_amount"),
            "at": log.created_at.isoformat(timespec="seconds"),
        }
        for log in qs[:50]
    ]
    if not rows:
        return None
    return {
        "title": f"🚨 부분환불 회계·구독 대사 필요 — {total}건",
        "rows": rows,
        "total": total,
    }


def rule_audit_failed_24h(threshold: int = 5):
    from apps.core.models import OpsAuditLog
    since = timezone.now() - timedelta(hours=24)
    qs = (
        OpsAuditLog.objects.filter(created_at__gte=since, result="failed")
        .exclude(action__in=[CRON_AUDIT_ACTION, "messaging.queue_ack_failed"])
        .order_by("-created_at")
    )
    count = qs.count()
    if count < threshold:
        return None
    rows = [
        {
            "action": r.action,
            "actor": r.actor_username or "—",
            "summary": r.summary,
            "error": r.error,
            "at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in qs[:20]
    ]
    return {
        "title": f"🔥 24h 실패 작업 {count}건 (임계치 {threshold})",
        "rows": rows,
        "total": count,
    }


def rule_unanswered_inbox(min_age_hours: int = 24):
    """생성된 지 N시간 이상 지난 비공개 지원 티켓과 플랫폼 도입 문의."""
    from apps.core.models import LandingConsultRequest
    from apps.core.services.platform_inbox import PROMO_LEAD_SOURCES, support_reminder_candidates

    since = timezone.now() - timedelta(hours=min_age_hours)
    support_tickets = (
        support_reminder_candidates().filter(created_at__lte=since)
        .select_related("tenant")
        .order_by("-created_at")
    )
    support_total = support_tickets.count()
    rows = [
        {
            "tenant": p.tenant.code if p.tenant else "—",
            "source": "support",
            "inbox_id": p.pk,
            "latest_reply_id": p._latest_reply_id,
            "inbox_tenant_id": p.tenant_id,
            "title": (p.title or "")[:60],
            "at": p.created_at.isoformat() if p.created_at else None,
        }
        for p in support_tickets[:15]
    ]
    owner_tenant_id = getattr(settings, "OWNER_TENANT_ID", None)
    lead_total = 0
    if owner_tenant_id is not None:
        leads = (
            LandingConsultRequest.objects.filter(
                tenant_id=owner_tenant_id,
                source__in=PROMO_LEAD_SOURCES,
                resolved_at__isnull=True,
                created_at__lte=since,
            )
            .select_related("tenant")
            .order_by("-created_at")
        )
        lead_total = leads.count()
        rows.extend(
            {
                "tenant": lead.tenant.code if lead.tenant else "—",
                "source": lead.source,
                "inbox_id": lead.pk,
                "inbox_tenant_id": lead.tenant_id,
                "title": (lead.interest or "도입 문의")[:60],
                "at": lead.created_at.isoformat() if lead.created_at else None,
            }
            for lead in leads[:15]
        )
    if not rows:
        return None
    return {
        "title": f"📬 24h+ 미답변 문의 {support_total + lead_total}건",
        "rows": rows,
        "total": support_total + lead_total,
    }


def _incident_fingerprint(*parts: object) -> str:
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def rule_user_incidents(window_minutes: int | None = None):
    """최근 사용자 오류와 명시적 버그 제보를 PII 없이 묶는다."""
    from apps.core.models import OpsAuditLog

    since = (
        timezone.now() - timedelta(minutes=window_minutes)
        if window_minutes is not None
        else timezone.now() - timedelta(days=INCIDENT_RETENTION_DAYS)
    )
    grouped: dict[str, dict] = {}

    incident_logs = (
        OpsAuditLog.objects.filter(
            action__in=USER_INCIDENT_ACTIONS,
            created_at__gte=since,
        )
        .select_related("target_tenant")
        .order_by("created_at", "id")
    )
    for log in incident_logs.iterator(chunk_size=500):
        payload = log.payload or {}
        tenant = log.target_tenant.code if log.target_tenant else "public"
        route = str(payload.get("route") or "/unknown")[:120]
        if log.action == "user_incident.manual":
            source = "report"
            fingerprint = _incident_fingerprint("manual", log.id)
        else:
            source = (
                "frontend"
                if log.action == "user_incident.frontend_exception"
                else "backend"
            )
            error_name = str(payload.get("error_name") or payload.get("exception_name") or "")
            bucket = int(log.created_at.timestamp() // (15 * 60))
            fingerprint = _incident_fingerprint(
                source,
                log.target_tenant_id,
                payload.get("method") or "",
                route,
                error_name[:100],
                bucket,
            )
        row = grouped.setdefault(
            fingerprint,
            {
                "source": source,
                "fingerprint": fingerprint,
                "tenant_id": log.target_tenant_id,
                "tenant": tenant,
                "route": route,
                "status": payload.get("status"),
                "count": 0,
                "at": log.created_at.isoformat(timespec="seconds"),
            },
        )
        row["count"] += 1
        row["at"] = log.created_at.isoformat(timespec="seconds")

    from apps.domains.community.models import (
        PostEntity,
        platform_support_q,
        support_kind_for_post,
    )

    bug_posts = (
        PostEntity.objects.filter(
            post_type="board",
            status="published",
            created_at__gte=since,
        )
        .filter(platform_support_q())
        .select_related("tenant")
        .order_by("created_at", "id")
    )
    for post in bug_posts.iterator(chunk_size=200):
        if support_kind_for_post(post) != "bug":
            continue
        fingerprint = _incident_fingerprint("bug_post", post.id)
        grouped[fingerprint] = {
            "source": "bug_post",
            "tenant_id": post.tenant_id,
            "tenant": post.tenant.code if post.tenant else "public",
            "route": "/developer/bug",
            "status": None,
            "count": 1,
            "at": post.created_at.isoformat(timespec="seconds"),
        }

    rows = sorted(grouped.values(), key=lambda row: row["at"])
    if not rows:
        return None
    total = sum(int(row["count"]) for row in rows)
    return {
        "title": f"사용자 오류/문제 신고 - {total}건",
        "rows": rows,
        "total": total,
    }


def rule_caption_failures():
    from django.apps import apps
    from django.db.models import Q

    now = timezone.now()
    window = now - timedelta(minutes=30)
    failures = apps.get_model("video", "CaptionJob").objects.filter(
        Q(state="failed", updated_at__gte=window)
        | Q(state__in=["queued", "running"], updated_at__lt=now - timedelta(hours=4, minutes=30),
            updated_at__gte=window - timedelta(hours=4, minutes=30))
    )
    total = failures.count()
    if total < 3:
        return None
    return {
        "title": f"영상 자막 초안 생성 실패 {total}건 (최근 30분)",
        "total": total,
        "rows": list(failures.order_by("-updated_at").values("id", "track__video__tenant_id")[:20]),
    }


def rule_teacher_draft_failures():
    from django.apps import apps

    failures = apps.get_model("ai_domain", "AIJobModel").objects.filter(
        job_type="teacher_draft", status="FAILED", updated_at__gte=timezone.now() - timedelta(minutes=30),
    )
    total = failures.count()
    if total < 3:
        return None
    return {
        "title": f"교사용 AI 초안 생성 실패 {total}건 (최근 30분)",
        "total": total,
        "rows": list(failures.order_by("-updated_at").values("job_id", "tenant_id")[:20]),
    }


def rule_excel_parsing_failures():
    from django.apps import apps
    from apps.shared.utils.excel_workbook import EXCEL_PROCESSING_ERROR

    # Validation errors also end as FAILED. Only count the worker's technical
    # failure message. Overlap the hourly full scan to catch bursts across scans.
    failures = apps.get_model("ai_domain", "AIJobModel").objects.filter(
        job_type="excel_parsing", status="FAILED", error_message=EXCEL_PROCESSING_ERROR,
        completed_at__gte=timezone.now() - timedelta(minutes=90),
    )
    total = failures.count()
    if total < 3:
        return None
    return {
        "title": f"엑셀 명부 처리 오류 {total}건 (최근 90분)",
        "total": total,
        "rows": list(failures.order_by("-completed_at").values("job_id", "tenant_id")[:20]),
    }


def rule_wrong_note_batch_failures():
    from django.apps import apps

    documents = apps.get_model("results", "WrongNotePDF")
    failures = documents.objects.filter(
        batch_id__isnull=False, status="FAILED", updated_at__gte=timezone.now() - timedelta(minutes=30),
    )
    total = failures.count()
    if total < 3:
        return None
    return {
        "title": f"차시 오답노트 출력 실패 {total}건 (최근 30분)",
        "total": total,
        "rows": list(failures.order_by("-updated_at").values("id", "batch_id")[:20]),
    }


def rule_stale_workers(min_age_minutes: int = 5):
    """N분+ heartbeat 미갱신 워커. SQS 워커 process 멈춤 즉시 감지."""
    from apps.core.models import WorkerHeartbeatModel
    from apps.shared.utils.heartbeat import HEARTBEAT_RETENTION_HOURS
    now = timezone.now()
    cutoff = now - timedelta(minutes=min_age_minutes)
    alert_floor = now - timedelta(hours=HEARTBEAT_RETENTION_HOURS)
    stale_workers = (
        WorkerHeartbeatModel.objects.values("name")
        .annotate(last_seen=Max("last_seen_at"))
        .filter(last_seen__lt=cutoff, last_seen__gte=alert_floor)
        .order_by("name")
    )
    total = stale_workers.count()
    rows = []
    for worker in stale_workers[:30]:
        h = (
            WorkerHeartbeatModel.objects.filter(name=worker["name"], last_seen_at=worker["last_seen"])
            .order_by("instance")
            .first()
        )
        rows.append({
            "worker": worker["name"],
            "instance": h.instance if h else "—",
            "last_seen": worker["last_seen"].isoformat(timespec="seconds") if worker["last_seen"] else None,
            "version": (h.version if h else "") or "—",
        })
    if not rows:
        return None
    return {
        "title": f"💔 워커 heartbeat 정지 {total}건 ({min_age_minutes}분+ 미갱신)",
        "rows": rows,
        "total": total,
    }


def rule_circuit_breaker_open():
    """현재 open 상태인 외부 API circuit (in-memory state는 alert에서 안 잡힘 → ops_audit 기반)."""
    from apps.core.models import OpsAuditLog
    # 최근 30분 내 circuit_open 액션 (해소되지 않은 상태)
    since = timezone.now() - timedelta(minutes=30)
    qs = OpsAuditLog.objects.filter(action="circuit.open", created_at__gte=since).order_by("-created_at")
    seen_keys: set[str] = set()
    rows: list[dict] = []
    for log in qs[:50]:
        # summary 형식: "{name} (failures={n})" — name 단위로 첫 등장만 표시
        name = (log.summary or "").split(" ")[0] or "unknown"
        if name in seen_keys:
            continue
        seen_keys.add(name)
        rows.append({
            "circuit": name,
            "at": log.created_at.isoformat(timespec="seconds") if log.created_at else None,
            "summary": (log.summary or "")[:80],
        })
    if not rows:
        return None
    return {
        "title": f"⚡ 외부 API circuit open {len(rows)}개",
        "rows": rows,
        "total": len(rows),
    }


def _balance_rejection_start(since):
    """Overlap the last successful mail scan, not a manual preview or failed run."""
    from apps.core.models import OpsAuditLog
    from django.utils.dateparse import parse_datetime

    previous = (
        OpsAuditLog.objects.filter(
            action=CRON_AUDIT_ACTION, result="success", payload__dry_run=False,
            payload__balance_scan_started_at__isnull=False,
        )
        .order_by("-created_at", "-pk")
        .values_list("payload__balance_scan_started_at", flat=True)
        .first()
    )
    # sent_at is the claim time. Include work still awaiting its provider response
    # at the previous scan. Bootstrap across scheduler delays without replaying
    # the entire history. Never split a minute at the left edge of the scan.
    start = (parse_datetime(previous) - timedelta(minutes=30)
             if previous else timezone.now() - timedelta(hours=12))
    return min(since, start).replace(second=0, microsecond=0)


def rule_messaging_delivery_health(window_minutes: int = 30, *, catch_up=False):
    """Report balance risk, worker dependency failures and failed queue acknowledgements."""
    from django.db.models import Q
    from django.db.models.functions import TruncMinute

    from apps.core.models import OpsAuditLog
    from apps.domains.messaging.models import NotificationLog
    from apps.domains.messaging.services.solapi_client import get_alert_balance

    since = timezone.now() - timedelta(minutes=window_minutes)
    rejection_start = _balance_rejection_start(since) if catch_up else since
    failure_groups = (
        NotificationLog.objects.filter(
            Q(failure_reason="provider_not_enough_balance") | Q(failure_reason__icontains="NotEnoughBalance"),
            sent_at__gte=rejection_start,
            status__in=["failed", "retryable_failed", "ambiguous"],
        )
        .values("source_tenant__code", "tenant__code", "status", minute=TruncMinute("sent_at"))
        .annotate(count=Count("id"))
        .order_by("minute", "source_tenant__code", "tenant__code", "status")
    )
    rows = [
        {
            "tenant": row["source_tenant__code"] or row["tenant__code"] or "unknown",
            "state": row["status"],
            "count": row["count"],
            "rejected_at": row["minute"].isoformat(),
        }
        for row in failure_groups
    ]

    import_failures = (
        NotificationLog.objects.filter(
            sent_at__gte=since, message_mode="alimtalk", status="retryable_failed",
            failure_reason__icontains="No module named",
        )
        .exclude(business_idempotency_key="")
        .values("source_tenant__code", "tenant__code")
        .annotate(count=Count("business_idempotency_key", distinct=True))
        .filter(count__gte=2)
        .order_by("source_tenant__code", "tenant__code")
    )
    rows.extend(
        {"tenant": row["source_tenant__code"] or row["tenant__code"] or "unknown",
         "state": "worker_dependency_failure", "count": row["count"], "window_minutes": window_minutes}
        for row in import_failures
    )

    # Revocation and cancellation are expected terminal decisions. Only
    # repeated technical failures on different copies need intervention.
    observer_failures = NotificationLog.objects.filter(
        sent_at__gte=since, message_mode="alimtalk", origin_type="messaging_observer",
        status="retryable_failed",
    ).exclude(business_idempotency_key="").aggregate(
        jobs=Count("business_idempotency_key", distinct=True),
    )["jobs"]
    if observer_failures >= 2:
        rows.insert(0, {"state": "observer_delivery_retry_failed", "count": observer_failures,
                        "window_minutes": window_minutes})

    failed_ack_jobs = OpsAuditLog.objects.filter(
        action="messaging.queue_ack_failed", result="failed", created_at__gte=since,
    ).aggregate(jobs=Count("payload__job", distinct=True))["jobs"]
    if failed_ack_jobs >= 2:
        rows.insert(0, {"state": "messaging_queue_ack_failed", "count": failed_ack_jobs,
                        "window_minutes": window_minutes})

    from apps.domains.attendance.models import ClassAttendanceAlertRun

    failed_class_dates = ClassAttendanceAlertRun.objects.filter(
        due_at__gte=since, completed_at__isnull=True,
    ).exclude(error="").count()
    if failed_class_dates >= 2:
        rows.insert(0, {"state": "class_attendance_admission_failed", "count": failed_class_dates,
                        "window_minutes": window_minutes})

    threshold = Decimal(
        str(getattr(settings, "MESSAGING_PROVIDER_LOW_BALANCE_ALERT_THRESHOLD", 10_000))
    )
    try:
        snapshot = get_alert_balance()
        if snapshot is None:
            rows.append({"provider_balance_check": "client_unavailable"})
        else:
            balance, recharge_floor = snapshot
            # Keep the configured warning when refill is off or cannot be verified.
            if balance < threshold and (recharge_floor is None or balance <= recharge_floor):
                rows.append(
                    {
                        "provider_balance": str(balance),
                        "alert_threshold": str(min(threshold, recharge_floor) if recharge_floor else threshold),
                    }
                )
    except (InvalidOperation, TypeError, ValueError):
        rows.append({"provider_balance_check": "invalid_response"})
    except Exception as exc:
        logger.warning("Solapi balance check failed (%s)", type(exc).__name__)
        rows.append({"provider_balance_check": "request_failed"})

    if not rows:
        return None
    return {
        "title": f"📨 알림톡 발송 상태 확인 필요 — {len(rows)}건",
        "rows": rows,
        "total": sum(int(row.get("count", 1)) for row in rows),
        "repeated_failures": {
            key: count
            for key, count in (
                ("messaging_queue_ack_failed", failed_ack_jobs),
                ("observer_delivery_retry_failed", observer_failures),
                ("class_attendance_admission_failed", failed_class_dates),
            )
            if count >= 2
        },
    }


def rule_work_record_date_anomalies(
    *,
    window_days: int = WORK_RECORD_DATE_ALERT_WINDOW_DAYS,
    distinct_staff_threshold: int = 2,
):
    """Flag reviewable date concentration without changing payroll facts."""
    from apps.core.models import OpsAuditLog
    from apps.domains.staffs.models import WorkRecord

    since = timezone.now() - timedelta(days=window_days)
    groups: dict[tuple[int, date], dict[int, dict]] = {}
    audits = (
        OpsAuditLog.objects.filter(
            action__in=(
                "staff.work_record_created",
                "staff.work_record_updated",
            ),
            target_tenant_id__isnull=False,
            created_at__gte=since,
        )
        .order_by("created_at", "id")
        .values("action", "target_tenant_id", "payload")
    )
    for audit in audits.iterator(chunk_size=500):
        payload = audit["payload"] or {}
        if payload.get("source") != "payroll_manager_manual":
            continue
        try:
            record_id = int(payload["work_record_id"])
        except (KeyError, TypeError, ValueError):
            continue
        if audit["action"] == "staff.work_record_created":
            try:
                selected_date = date.fromisoformat(str(payload["date"]))
                created_local_date = date.fromisoformat(
                    str(payload["created_local_date"])
                )
                new_staff_id = int(payload["staff_id"])
            except (KeyError, TypeError, ValueError):
                continue
            if selected_date.day != 1 or selected_date == created_local_date:
                continue
            evidence = {
                "action": "created",
                "work_record_id": record_id,
                "old_date": None,
                "new_date": str(selected_date),
                "old_staff_id": None,
                "new_staff_id": new_staff_id,
            }
        else:
            fields = set(payload.get("fields") or [])
            if not fields & {"date", "staff"}:
                continue
            old = payload.get("old") or {}
            new = payload.get("new") or {}
            try:
                old_date = date.fromisoformat(str(old["date"]))
                selected_date = date.fromisoformat(str(new["date"]))
                old_staff_id = int(old["staff"])
                new_staff_id = int(new["staff"])
            except (KeyError, TypeError, ValueError):
                continue
            if selected_date.day != 1:
                continue
            if old_date == selected_date and old_staff_id == new_staff_id:
                continue
            evidence = {
                "action": "updated",
                "work_record_id": record_id,
                "old_date": str(old_date),
                "new_date": str(selected_date),
                "old_staff_id": old_staff_id,
                "new_staff_id": new_staff_id,
            }
        groups.setdefault(
            (int(audit["target_tenant_id"]), selected_date),
            {},
        )[record_id] = evidence

    rows: list[dict] = []
    for (tenant_id, selected_date), candidate_evidence in sorted(groups.items()):
        current_records = list(
            WorkRecord.objects.filter(
                tenant_id=tenant_id,
                id__in=candidate_evidence,
                date=selected_date,
            )
            .order_by("id")
            .values("id", "staff_id")
        )
        distinct_staff = len({row["staff_id"] for row in current_records})
        if distinct_staff < distinct_staff_threshold:
            continue
        record_ids = [row["id"] for row in current_records]
        evidence = [candidate_evidence[record_id] for record_id in record_ids]
        rows.append(
            {
                "tenant_id": tenant_id,
                "selected_date": str(selected_date),
                "distinct_staff": distinct_staff,
                "record_count": len(record_ids),
                "work_record_ids": record_ids,
                "evidence": evidence,
            }
        )

    if not rows:
        return None
    return {
        "title": "🚨 근무기록 날짜 검토 필요 — 월초 날짜 집중",
        "rows": rows,
        "total": sum(row["record_count"] for row in rows),
    }


RULES: list[Rule] = [
    Rule("user_incidents", "사용자 오류/문제 신고", rule_user_incidents, "danger"),
    Rule(
        "work_record_date_anomalies",
        "근무기록 날짜 검토 필요",
        rule_work_record_date_anomalies,
        "danger",
    ),
    Rule(
        "messaging_delivery_health",
        "알림톡 공급자 잔액/재시도",
        rule_messaging_delivery_health,
        "danger",
    ),
    Rule("expiring_3d", "만료 3일 이내", rule_expiring_3d, "warning"),
    Rule("overdue_invoices", "연체/실패 인보이스", rule_overdue_invoices, "danger"),
    Rule(
        "stale_processing_payments",
        "장기 PROCESSING 결제",
        rule_stale_processing_payments,
        "danger",
    ),
    Rule(
        "card_reconciliation_required",
        "카드 공급사 상태 대사 필요",
        rule_card_reconciliation_required,
        "danger",
    ),
    Rule(
        "partial_refund_reconciliation_required",
        "부분환불 회계·구독 대사 필요",
        rule_partial_refund_reconciliation_required,
        "danger",
    ),
    Rule("audit_failed_24h", "24h 실패 작업 임계 초과", rule_audit_failed_24h, "danger"),
    Rule("unanswered_inbox", "24h+ 미답변 문의", rule_unanswered_inbox, "warning"),
    Rule("stale_workers", "워커 heartbeat 정지", rule_stale_workers, "danger"),
    Rule("wrong_note_batch_failures", "차시 오답노트 출력 반복 실패", rule_wrong_note_batch_failures, "danger"),
    Rule("caption_failures", "영상 자막 반복 실패", rule_caption_failures, "danger"),
    Rule("teacher_draft_failures", "교사용 AI 초안 반복 실패", rule_teacher_draft_failures, "danger"),
    Rule("excel_parsing_failures", "엑셀 명부 처리 오류 반복", rule_excel_parsing_failures, "danger"),
    Rule("circuit_open", "외부 API circuit open", rule_circuit_breaker_open, "danger"),
]


def _record_cron_invocation(
    opts: dict,
    *,
    result: str,
    error: str = "",
    details: dict | None = None,
) -> None:
    """Scheduled/manual command 실행 결과를 /dev 감사 로그에 남긴다."""
    try:
        from apps.core.models import OpsAuditLog

        selected_rules = list(opts.get("rule") or [])
        payload = {
            "rules": selected_rules or ["all"],
            "dry_run": bool(opts.get("dry_run")),
        }
        payload.update(details or {})
        summary = "운영 점검 완료" if result == "success" else "운영 점검 실패"
        counts = payload.get("rule_counts", {})
        findings = [f"{rule.label} {counts[rule.key]}건" for rule in RULES if rule.key in counts]
        if findings:
            summary += " · " + " · ".join(findings)
        elif result == "success":
            summary += " · 발견 사항 없음"
        OpsAuditLog.objects.create(
            action=CRON_AUDIT_ACTION,
            summary=summary[:255],
            payload=payload,
            result=result,
            error=error[:255],
        )
    except Exception as exc:
        raise CommandError(
            f"check_dev_alerts invocation audit failed ({type(exc).__name__})"
        ) from None


# ── Command ──

class Command(BaseCommand):
    help = "운영 상태를 점검하고 결과를 감사 로그에 기록합니다."

    def add_arguments(self, parser):
        parser.add_argument("--queue-mail", action="store_true", help="운영자에게 보낼 경보를 등록합니다.")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="점검 실행을 모의 실행으로 표시합니다. 검사 결과는 감사 로그에 남습니다.",
        )
        parser.add_argument(
            "--silent",
            action="store_true",
            help="무경고 출력을 생략하고 경고는 규칙 키와 건수만 출력.",
        )
        parser.add_argument(
            "--rule",
            action="append",
            default=[],
            help="이 옵션을 반복하면 해당 룰만 평가 (기본: 전체).",
        )

    def handle(self, *args, **opts):
        try:
            details, failures = self._handle(*args, **opts)
        except CommandError as exc:
            _record_cron_invocation(opts, result="failed", error=str(exc))
            raise
        except Exception as exc:
            error = f"check_dev_alerts failed ({type(exc).__name__})"
            _record_cron_invocation(opts, result="failed", error=error)
            raise CommandError(error) from None
        if failures:
            error = "; ".join(failures)
            _record_cron_invocation(opts, result="failed", error=error, details=details)
            raise CommandError(error)
        _record_cron_invocation(opts, result="success", details=details)

    def _handle(self, *args, **opts):
        silent = opts["silent"]
        only = set(opts["rule"] or [])
        if only - {rule.key for rule in RULES}:
            raise CommandError("Unknown alert rule selection")
        rules = [rule for rule in RULES if not only or rule.key in only]

        failures: list[str] = []
        triggered: list[tuple[Rule, dict]] = []
        queue_mail = opts["queue_mail"] and not opts["dry_run"]
        scan = {}
        for rule in rules:
            try:
                if queue_mail and rule.key == "messaging_delivery_health":
                    scan["balance_scan_started_at"] = timezone.now().isoformat()
                    result = rule.evaluate(catch_up=True)
                else:
                    result = rule.evaluate()
            except Exception as exc:
                error = f"Rule {rule.key} evaluation failed ({type(exc).__name__})"
                logger.warning(error)
                failures.append(error)
                continue
            if result:
                triggered.append((rule, result))

        if queue_mail:
            from apps.core.services.developer_mail import queue_alerts

            queue_alerts(triggered)

        for rule, data in triggered:
            if silent:
                self.stdout.write(f"[{rule.key}] rows={len(data.get('rows') or [])}")
                continue
            self.stdout.write(self.style.WARNING(f"\n[{rule.key}] {data.get('title')}"))
            for row in (data.get("rows") or [])[:10]:
                self.stdout.write("  " + json.dumps(row, ensure_ascii=False))

        if not triggered and not silent and not failures:
            self.stdout.write(
                self.style.SUCCESS(
                    "All clear — no rules triggered."
                )
            )
        details = {
            **scan,
            "delivery_status": "not_attempted",
            "triggered_rule_count": len(triggered),
            "rule_counts": {
                rule.key: data.get("total", len(data.get("rows") or []))
                for rule, data in triggered
            },
            "repeated_failures": {
                key: count
                for rule, data in triggered
                if rule.key == "messaging_delivery_health"
                for key, count in data.get("repeated_failures", {}).items()
            },
        }
        return details, failures
