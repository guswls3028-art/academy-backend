"""Verify support intake and mail receipts inside one rollback-only development transaction."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.core.management.base import CommandError
from django.db import transaction
from django.test import override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.landing.views_consult import LandingConsultPublicView, PROMO_PRIVACY_POLICY_VERSION
from apps.core.management.commands.verify_development_wrong_notes import check_boundary
from apps.core.models import (
    DeveloperMailEvent, LandingConsultRequest, OpsAuditLog, PlatformPushOutbox, Tenant, TenantMembership, User,
)
from apps.core.services.developer_mail import acknowledge_mail, claim_mail
from apps.domains.community.api.views.support_ticket_views import SupportTicketListCreateView
from apps.domains.community.models import CommunityNotification, PostEntity, PostReply


def _exercise_delayed_rejections(tenant):
    from apps.core.management.commands.check_dev_alerts import CRON_AUDIT_ACTION, RULES
    from apps.core.services.developer_mail import _health_key, queue_alerts
    from apps.domains.messaging.models import NotificationLog
    from scripts.v1.send_developer_mail import open_details, render, transport_key

    now = timezone.now()
    at = now - timedelta(minutes=70)
    OpsAuditLog.objects.create(
        action=CRON_AUDIT_ACTION,
        payload={"balance_scan_started_at": (now - timedelta(hours=3)).isoformat(), "dry_run": False},
    )
    for _ in range(4):
        log = NotificationLog.objects.create(
            tenant=tenant, message_mode="alimtalk", status="failed", failure_reason="provider_not_enough_balance",
        )
        NotificationLog.objects.filter(pk=log.pk).update(sent_at=at)
    rule = next(r for r in RULES if r.key == "messaging_delivery_health")
    result = rule.evaluate(catch_up=True) or {}
    rows = [row for row in result.get("rows", []) if row.get("tenant") == tenant.code]
    if len(rows) != 1 or rows[0]["count"] != 4:
        raise CommandError("Developer mail missed a delayed rejection batch")
    key = _health_key(timezone.localdate().isoformat(), rows[0])
    for _ in range(2):
        queue_alerts([(rule, {"rows": rows})])
    event = DeveloperMailEvent.objects.get(kind=rule.key, key=key)
    private, public = transport_key()
    batch = claim_mail(only_ids=[event.pk], public_key=public)
    details = open_details(private, batch["claim"], batch["sealed"])
    _, body = render(batch["counts"], details)
    if (timezone.localtime(at).strftime("%Y-%m-%d %H:%M") not in body
            or "누적 4건" not in body or tenant.code in body or acknowledge_mail(batch["claim"]) != 1):
        raise CommandError("Developer mail rejection receipt mismatch")
    return event.pk


def _exercise_reminders(tenant, post_id):
    from apps.core.management.commands.check_dev_alerts import rule_messaging_delivery_health
    from apps.core.services.platform_inbox import acknowledge_support_reminder, support_reminder_candidates
    from apps.domains.messaging.services import solapi_client

    thread = support_reminder_candidates().filter(tenant=tenant, pk=post_id)
    if not thread.exists():
        raise CommandError("Missing support reminder before acknowledgement")
    target = dict(tenant_id=tenant.pk, post_id=post_id, latest_reply_id=0)
    audit = acknowledge_support_reminder(**target)
    if thread.exists() or acknowledge_support_reminder(**target).pk != audit.pk:
        raise CommandError("Support reminder acknowledgement was lost or duplicated")
    if PostReply.objects.filter(post_id=post_id).exists():
        raise CommandError("Reminder acknowledgement posted a reply")

    with (override_settings(MESSAGING_PROVIDER_LOW_BALANCE_ALERT_THRESHOLD=10_000),
          patch.object(solapi_client, "get_alert_balance") as read):
        for amount, floor, expected in (("800", None, "10000"), ("800", 200, None), ("200", 200, "200")):
            read.return_value = (Decimal(amount), floor)
            result = rule_messaging_delivery_health() or {}
            thresholds = [row["alert_threshold"] for row in result.get("rows", []) if "provider_balance" in row]
            if thresholds != ([] if expected is None else [expected]):
                raise CommandError("Unexpected provider balance warning")
        read.return_value = (Decimal("800"), 200)
        return _exercise_delayed_rejections(tenant)


def _exercise_inbox(factory, tenant, teacher, post_ids, lead_id):
    owner = User.objects.create_user(username=f"{tenant.code}-owner", tenant=tenant)
    TenantMembership.ensure_active(tenant=tenant, user=owner, role="owner")
    if owner.is_superuser or teacher.is_superuser:
        raise CommandError("Developer inbox QA cannot use a superuser")

    def call(method, path, user, data, expected=200):
        request = getattr(factory, method)(path, data, format="json")
        request.tenant = tenant
        force_authenticate(request, user=user)
        route = resolve(path)
        response = route.func(request, **route.kwargs)
        if response.status_code != expected:
            raise CommandError(f"Developer inbox {route.url_name} expected {expected}, got {response.status_code}")
        return response.data

    inbox = "/api/v1/community/platform/inbox/"
    filters = {"q": tenant.code, "status": "open", "ordering": "oldest", "page_size": 1}
    call("get", inbox, teacher, filters, 403)
    page = call("get", inbox, owner, filters)
    if page["count"] != 3 or [(r["source"], r["id"]) for r in page["results"]] != [("support", post_ids[0])]:
        raise CommandError("Developer inbox did not show the oldest open ticket")

    replies = f"{inbox}{post_ids[0]}/replies/"
    answer = {"content": "QA answer", "idempotency_key": tenant.code}
    call("post", replies, teacher, answer, 403)
    saved = call("post", replies, owner, answer, 201)
    if call("post", replies, owner, answer)["id"] != saved["id"]:
        raise CommandError("Developer inbox reply retry created a duplicate")
    tickets = call("get", "/api/v1/community/support/", teacher, {"type": "feedback"})
    original = next(row for row in tickets["results"] if row["id"] == post_ids[0])
    if original["status"] != "resolved" or [r["content"] for r in original["replies"]] != [answer["content"]]:
        raise CommandError("Teacher did not receive the saved operator reply")

    lead = f"{inbox}leads/{lead_id}/"
    update = {"expected_status": "open", "expected_admin_memo": "", "status": "resolved", "admin_memo": "QA private"}
    call("patch", lead, teacher, update, 403)
    call("patch", lead, owner, update)
    call("patch", lead, owner, {**update, "admin_memo": "QA stale"}, 409)
    checked = call("get", inbox, owner, {**filters, "type": "contact", "status": "resolved"})
    if checked["count"] != 1 or [(r["id"], r["admin_memo"]) for r in checked["results"]] != [(lead_id, "QA private")]:
        raise CommandError("Developer inbox lost the saved contact status or memo")
    actions = OpsAuditLog.objects.filter(target_tenant=tenant, actor_user=owner, action__startswith="inbox.")
    if sorted(actions.values_list("action", flat=True)) != ["inbox.lead_update", "inbox.reply"]:
        raise CommandError("Developer inbox audit was missing or duplicated")


def _exercise_delivery(events):
    from scripts.v1.send_developer_mail import open_details, render, transport_key

    ids = list(events.values_list("pk", flat=True))
    expected = {"feedback": 1, "design": 1, "contact": 1}
    first = claim_mail(only_ids=ids)
    if first.get("counts") != expected or claim_mail(only_ids=ids):
        raise CommandError("Developer mail reservation was missing or duplicated")

    # No external publish. Simulate a lost response and then the adapter's successful receipt.
    events.update(available_at=timezone.now())
    private, public = transport_key()
    retry = claim_mail(only_ids=ids, public_key=public)
    contacts = ("QA applicant", "010-0000-0000", "qa@example.test")
    if any(value in str(retry) for value in (*contacts, "QA feedback")):
        raise CommandError("Developer mail exposed content in Run Command output")
    details = open_details(private, retry["claim"], retry["sealed"])
    subject, body = render(retry["counts"], details)
    if "QA feedback" not in body or "홈페이지 디자인 요청" not in body or body.count("│ QA") != 2:
        raise CommandError("Developer mail did not render the original questions")
    if any(value not in body or value in subject for value in contacts) or any(
        value in body for value in ("qa-secret", "123456", "QA private", "QA answer")
    ):
        raise CommandError("Developer mail contact or credential rendering failed")
    if retry.get("counts") != expected or acknowledge_mail(first["claim"]) != 0:
        raise CommandError("Developer mail retry accepted a stale receipt")
    if acknowledge_mail(retry["claim"]) != len(ids) or acknowledge_mail(retry["claim"]) != len(ids):
        raise CommandError("Developer mail acknowledgement was not idempotent")
    if events.filter(sent_at__isnull=False, attempts=2).count() != len(ids) or claim_mail(only_ids=ids):
        raise CommandError("Developer mail sent state not preserved")


def run(*, release, production_database):
    check_boundary(release, production_database)
    code = f"qa-mail-{uuid4().hex}"
    post_ids = []
    lead_id = None
    rejection_event_id = None
    try:
        with transaction.atomic():
            tenant = Tenant.objects.create(code=code, name="QA Mail")
            user = User.objects.create_user(username=code, tenant=tenant)
            TenantMembership.ensure_active(tenant=tenant, user=user, role="teacher")
            factory = APIRequestFactory()
            submit = SupportTicketListCreateView.as_view()

            def post(subject, expected, key=None):
                request = factory.post(
                    "/api/v1/community/support/",
                    {"type": "feedback", "subject": subject, "content": "QA 비밀번호: qa-secret", "idempotency_key": key},
                    format="json",
                )
                request.tenant = tenant
                force_authenticate(request, user=user)
                response = submit(request)
                if response.status_code != expected:
                    raise CommandError("Developer mail synthetic support submission failed")
                return response.data["id"]

            post_ids.append(post("QA feedback", 201))
            post_ids.append(post("[홈페이지 디자인 요청]", 201, code))
            if post("[홈페이지 디자인 요청]", 200, code) != post_ids[1]:
                raise CommandError("Developer mail support retry created another ticket")
            events = DeveloperMailEvent.objects.filter(tenant=tenant)
            if set(events.values_list("kind", "key")) != {("feedback", str(post_ids[0])), ("design", str(post_ids[1]))}:
                raise CommandError("Developer mail source mismatch")
            if PlatformPushOutbox.objects.filter(kind="feedback", item_id__in=post_ids).count() != 2:
                raise CommandError("Developer mail smoke lost the existing push events")
            # Route only this process's synthetic submissions to the disposable tenant.
            with override_settings(OWNER_TENANT_ID=tenant.pk):
                request = factory.post("/api/v1/core/landing/consult/", {
                    "source": "promo-contact", "name": "QA applicant", "phone": "010-0000-0000",
                    "message": "문의 qa@example.test 인증번호 123456", "privacy_agreed": True,
                    "privacy_policy_version": PROMO_PRIVACY_POLICY_VERSION,
                }, format="json")
                request.tenant = tenant
                response = LandingConsultPublicView.as_view()(request)
                if response.status_code != 201 or not response.data.get("id"):
                    raise CommandError("Developer mail synthetic contact submission failed")
                lead_id = response.data["id"]
                if not events.filter(kind="contact", key=str(lead_id)).exists():
                    raise CommandError("Developer mail contact event missing")
                _exercise_inbox(factory, tenant, user, post_ids, lead_id)
                _exercise_delivery(events)
                rejection_event_id = _exercise_reminders(tenant, post_ids[1])
            transaction.set_rollback(True)
    finally:
        if (
            Tenant.objects.filter(code=code).exists()
            or DeveloperMailEvent.objects.filter(pk=rejection_event_id).exists()
            or User.objects.filter(username__in=(code, f"{code}-owner")).exists()
            or OpsAuditLog.objects.filter(actor_username=f"{code}-owner").exists()
            or PostEntity.objects.filter(pk__in=post_ids).exists()
            or PostReply.objects.filter(post_id__in=post_ids).exists()
            or CommunityNotification.objects.filter(tenant__code=code).exists()
            or (lead_id is not None and (
                LandingConsultRequest.objects.filter(pk=lead_id).exists()
                or PlatformPushOutbox.objects.filter(kind="contact", item_id=lead_id).exists()
                or DeveloperMailEvent.objects.filter(kind="contact", key=str(lead_id)).exists()
            ))
            or PlatformPushOutbox.objects.filter(kind="feedback", item_id__in=post_ids).exists()
            or DeveloperMailEvent.objects.filter(kind__in=("feedback", "design"), key__in=map(str, post_ids)).exists()
        ):
            raise CommandError("Developer mail development rollback left residue")
