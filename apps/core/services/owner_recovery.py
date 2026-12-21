"""Single-use proof delivered only to a platform-enrolled academy owner."""
import json
import logging
import re
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from apps.core.models import OpsAuditLog, OwnerRecovery, TenantMembership
from apps.core.models.user import user_display_username
from apps.core.services.password import change_password

logger = logging.getLogger(__name__)
TTL_SECONDS = 300
COOLDOWN_SECONDS = 60


def _key(purpose, *values):
    return salted_hmac(
        "academy.owner-recovery." + purpose, json.dumps(values), algorithm="sha256"
    ).hexdigest()


def _contact(tenant, user):
    return _key("phone", tenant.pk, user.pk, user.phone)


def _eligible(tenant, user):
    return bool(
        tenant.is_active and tenant.pk != getattr(settings, "OWNER_TENANT_ID", 1)
        and user.tenant_id == tenant.pk and user.is_active and not user.is_superuser
        and not hasattr(user, "student_profile") and not hasattr(user, "parent_profile")
        and user.has_usable_password() and (user.name or "").strip()
        and re.fullmatch(r"010[0-9]{8}", user.phone or "")
        and not user.tenant_memberships.filter(is_active=True).exclude(tenant=tenant).exists()
    )


def _clear(row):
    row.challenge = row.expires_at = None
    row.proof = ""
    row.tries_left = 0


@transaction.atomic
def enroll_owner_contact(tenant, user):
    """Only trusted account provisioning or an explicit platform contact update can pin a number."""
    membership = TenantMembership.objects.select_for_update().get(
        tenant=tenant, user=user, role="owner", is_active=True,
    )
    if not _eligible(tenant, user):
        OwnerRecovery.objects.filter(membership=membership).delete()
        return False
    key = _contact(tenant, user)
    row, created = OwnerRecovery.objects.select_for_update().get_or_create(
        membership=membership, defaults={"contact_key": key},
    )
    if not created and not constant_time_compare(row.contact_key, key):
        _clear(row)
        row.contact_key = key
        row.save()
    return True


def _matches(row, tenant, user):
    return bool(row and _eligible(tenant, user)
                and constant_time_compare(row.contact_key, _contact(tenant, user)))


def channel_ready(tenant):
    from apps.domains.messaging.policy import (
        get_owner_tenant_id, is_messaging_disabled, is_messaging_runtime_held,
    )
    from apps.domains.messaging.selectors import get_auto_send_config

    sender = get_owner_tenant_id()
    if is_messaging_disabled(tenant.pk) or is_messaging_runtime_held(sender):
        return False
    config = get_auto_send_config(sender, "password_find_otp")
    template = config.template if config else None
    return bool(
        template and config.enabled and config.message_mode == "alimtalk"
        and template.tenant_id == sender and template.solapi_status == "APPROVED"
        and (template.solapi_template_id or "").strip()
        and set(re.findall(r"#\{([^}]+)\}", template.body or "")) == {"인증번호"}
    )


def recovery_ready(tenant):
    rows = OwnerRecovery.objects.filter(
        membership__tenant=tenant, membership__role="owner", membership__is_active=True,
    ).select_related("membership__user")
    return any(
        _matches(row, tenant, row.membership.user)
        and _unique_owner(tenant, row.membership.user.phone) == row.membership.user_id
        for row in rows
    ) and channel_ready(tenant)


def _proof(row, user, mode, code):
    return _key("challenge", str(row.challenge), row.contact_key, user.name,
                user.username, user.token_version, user.password, mode, code)


def _locked(tenant, user_id):
    user = get_user_model().objects.select_for_update().filter(
        tenant=tenant, pk=user_id, is_active=True,
    ).first()
    if not user:
        return None, None
    membership = TenantMembership.objects.select_for_update().filter(
        tenant=tenant, user=user, role="owner", is_active=True,
    ).first()
    if not membership:
        return None, None
    row = OwnerRecovery.objects.select_for_update().filter(membership=membership).first()
    return (row, user) if _matches(row, tenant, user) else (None, None)


class ReservationFailure(Exception):
    pass


def start(tenant, *, mode, name, phone):
    # Identical shape for non-matches, ambiguous matches and delivery failures.
    challenge = uuid.uuid4()
    try:
        with transaction.atomic():
            _reserve(tenant, mode, name, phone, challenge)
    except ReservationFailure:
        logger.warning("Owner recovery reservation unavailable tenant=%s", tenant.pk)
    return challenge


def _unique_owner(tenant, phone):
    owners = list(TenantMembership.objects.filter(
        tenant=tenant, role="owner", is_active=True,
        user__is_active=True, user__phone=phone,
    ).values_list("user_id", flat=True)[:2])
    return owners[0] if len(owners) == 1 else None


def _reserve(tenant, mode, name, phone, challenge):
    from apps.domains.messaging.policy import send_alimtalk_via_owner

    owner_id = _unique_owner(tenant, phone)
    if not owner_id:
        return
    row, user = _locked(tenant, owner_id)
    if not row or user.phone != phone or user.name.strip() != name:
        return
    now = timezone.now()
    if row.sent_at and now - row.sent_at < timedelta(seconds=COOLDOWN_SECONDS):
        return
    if not row.window_start or now - row.window_start >= timedelta(hours=1):
        row.window_start, row.window_count = now, 0
    if row.window_count >= 5:
        return
    if not channel_ready(tenant):
        return

    code = f"{secrets.randbelow(100_000_000):08d}"
    row.challenge = challenge
    row.proof = _proof(row, user, mode, code)
    row.expires_at = now + timedelta(seconds=TTL_SECONDS)
    row.sent_at = now
    row.window_count += 1
    row.tries_left = 5
    row.save()
    if not send_alimtalk_via_owner(
        source_tenant_id=tenant.pk,
        trigger="password_find_otp",
        to=user.phone,
        replacements={"인증번호": code},
        log_target_type="account",
        log_target_id=f"owner:{user.pk}",
        log_target_name="",
        origin_type="recovery",
        origin_id=f"owner:{uuid.uuid4().hex}",
    ):
        raise ReservationFailure


@transaction.atomic
def finish(tenant, *, challenge, mode, code, password=None):
    user_id = OwnerRecovery.objects.filter(
        membership__tenant=tenant, challenge=challenge,
    ).values_list("membership__user_id", flat=True).first()
    if not user_id:
        return None
    row, user = _locked(tenant, user_id)
    if (not row or row.challenge != challenge or not row.tries_left
            or not row.expires_at or row.expires_at <= timezone.now()
            or _unique_owner(tenant, user.phone) != user.pk):
        return None
    if not constant_time_compare(row.proof, _proof(row, user, mode, code)):
        row.tries_left -= 1
        if not row.tries_left:
            _clear(row)
        row.save()
        return None

    _clear(row)
    row.save()
    if mode == "password":
        if not password:
            raise ValueError("A new password is required")
        change_password(user, password)
    OpsAuditLog.objects.create(
        actor_username="owner:phone_verification",
        target_tenant=tenant, target_user=user, action=f"owner.recover_{mode}",
    )
    return user_display_username(user)
