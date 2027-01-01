"""Tenant-private student chat permissions. Existing room readership stays independent."""
from dataclasses import dataclass

from django.db import transaction
from django.http import Http404
from rest_framework.exceptions import APIException, PermissionDenied

from apps.core.models import Tenant, TenantMembership
from apps.core.services.jsw_academy import jsw_enabled


class ChatSettingsConflict(APIException):
    status_code = 409
    default_detail = "메시지 설정이 변경됐습니다. 최신 설정을 다시 확인해 주세요."


@dataclass(frozen=True)
class StudentPermissions:
    owner_id: int | None = None
    allow_groups: bool = False


def _sole_owner(tenant, *, lock):
    owners = TenantMembership.objects.filter(tenant=tenant, role="owner", is_active=True, user__is_active=True)
    if lock:
        owners = owners.select_for_update()
    ids = list(owners.values_list("pk", flat=True)[:2])
    return ids[0] if len(ids) == 1 else None


def _current(tenant, *, lock):
    # A fresh row also protects against a stale request tenant after a simultaneous revocation.
    query = Tenant.objects.only("student_message_policy")
    if lock:
        query = query.select_for_update(no_key=True)
    row = query.filter(pk=tenant.pk, code=tenant.code, is_active=True).first()
    if not row:
        raise Http404
    return row


def _groups_allowed(tenant, owner_id):
    policy = tenant.student_message_policy
    return bool(owner_id and isinstance(policy, dict) and policy.get("owner_id") == owner_id
                and policy.get("allow_group_messages") is True)


def student_permissions(me, *, lock=False):
    """The sole active owner is always the only direct recipient. Groups are opt-in."""
    if me.role != "student" or not jsw_enabled(me.tenant):
        return None
    tenant = _current(me.tenant, lock=lock)
    owner_id = _sole_owner(tenant, lock=lock)
    return StudentPermissions(owner_id, _groups_allowed(tenant, owner_id))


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
    allowed = _groups_allowed(tenant, me.pk)
    if writing:
        requested = change["allow_group_messages"]
        policy = {"version": version, "owner_id": me.pk, "allow_group_messages": requested}
        if requested != allowed or (raw and raw != policy):
            version += 1
            policy["version"] = version
            tenant.student_message_policy = policy
            tenant.save(update_fields=["student_message_policy"])
        allowed = requested
    return {"version": version, "allow_group_messages": allowed}
