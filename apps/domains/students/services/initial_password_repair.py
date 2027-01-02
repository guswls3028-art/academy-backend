"""Correct only untouched, staff-created logins. A preview grants no write by itself."""
from datetime import timedelta
import json

from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from apps.core.models import OpsAuditLog, PendingPasswordReset, TenantMembership
from apps.core.services.account_credentials import recover_password
from apps.core.services.password import force_reset_password
from apps.support.students.account_notice_dependencies import correction_notice_state
from apps.support.students.account_recovery_dependencies import account_recovery_delivery_disabled
from apps.support.students.lifecycle_dependencies import locked_parent_account_for_registration

from ..models import Student
from .account_notice import _encrypt
from .account_recovery import (
    AccountRecoveryValidationError, normalize_recovery_phone, reset_staff_password,
    resolve_staff_account_for_student,
)


class RepairConflict(Exception):
    pass


def _roster(tenant, student_ids, *, lock):
    query = Student.objects.filter(tenant=tenant, pk__in=student_ids, deleted_at=None).order_by("pk")

    def links(rows):
        return list(rows.values_list("pk", "user_id", "parent_id", "parent__user_id"))

    expected = links(query)
    if len(expected) != len(student_ids):
        raise RepairConflict
    user_ids = {uid for _, uid, _, _ in expected} | {pid for _, _, _, pid in expected if pid}
    if lock:
        # Match registration/deletion lock order. Do not lock a nullable outer join.
        list(get_user_model().objects.filter(tenant=tenant, pk__in=user_ids).order_by("pk")
             .select_for_update().values_list("pk", flat=True))
        for parent_id in sorted({pid for _, _, pid, _ in expected if pid}):
            if not locked_parent_account_for_registration(tenant_id=tenant.pk, parent_id=parent_id):
                raise RepairConflict
        list(query.select_for_update().values_list("pk", flat=True))
    students = list(query.select_related("tenant", "user", "parent__user"))
    actual = [(s.pk, s.user_id, s.parent_id, s.parent.user_id if s.parent_id else None) for s in students]
    if actual != expected or any(
        s.user.tenant_id != tenant.pk or (s.parent_id and (
            s.parent.tenant_id != tenant.pk or (s.parent.user_id and s.parent.user.tenant_id != tenant.pk)
        )) for s in students
    ):
        raise RepairConflict
    return students, user_ids


def _eligibility(tenant, students, user_ids, *, lock):
    ids = [s.pk for s in students]
    since = timezone.now() - timedelta(hours=24)
    origins = {uid: payload for uid, payload in OpsAuditLog.objects.filter(
        target_tenant=tenant, action="student.initial_accounts", target_user_id__in=user_ids,
        created_at__gte=since,
    ).values_list("target_user_id", "payload")}
    memberships = TenantMembership.objects.filter(user_id__in=user_ids).order_by("user_id", "pk")
    if lock:
        memberships = memberships.select_for_update()
    roles = {}
    for m in memberships:
        roles[m.user_id] = (m.role if m.tenant_id == tenant.pk and m.is_active and m.user_id not in roles else None)
    used = set(OutstandingToken.objects.filter(user_id__in=user_ids).values_list("user_id", flat=True))
    recovering = set(PendingPasswordReset.objects.filter(user_id__in=user_ids).values_list("user_id", flat=True))
    shared = set(Student.objects.filter(parent_id__in=[s.parent_id for s in students if s.parent_id])
                 .values("parent_id").annotate(n=Count("pk")).filter(n__gt=1).values_list("parent_id", flat=True))
    busy, skipped, admitted = correction_notice_state(tenant_id=tenant.pk, student_ids=ids, since=since)
    signup = set(Student.objects.filter(tenant=tenant, pk__in=ids, registration_requests__isnull=False)
                 .values_list("pk", flat=True))

    def reason(s, role, user, password):
        if s.created_at < since:
            return "등록 후 24시간이 지났습니다."
        origin = origins.get(s.user_id, {})
        if s.pk in signup or origin.get("student_id") != s.pk:
            return "교직원이 새로 등록한 계정임을 확인할 수 없습니다."
        if not user:
            return "연결된 계정이 없습니다."
        if role == "parent":
            if s.parent_id in shared or origin.get("parent_user_id") != user.pk:
                return "기존 학부모 또는 여러 학생과 연결된 계정입니다."
            if not s.parent.phone or s.parent.phone != normalize_recovery_phone(s.parent_phone):
                return "학부모 연락처와 연결된 계정을 확인해 주세요."
        if (not user.is_active or user.is_staff or user.is_superuser or roles.get(user.pk) != role
                or not user.has_usable_password() or user.date_joined < since):
            return "계정 상태 또는 소속을 확인해 주세요."
        if (user.pk in used or user.last_login or user.first_login_guide_completed_at
                or user.token_version or not user.must_change_password):
            return "이미 로그인했거나 비밀번호를 변경했습니다."
        if user.pk in recovering:
            return "비밀번호 찾기가 진행 중입니다."
        if s.pk in busy:
            return "계정 안내가 진행 중입니다. 발송 후 다시 확인해 주세요."
        current = recover_password(user.account_notice_password_ciphertext, context=f"user:{tenant.pk}:{user.pk}")
        if not current:
            return "초기 비밀번호를 확인할 수 없습니다."
        if constant_time_compare(current, password):
            return "이미 입력한 비밀번호와 같습니다."
        return ""

    return reason, skipped, admitted


