"""Read-only, tenant-scoped resolution for a reviewed course roster."""
from collections import defaultdict
from dataclasses import dataclass

from django.db.models import Q

from apps.core.services.jsw_academy import jsw_enabled
from apps.domains.students.models import Student
from apps.domains.students.services.registration_approval import lock_registration_identities
from apps.domains.enrollment.services import existing_student_ps_number
from apps.domains.students.services.custom_fields import active_custom_field_definitions
from apps.domains.students.services.identity import phone_digits
from apps.domains.students.services.import_students import (
    normalize_import_row, student_import_valid_school_types,
)


@dataclass(frozen=True)
class Candidate:
    source: dict
    name: str
    phone: str
    parent: str

    @property
    def row(self):
        return self.source["_excel_row"]

    @property
    def identity(self):
        return self.name, self.phone, self.parent


def normalize_rows(tenant, rows, errors):
    student_first = jsw_enabled(tenant)
    schools = student_import_valid_school_types(tenant)
    fields = active_custom_field_definitions(tenant)
    candidates = []
    excluded = [{"row": item["row"], "name": item.get("name") or "(이름 없음)",
                 "status": "excluded", "reason": item["reason"]} for item in errors]
    for row in rows:
        try:
            value = normalize_import_row(tenant=tenant, raw=row, student_first=student_first,
                                          valid_school_types=schools, custom_field_definitions=fields)
        except ValueError as exc:
            excluded.append({"row": row["_excel_row"], "name": row.get("name") or "(이름 없음)",
                             "status": "excluded", "reason": str(exc)})
            continue
        candidates.append(Candidate(row, value.name, value.phone or "", value.parent_phone))
    return candidates, excluded, student_first


def _keys(name, phone, parent):
    if phone:
        yield "student", phone
    if parent:
        yield "family", name, parent


def resolve_candidates(tenant, candidates, *, lock):
    """Bulk-load candidates. Never choose between inconsistent identity signals."""
    by_key = defaultdict(dict)
    in_file = defaultdict(set)
    seen = set()
    phones = {item.phone for item in candidates if item.phone}
    names = {item.name for item in candidates}
    if lock:
        lock_registration_identities(tenant, ((i.name, i.parent, i.phone, "") for i in candidates))
    qs = Student.objects.filter(
        Q(name__in=names) | Q(phone__in=phones), tenant=tenant,
    ).select_related("user").only(
        "id", "phone", "parent_phone", "name", "ps_number", "deleted_at", "uses_identifier", "user__is_active",
        "user__tenant_id", "parent_id", "pending_account_notice_since",
        "pending_account_notice_student_password_ciphertext", "pending_account_notice_parent_password_ciphertext",
    )
    if lock:
        qs = qs.select_for_update(of=("self",))
    for student in qs.order_by("pk"):
        phone = "" if student.uses_identifier else phone_digits(student.phone)
        for key in _keys(student.name, phone, phone_digits(student.parent_phone)):
            by_key[key][student.pk] = student
    for item in candidates:
        for key in _keys(*item.identity):
            in_file[key].add(item.identity)

    for item in candidates:
        keys = tuple(_keys(*item.identity))
        matches = {pk: student for key in keys for pk, student in by_key[key].items()}
        student = next(iter(matches.values()), None)
        reason = ""
        given_id = existing_student_ps_number(item.source)
        if given_id and (not student or given_id != student.ps_number):
            reason = "학생번호와 이름·연락처가 일치하지 않습니다. 명부의 학생번호를 확인해 주세요."
        elif any(len(in_file[key]) > 1 for key in keys):
            reason = "파일 안에서 같은 연락처와 다른 학생 정보가 겹칩니다. 해당 행을 모두 확인해 주세요."
        elif item.identity in seen:
            reason = "파일 안에서 중복된 학생입니다. 첫 행만 처리합니다."
        elif len(matches) > 1:
            reason = "여러 학생과 일치합니다. 명부에서 학생을 구분한 뒤 직접 선택해 주세요."
        elif student:
            if student.deleted_at:
                reason = "삭제 이력이 있습니다. 학생 명부에서 복원 여부를 먼저 확인해 주세요."
            elif student.user.tenant_id != tenant.pk or not student.user.is_active:
                reason = "비활성 계정입니다. 학생 명부에서 상태를 확인해 주세요."
            elif (student.name != item.name
                  or (item.parent and phone_digits(student.parent_phone) != item.parent)
                  or (item.phone and (student.uses_identifier or phone_digits(student.phone) != item.phone))):
                reason = "이름 또는 연락처가 기존 학생과 다릅니다. 명부와 비교해 주세요."
        if not reason:
            seen.add(item.identity)
        yield item, student, reason
