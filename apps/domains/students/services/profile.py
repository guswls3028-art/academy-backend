# PATH: apps/domains/students/services/profile.py
"""
Canonical student profile/identity write helpers.

Phase 1 keeps deployed URLs and serializers stable while routing profile
invariants through this service: phone normalization, OMR derivation, parent
relink, and PS/login identity sync.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from django.contrib.auth import get_user_model
from django.db import transaction

from apps.core.models import Program
from apps.core.services.jsw_academy import jsw_enabled
from apps.core.models.user import user_display_username
from apps.core.services.login_identifier import normalize_login_identifier
from apps.domains.students.models import STUDENT_LOGIN_ID_MAX_LENGTH, Student, StudentInventoryNamespaceConflict
from apps.domains.students.services.identity import (
    StudentIdentityError,
    canonical_student_phone,
    validate_student_first_contact,
    derive_student_omr_code,
    normalize_student_phone,
    phone_digits,
    student_login_id_taken,
)
from apps.domains.students.services.school import (
    ALL_SCHOOL_TYPES,
    get_valid_grades,
    get_valid_school_types,
    is_valid_grade,
)
from apps.support.students.lifecycle_dependencies import (
    ensure_parent_account_for_student,
    find_parent_account_user,
)
from apps.support.students.namespace_lock import (
    lock_student_creation_tenant_reference,
)


class StudentProfileUpdateError(ValueError):
    def __init__(self, detail: str | dict[str, str]):
        self.detail = detail
        super().__init__(str(detail))


@dataclass(frozen=True)
class StudentProfileUpdateResult:
    student: Student
    changed_fields: tuple[str, ...]
    parent_relinked: bool = False
    parent_password_for_notice: str = ""
    parent_credentials_initialized: bool = False


PHONE_FIELDS = {"phone", "parent_phone"}
PROFILE_FIELDS = {
    "name",
    "phone",
    "parent_phone",
    "gender",
    "address",
    "school_type",
    "elementary_school",
    "high_school",
    "middle_school",
    "origin_middle_school",
    "grade",
    "high_school_class",
    "major",
    "memo",
    "custom_fields",
    "is_managed",
    "uses_identifier",
}
STRING_LIMITS = {
    "name": 100,
    "phone": 20,
    "parent_phone": 20,
    "gender": 10,
    "address": 255,
    "elementary_school": 100,
    "high_school": 100,
    "middle_school": 100,
    "origin_middle_school": 100,
    "high_school_class": 100,
    "major": 50,
    "memo": None,
}


def normalize_phone(value: Any, *, required: bool = False, field_label: str = "전화번호") -> str | None:
    field_name = "parent_phone" if "학부모" in field_label else "phone"
    try:
        return normalize_student_phone(
            value,
            required=required,
            field_name=field_name,
            field_label=field_label,
        )
    except StudentIdentityError as exc:
        raise StudentProfileUpdateError(exc.detail) from exc


def derive_omr_code(*, phone: str | None, parent_phone: str | None, current: str) -> str:
    try:
        return derive_student_omr_code(
            phone=phone,
            parent_phone=parent_phone,
            current=current,
            required=False,
        )
    except StudentIdentityError as exc:
        raise StudentProfileUpdateError(exc.detail) from exc


def _validate_school(tenant, *, school_type: str | None, grade: Any) -> int | None:
    if school_type and school_type not in ALL_SCHOOL_TYPES:
        raise StudentProfileUpdateError(
            {"detail": f"school_type은 {sorted(ALL_SCHOOL_TYPES)} 중 하나여야 합니다."}
        )

    program = Program.objects.filter(tenant=tenant).first()
    slm = program.feature_flags.get("school_level_mode") if program and program.feature_flags else None
    valid_types = get_valid_school_types(slm)
    if school_type and school_type not in valid_types:
        labels = {"ELEMENTARY": "초등", "MIDDLE": "중등", "HIGH": "고등"}
        allowed = ", ".join(labels.get(t, t) for t in sorted(valid_types))
        raise StudentProfileUpdateError({"school_type": f"이 학원에서는 {allowed}만 선택할 수 있습니다."})

    if grade is None or grade == "":
        return None
    try:
        grade_val = int(grade)
    except (TypeError, ValueError):
        raise StudentProfileUpdateError({"detail": "grade는 정수여야 합니다."})

    if school_type:
        allowed_grades = get_valid_grades(school_type)
        if grade_val not in allowed_grades:
            raise StudentProfileUpdateError(
                {"detail": f"grade는 {sorted(allowed_grades)} 중 하나여야 합니다."}
            )
        if not is_valid_grade(school_type, grade_val):
            raise StudentProfileUpdateError({"grade": "허용되지 않는 학년입니다."})
    return grade_val


def _normalize_string_field(field: str, value: Any) -> Any:
    if value is None:
        return None
    if field not in STRING_LIMITS:
        return value
    if not isinstance(value, str):
        raise StudentProfileUpdateError({"detail": f"{field}은(는) 문자열이어야 합니다."})
    limit = STRING_LIMITS[field]
    value = value.strip()
    return value[:limit] if limit else (value or None)


def _validate_identity(
    student: Student,
    tenant,
    display_username: str,
    *,
    parent_phone: Any = None,
) -> str:
    username = normalize_login_identifier(display_username)
    if len(username) > STUDENT_LOGIN_ID_MAX_LENGTH:
        raise StudentProfileUpdateError({"ps_number": "학생 아이디는 50자 이하여야 합니다."})
    if not username:
        return ""
    if username == phone_digits(parent_phone if parent_phone is not None else student.parent_phone):
        raise StudentProfileUpdateError(
            {"ps_number": "학부모 전화번호는 학생 로그인 아이디로 사용할 수 없습니다."}
        )
    if student_login_id_taken(
        tenant=tenant,
        display_username=username,
        exclude_student_id=student.pk,
        exclude_user_id=student.user_id,
    ):
        raise StudentProfileUpdateError({"detail": "이미 사용 중인 아이디입니다."})
    return username


def _append_unique(fields: list[str], items: Iterable[str]) -> None:
    for item in items:
        if item not in fields:
            fields.append(item)


def _update_student_profile_after_tenant_gate(
    *,
    student: Student,
    tenant,
    data: dict[str, Any],
    identity_field: str | None = None,
    strict_school_validation: bool = True,
    ignore_blank_name: bool = False,
    allow_parent_phone_change: bool = True,
    locked_user_ids: frozenset[int] | None = None,
) -> StudentProfileUpdateResult:
    """
    Update student profile fields through one invariant path.

    `data` may be serializer-validated admin data or raw student-app PATCH data.
    The caller keeps response-shape and permission responsibility.
    """
    if tenant is None:
        raise StudentProfileUpdateError({"detail": "Tenant가 resolve되지 않았습니다."})
    if student.tenant_id != tenant.id:
        raise StudentProfileUpdateError({"detail": "학생이 현재 테넌트에 속하지 않습니다."})

    changed: list[str] = []
    data = dict(data)
    parent_initial_password = str(data.pop("parent_initial_password", "") or "")
    parent_initial_password_mode = data.pop("parent_initial_password_mode", None)
    old_phone = student.phone or ""
    old_parent_phone = student.parent_phone or ""
    old_ps_number = student.ps_number or ""
    old_uses_identifier = bool(student.uses_identifier)

    if (
        not allow_parent_phone_change
        and "parent_phone" in data
        and phone_digits(data.get("parent_phone")) != phone_digits(old_parent_phone)
    ):
        raise StudentProfileUpdateError(
            {"parent_phone": "학부모 계정 연결 변경은 학원에 요청해 주세요."}
        )

    student_first = jsw_enabled(tenant)
    if student_first:
        # Server derives identifier mode from the locked contacts, never an unrelated PATCH.
        data.pop("uses_identifier", None)
    if any(field in data for field in PHONE_FIELDS) or (student_first and "no_phone" in data):
        try:
            if student_first:
                current_phone = None if old_uses_identifier else student.phone
                data["phone"] = normalize_phone(data.get("phone", current_phone), field_label="학생 전화번호")
                parent = normalize_phone(data.get("parent_phone", old_parent_phone), field_label="학부모 전화번호")
                validate_student_first_contact(
                    phone=data["phone"], parent_phone=parent,
                    no_phone=data.get("no_phone", old_uses_identifier and not data["phone"]) is True,
                )
            data["phone"] = canonical_student_phone(
                phone=data.get("phone", student.phone),
                parent_phone=data.get("parent_phone", student.parent_phone),
            )
        except StudentIdentityError as exc:
            raise StudentProfileUpdateError(exc.detail) from exc
        data["uses_identifier"] = not bool(data["phone"])

    requested_identity_changed = False

    if identity_field and identity_field in data:
        new_username = _validate_identity(
            student,
            tenant,
            data.get(identity_field),
            parent_phone=data.get("parent_phone", student.parent_phone),
        )
        if new_username and student.user_id and new_username != user_display_username(student.user):
            student.ps_number = new_username
            _append_unique(changed, ["ps_number"])
            requested_identity_changed = True

    for field in PROFILE_FIELDS:
        if field not in data:
            continue
        value = data[field]
        if field == "custom_fields":
            if not isinstance(value, dict):
                raise StudentProfileUpdateError(
                    {"custom_fields": "객체 형식이어야 합니다."}
                )
            merged = dict(student.custom_fields or {})
            for key, custom_value in value.items():
                if custom_value is None:
                    merged.pop(str(key), None)
                else:
                    merged[str(key)] = custom_value
            value = merged
        elif field in PHONE_FIELDS:
            value = normalize_phone(value, required=(field == "parent_phone" and not student_first), field_label=("학부모 전화번호" if field == "parent_phone" else "전화번호"))
            if field == "parent_phone" and not value:
                value = ""
        elif field == "gender":
            value = (str(value or "").strip().upper()[:1] or None)
            value = value if value in ("M", "F") else None
        elif field == "grade":
            school_type = data.get("school_type", student.school_type)
            if strict_school_validation:
                value = _validate_school(tenant, school_type=school_type, grade=value)
            elif value is not None and value != "":
                value = int(value)
            else:
                value = None
        elif field == "school_type" and strict_school_validation:
            _validate_school(tenant, school_type=str(value or "").strip().upper(), grade=data.get("grade", student.grade))
            value = str(value or "").strip().upper()
        elif field == "name" and ignore_blank_name and not str(value or "").strip():
            continue
        else:
            value = _normalize_string_field(field, value)

        if getattr(student, field) != value:
            setattr(student, field, value)
            changed.append(field)

    phone_identity_owned = bool(
        (old_uses_identifier and not old_phone)
        or (old_phone and old_ps_number == old_phone)
    )
    if (
        identity_field
        and "phone" in data
        and student.phone
        and student.phone != old_phone
        and phone_identity_owned
        and not requested_identity_changed
    ):
        student.ps_number = _validate_identity(student, tenant, student.phone)
        _append_unique(changed, ["ps_number"])

    if any(field in data for field in PHONE_FIELDS):
        new_omr = derive_omr_code(
            phone=student.phone,
            parent_phone=student.parent_phone,
            current=student.omr_code,
        )
        if new_omr != student.omr_code:
            student.omr_code = new_omr
            changed.append("omr_code")

    if changed:
        try:
            student.save(update_fields=changed)
        except StudentInventoryNamespaceConflict as exc:
            raise StudentProfileUpdateError(
                {"detail": "학생 아이디의 이전 저장자료 소유권을 확인한 뒤 다시 시도해 주세요."}
            ) from exc

    if "phone" in data and student.user_id and student.user.phone != student.phone:
        student.user.phone = student.phone
        student.user.save(update_fields=["phone"])

    parent_relinked = False
    parent_password_for_notice = ""
    parent_credentials_initialized = False
    if "parent_phone" in data:
        new_parent_phone = student.parent_phone or ""
        linked_parent = student.parent if student.parent_id else None
        parent_link_needs_sync = bool(
            new_parent_phone
            and (
                new_parent_phone != old_parent_phone
                or linked_parent is None
                or phone_digits(linked_parent.phone) != phone_digits(new_parent_phone)
                or linked_parent.user_id is None
            )
        )
        if not new_parent_phone and linked_parent:
            # Remove access to this child only. Other children can share the same account.
            student.parent = None
            student.save(update_fields=["parent_id", "updated_at"])
            parent_relinked = True
        if parent_link_needs_sync:
            try:
                parent_result = ensure_parent_account_for_student(
                    tenant=tenant,
                    parent_phone=new_parent_phone,
                    student_name=student.name,
                    initial_password=parent_initial_password,
                    initial_password_mode=parent_initial_password_mode,
                    locked_user_ids=locked_user_ids,
                )
            except ValueError as exc:
                raise StudentProfileUpdateError(
                    {"parent_initial_password": str(exc)}
                ) from exc
            parent = parent_result.parent
            parent_password_for_notice = parent_result.password_for_notice
            parent_credentials_initialized = parent_result.credentials_initialized
            if parent and student.parent_id != parent.id:
                student.parent = parent
                student.save(update_fields=["parent_id", "updated_at"])
                parent_relinked = True

    return StudentProfileUpdateResult(
        student=student,
        changed_fields=tuple(changed),
        parent_relinked=parent_relinked,
        parent_password_for_notice=parent_password_for_notice,
        parent_credentials_initialized=parent_credentials_initialized,
    )


def lock_student_profile_for_update(
    *,
    student: Student,
    tenant,
    data: dict[str, Any],
    allow_parent_phone_change: bool = True,
    locked_user_ids: frozenset[int] | None = None,
) -> tuple[Student, frozenset[int]]:
    """Lock every existing account before Student and return its current row."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("student profile lock requires an atomic transaction")
    if tenant is None:
        raise StudentProfileUpdateError({"detail": "Tenant가 resolve되지 않았습니다."})
    if student.tenant_id != tenant.id:
        raise StudentProfileUpdateError({"detail": "학생이 현재 테넌트에 속하지 않습니다."})

    lock_student_creation_tenant_reference(tenant_id=tenant.id)
    snapshot = Student.objects.filter(pk=student.pk, tenant=tenant).values(
        "user_id", "parent_id", "parent__user_id", "parent__phone",
        "parent__tenant_id", "parent_phone", "deleted_at",
    ).first()
    if snapshot is None:
        raise StudentProfileUpdateError({"detail": "학생을 찾을 수 없습니다."})
    error = {"detail": "학생 또는 학부모 계정 정보가 변경되었습니다. 새로고침 후 다시 시도해 주세요."}
    if snapshot["parent_id"] is not None and snapshot["parent__tenant_id"] != tenant.id:
        raise StudentProfileUpdateError(error)

    if (
        not allow_parent_phone_change
        and "parent_phone" in data
        and phone_digits(data.get("parent_phone")) != phone_digits(snapshot["parent_phone"])
    ):
        raise StudentProfileUpdateError(
            {"parent_phone": "학부모 계정 연결 변경은 학원에 요청해 주세요."}
        )

    user_ids = {snapshot["user_id"], snapshot["parent__user_id"]} - {None}
    desired_parent_phone = None
    desired_parent_user_id = None
    if "parent_phone" in data:
        phone = normalize_phone(
            data["parent_phone"], required=bool(data["parent_phone"]) or not jsw_enabled(tenant),
            field_label="학부모 전화번호",
        )
        if phone and (
            phone != (snapshot["parent_phone"] or "")
            or snapshot["parent_id"] is None
            or phone_digits(snapshot["parent__phone"]) != phone_digits(phone)
            or snapshot["parent__user_id"] is None
        ):
            desired_parent_phone = phone
            try:
                desired_user = find_parent_account_user(tenant=tenant, parent_phone=phone)
            except ValueError as exc:
                raise StudentProfileUpdateError({"parent_initial_password": str(exc)}) from exc
            desired_parent_user_id = getattr(desired_user, "pk", None)
            if desired_parent_user_id is not None:
                user_ids.add(desired_parent_user_id)

    if locked_user_ids is not None and not user_ids.issubset(locked_user_ids):
        raise StudentProfileUpdateError(error)
    # Match account notices: acquire the complete User set in one stable order.
    users = list(get_user_model().objects.select_for_update().filter(
        pk__in=user_ids, tenant_id=tenant.id,
    ).order_by("pk"))
    users_by_id = {user.pk: user for user in users}
    if snapshot["user_id"] is None or set(users_by_id) != user_ids:
        raise StudentProfileUpdateError(error)

    current = Student.objects.select_for_update().filter(pk=student.pk, tenant=tenant).first()
    current_parent = current.parent if current and current.parent_id else None
    current_parent_user_id = current_parent.user_id if current_parent else None
    if (
        current is None
        or current.user_id != snapshot["user_id"]
        or current.parent_id != snapshot["parent_id"]
        or current_parent_user_id != snapshot["parent__user_id"]
        or (current_parent is not None and current_parent.tenant_id != tenant.id)
        or current.deleted_at != snapshot["deleted_at"]
    ):
        raise StudentProfileUpdateError(error)
    if desired_parent_phone is not None:
        # A changed target must retry before acquiring any new, possibly lower UID.
        desired_user = find_parent_account_user(tenant=tenant, parent_phone=desired_parent_phone)
        if getattr(desired_user, "pk", None) != desired_parent_user_id:
            raise StudentProfileUpdateError(error)
    current.user = users_by_id[current.user_id]
    return current, frozenset(users_by_id) | (locked_user_ids or frozenset())


def update_student_profile(
    *,
    student: Student,
    tenant,
    data: dict[str, Any],
    identity_field: str | None = None,
    strict_school_validation: bool = True,
    ignore_blank_name: bool = False,
    allow_parent_phone_change: bool = True,
    locked_user_ids: frozenset[int] | None = None,
) -> StudentProfileUpdateResult:
    """Apply only requested fields to the locked current profile."""
    with transaction.atomic():
        student, locked_user_ids = lock_student_profile_for_update(
            student=student,
            tenant=tenant,
            data=data,
            allow_parent_phone_change=allow_parent_phone_change,
            locked_user_ids=locked_user_ids,
        )
        return _update_student_profile_after_tenant_gate(
            student=student,
            tenant=tenant,
            data=data,
            identity_field=identity_field,
            strict_school_validation=strict_school_validation,
            ignore_blank_name=ignore_blank_name,
            allow_parent_phone_change=allow_parent_phone_change,
            locked_user_ids=locked_user_ids,
        )
