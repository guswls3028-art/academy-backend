"""Verify support intake and mail receipts inside one rollback-only development transaction."""
from uuid import uuid4

from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.management.commands.verify_development_wrong_notes import check_boundary
from apps.core.models import DeveloperMailEvent, PlatformPushOutbox, Tenant, TenantMembership, User
from apps.core.services.developer_mail import acknowledge_mail, claim_mail
from apps.domains.community.api.views.support_ticket_views import SupportTicketListCreateView
from apps.domains.community.models import PostEntity


def _exercise_delivery(events):
    from scripts.v1.send_developer_mail import open_details, render, transport_key

    ids = list(events.values_list("pk", flat=True))
    expected = {"feedback": 1, "design": 1}
    first = claim_mail(only_ids=ids)
    if first.get("counts") != expected or claim_mail(only_ids=ids):
        raise CommandError("Developer mail reservation was missing or duplicated")

    # No external publish. Simulate a lost response and then the adapter's successful receipt.
    events.update(available_at=timezone.now())
    private, public = transport_key()
    retry = claim_mail(only_ids=ids, public_key=public)
    if "QA feedback" in str(retry):
        raise CommandError("Developer mail exposed content in Run Command output")
    details = open_details(private, retry["claim"], retry["sealed"])
    _, body = render(retry["counts"], details)
    if "QA feedback" not in body or "홈페이지 디자인 요청" not in body or body.count("│ QA") != 2:
        raise CommandError("Developer mail did not render the original questions")
    if retry.get("counts") != expected or acknowledge_mail(first["claim"]) != 0:
        raise CommandError("Developer mail retry accepted a stale receipt")
    if acknowledge_mail(retry["claim"]) != 2 or acknowledge_mail(retry["claim"]) != 2:
        raise CommandError("Developer mail acknowledgement was not idempotent")
    if events.filter(sent_at__isnull=False, attempts=2).count() != 2 or claim_mail(only_ids=ids):
        raise CommandError("Developer mail sent state not preserved")


def run(*, release, production_database):
    check_boundary(release, production_database)
    code = f"qa-mail-{uuid4().hex}"
    post_ids = []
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
                    {"type": "feedback", "subject": subject, "content": "QA", "idempotency_key": key},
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
            _exercise_delivery(events)
            transaction.set_rollback(True)
    finally:
        if (
            Tenant.objects.filter(code=code).exists()
            or User.objects.filter(username=code).exists()
            or PostEntity.objects.filter(pk__in=post_ids).exists()
            or PlatformPushOutbox.objects.filter(kind="feedback", item_id__in=post_ids).exists()
            or DeveloperMailEvent.objects.filter(kind__in=("feedback", "design"), key__in=map(str, post_ids)).exists()
        ):
            raise CommandError("Developer mail development rollback left residue")
