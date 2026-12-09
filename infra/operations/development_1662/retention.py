"""Read-only check of the original 58 shared receipts, before or after source retirement."""

import argparse
import hashlib
import json
import os
from pathlib import Path

from .review_evidence import load_plan


PRIMARY = 1662
CROSS = 1663
SOURCE_CODE = "qa-ymath-realuse-fe-48111009694-1-0096c1308f17"
CROSS_CODE = "qa-ymath-realuse-fe-48111009694-1-b37fa472c8b8"
RELEASE = "sha-bece8b04f01e2c8f03519bef90ddcaa956022a33-run-48025952860-1"


class RetentionMismatch(ValueError):
    """Only controlled reason codes may leave the isolated runtime."""


def fingerprint(rows):
    raw = json.dumps(list(rows), sort_keys=True, default=str, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def compare_receipts(keep, owner_id, *, retired):
    from django.db.models import Q

    from apps.domains.messaging.models import NotificationLog
    from apps.domains.messaging.selectors import notification_logs_for_business_tenant
    from apps.domains.messaging.views.log_views import _alimtalk_logs_for_business_tenant

    expected_ids = keep["original_links"]["common_terminal_receipt_ids"]
    receipts = NotificationLog.objects.exclude(tenant_id=PRIMARY).filter(
        Q(source_tenant_id=PRIMARY) | Q(retired_source_tenant_id=PRIMARY)
    ).order_by("pk")
    # Match IDs and attribution before retrieving any receipt contents.
    ids = list(receipts.values_list("pk", flat=True))
    if len(ids) != 58 or ids != expected_ids or fingerprint(ids) != keep["common_receipt_ids_sha256"]:
        raise RetentionMismatch("receipt_identity_changed")
    origin = {"source_tenant_id": None, "retired_source_tenant_id": PRIMARY} if retired else {
        "source_tenant_id": PRIMARY, "retired_source_tenant_id": None
    }
    if receipts.exclude(tenant_id=owner_id, **origin).exists() or receipts.exclude(status__in=("sent", "failed")).exists():
        raise RetentionMismatch("receipt_attribution_or_status_changed")

    fields = sorted(f.attname for f in NotificationLog._meta.concrete_fields if f.attname not in origin)
    content = fingerprint(receipts.values_list(*fields))
    if content != keep["public_receipt_content_sha256"]:
        raise RetentionMismatch("receipt_content_changed")
    staff = notification_logs_for_business_tenant(owner_id).filter(pk__in=ids)
    alimtalk = _alimtalk_logs_for_business_tenant(owner_id).filter(pk__in=ids)
    if staff.exists() or alimtalk.exists():
        raise RetentionMismatch("receipt_became_visible_to_common_staff")
    return {"source_state": "retired" if retired else "attached", "receipts": len(ids),
            "content_sha256": content, "common_staff_visible": 0, "common_alimtalk_visible": 0}


def check_source_state(expected_state):
    from django.db.models import Q

    from apps.core.models import Tenant

    sources = list(Tenant.objects.filter(
        Q(pk__in=(PRIMARY, CROSS)) | Q(code__iexact=SOURCE_CODE) | Q(code__iexact=CROSS_CODE)
    ).values_list("pk", "code"))
    if sources and sources != [(PRIMARY, SOURCE_CODE)]:
        raise RetentionMismatch("source_or_cross_identity_changed")
    state = "attached" if sources else "retired"
    if state != expected_state:
        raise RetentionMismatch("unexpected_source_state")
    return state


def observe(plan_bytes, expected_state):
    plan = load_plan(plan_bytes)
    if (os.environ.get("ACADEMY_RUNTIME_ENV") != "development"
            or os.environ.get("DJANGO_SETTINGS_MODULE") != "apps.api.config.settings.development"
            or os.environ.get("ACADEMY_DEVELOPMENT_RELEASE_ID") != RELEASE):
        raise RetentionMismatch("original_development_runtime_required")

    import django
    django.setup()
    from django.db import connection, transaction

    from apps.core.management.commands.setup_ymath_realuse_scenario import assert_isolated_runtime
    from apps.core.models import OpsAuditLog
    from apps.core.services.enrollment_notice_development_scenario import owner_id

    if connection.vendor != "postgresql" or connection.in_atomic_block or not connection.get_autocommit():
        raise RetentionMismatch("new_postgresql_transaction_required")
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        assert_isolated_runtime()
        retired = check_source_state(expected_state) == "retired"
        if not OpsAuditLog.objects.filter(
            pk=102252, action="development.qa.setup", result="success", actor_username="frontend-release-runner",
            target_tenant_id=None if retired else PRIMARY, payload__tenant_id=PRIMARY, payload__tenant_code=SOURCE_CODE,
        ).exists():
            raise RetentionMismatch("original_setup_evidence_missing")
        common_owner = owner_id()
        if common_owner in (PRIMARY, CROSS):
            raise RetentionMismatch("invalid_common_owner")
        return compare_receipts(plan["keep"], common_owner, retired=retired)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--expect-state", required=True, choices=("attached", "retired"))
    args = parser.parse_args()
    try:
        result = observe(args.plan.read_bytes(), args.expect_state)
    except RetentionMismatch as exc:
        parser.exit(1, f"{exc}\n")
    except Exception:
        parser.exit(1, "retention_observation_failed\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
