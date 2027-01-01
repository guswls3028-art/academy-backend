"""Tenant-private student chat permissions. Existing room readership stays independent."""
from dataclasses import dataclass

from django.db import transaction
from django.http import Http404
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from apps.core.models import Tenant, TenantMembership
from apps.core.services.jsw_academy import jsw_enabled


class ChatSettingsConflict(APIException):
    status_code = 409
    default_detail = "메시지 설정이 변경됐습니다. 최신 설정을 다시 확인해 주세요."


@dataclass(frozen=True)
class StudentPermissions:
    direct_ids: frozenset[int] = frozenset()
    allow_groups: bool = False


def _sole_owner(tenant, *, lock):
    owners = TenantMembership.objects.filter(tenant=tenant, role="owner", is_active=True, user__is_active=True)
    if lock:
        owners = owners.select_for_update()
    ids = list(owners.values_list("pk", flat=True)[:2])
    return ids[0] if len(ids) == 1 else None


def _candidates(tenant, *, lock):
    members = TenantMembership.objects.filter(
        tenant=tenant, is_active=True, role__in=("admin", "teacher", "staff"), user__is_active=True,
        user__staff_profile__tenant=tenant, user__staff_profile__is_active=True,
    ).order_by("pk")
    if lock:
        members = members.select_for_update()
    return members


def _current(tenant, *, lock):
    # A fresh row also protects against a stale request tenant after a simultaneous revocation.
    query = Tenant.objects.only("student_message_policy")
    if lock:
        query = query.select_for_update(no_key=True)
    row = query.filter(pk=tenant.pk, code=tenant.code, is_active=True).first()
    if not row:
        raise Http404
    return row


def _policy(tenant, owner_id):
    stored = tenant.student_message_policy
    if not isinstance(stored, dict) or stored.get("owner_id") != owner_id:
        return {}
    return stored


def _selected(policy):
    # Match both identities. Replacing a staff link must not transfer the old permission.
    pairs = policy.get("staff_links")
    return pairs if isinstance(pairs, dict) else {}


def student_permissions(me, *, lock=False):
    """None preserves the common policy. Ambiguous ownership denies all student writes."""
    if me.role != "student" or not jsw_enabled(me.tenant):
        return None
    tenant = _current(me.tenant, lock=lock)
    owner_id = _sole_owner(tenant, lock=lock)
    if not owner_id:
        return StudentPermissions()
    policy = _policy(tenant, owner_id)
    allowed = {owner_id}
    links = _selected(policy)
    if links:
        staff_ids = [pk for pk in links.values() if type(pk) is int and 0 < pk < 2**63]
        candidates = _candidates(tenant, lock=lock).filter(
            user__staff_profile__pk__in=staff_ids,
        ).values_list("pk", "user__staff_profile__pk")
        allowed.update(pk for pk, staff_id in candidates if links.get(str(pk)) == staff_id)
    return StudentPermissions(frozenset(allowed), policy.get("allow_group_messages") is True)


def require_settings_owner(me):
    if not jsw_enabled(me.tenant):
        raise Http404
    if me.role != "owner":
        raise PermissionDenied("원장만 학생 메시지 설정을 관리할 수 있습니다.")


@transaction.atomic
def chat_settings(me, change=None):
    require_settings_owner(me)
    writing = change is not None
    tenant = _current(me.tenant, lock=writing)
    if _sole_owner(tenant, lock=writing) != me.pk:
        raise PermissionDenied("활성 원장 계정이 한 개일 때만 메시지 설정을 관리할 수 있습니다.")
    raw = tenant.student_message_policy
    version = raw.get("version", 0) if isinstance(raw, dict) else None
    if type(version) is not int or version < 0 or (writing and change["version"] != version):
        raise ChatSettingsConflict()
    policy = _policy(tenant, me.pk)
    candidates = list(_candidates(tenant, lock=writing).values_list(
        "pk", "role", "user__staff_profile__pk", "user__staff_profile__name", "user__name",
    ))
    if writing:
        requested = set(change["additional_member_ids"])
        links = {str(pk): staff_id for pk, _, staff_id, _, _ in candidates if pk in requested}
        if len(links) != len(requested):
            raise ValidationError({"additional_member_ids": "선택한 교직원을 다시 확인해 주세요."})
        groups = change["allow_group_messages"]
        if links != _selected(policy) or groups != (policy.get("allow_group_messages") is True):
            version += 1
            policy = {"version": version, "owner_id": me.pk, "staff_links": links, "allow_group_messages": groups}
            tenant.student_message_policy = policy
            tenant.save(update_fields=["student_message_policy"])
    selected = _selected(policy)
    return {
        "version": version,
        "additional_member_ids": [pk for pk, _, staff_id, _, _ in candidates if selected.get(str(pk)) == staff_id],
        "allow_group_messages": policy.get("allow_group_messages") is True,
        "staff": [{"member_id": pk, "role": role, "name": name or fallback or "교직원"}
                  for pk, role, _, name, fallback in candidates],
    }