def _fingerprint(tenant, actor, passwords, students, rows):
    # Only a keyed digest is signed. Neither credentials nor contact data leave the server.
    snapshot = [(s.pk, s.name, s.ps_number, s.phone, s.parent_phone, s.user_id, s.parent_id,
                 s.parent.user_id if s.parent_id else None, s.updated_at.isoformat(),
                 s.user.password, s.parent.user.password if s.parent_id and s.parent.user_id else None)
                for s in students]
    data = json.dumps([tenant.pk, actor.pk, passwords, snapshot, rows], sort_keys=True)
    return salted_hmac("students.initial-repair.state", data, algorithm="sha256").hexdigest()


def _apply(student, role, user, password, account):
    if account:
        reset_staff_password(account, temp_password=password, preserve_whitespace=True)
    else:
        force_reset_password(user, password)
    if not student.pending_account_notice_since:
        return
    # Preserve the other role, origin and enrollment clock, including partial admissions.
    field = f"pending_account_notice_{role}_password_ciphertext"
    setattr(student, field, _encrypt(password))
    fields = [field]
    if role == "student" and not student.parent_id:
        student.pending_account_notice_parent_password_ciphertext = _encrypt(password)
        fields.append("pending_account_notice_parent_password_ciphertext")
    student.save(update_fields=[*fields, "updated_at"])


@transaction.atomic
def repair_initial_passwords(*, tenant, actor, student_ids, student_password=None, parent_password=None,
                             preview_token=None):
    signer = signing.TimestampSigner(salt="students.initial-repair")
    apply = preview_token is not None
    if apply:
        try:
            expected = signer.unsign(preview_token, max_age=300)
        except signing.BadSignature:
            raise RepairConflict from None
    passwords = {role: value for role, value in (("student", student_password), ("parent", parent_password))
                 if value is not None}
    students, user_ids = _roster(tenant, student_ids, lock=apply)
    reason, skipped, admitted = _eligibility(tenant, students, user_ids, lock=apply)
    disabled = account_recovery_delivery_disabled(tenant.pk)
    rows, changes = [], []
    for s in students:
        pending = bool(s.pending_account_notice_since)
        for role, password in passwords.items():
            user = s.user if role == "student" else s.parent.user if s.parent_id else None
            skip = reason(s, role, user, password)
            account = None
            pair = (s.pk, role)
            if not skip and (pair in admitted or (not pending and pair not in skipped)):
                try:
                    account = resolve_staff_account_for_student(student=s, target=role)
                    if account.user.pk != user.pk:
                        raise RepairConflict
                except AccountRecoveryValidationError as exc:
                    skip = exc.detail
            if not skip:
                changes.append((s, role, user, password, account))
            rows.append(dict(student_id=s.pk, target=role, eligible=not skip, reason=skip,
                             notice=bool(account and not disabled)))
    digest = _fingerprint(tenant, actor, passwords, students, rows)
    if apply:
        if not changes or not constant_time_compare(expected, digest):
            raise RepairConflict
        for change in changes:
            _apply(*change)
        OpsAuditLog.objects.create(
            action="student.initial_password_repair", target_tenant=tenant, actor_user=actor,
            payload={"accounts": [{"student_id": s.pk, "role": role} for s, role, *_ in changes]},
        )
    return {
        "applied": apply, "preview_token": signer.sign(digest) if changes and not apply else "",
        "eligible": len(changes), "skipped": len(rows) - len(changes),
        "notices": sum(r["notice"] for r in rows), "rows": rows,
    }
