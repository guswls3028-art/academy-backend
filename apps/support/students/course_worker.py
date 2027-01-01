"""Reviewed Excel import. Called in the Tools job's fenced completion transaction."""
import hashlib
import json
from collections import Counter
from uuid import UUID

from django.contrib.auth import get_user_model
from django.utils.crypto import salted_hmac

from academy.application.services.excel_parsing_service import ExcelValidationError
from apps.core.models import Tenant
from apps.core.services.tenant_access import user_has_active_staff_access
from apps.domains.ai.models import AIJobModel
from apps.domains.enrollment.models import Enrollment
from apps.domains.fees.models import FeeTemplate
from apps.domains.lectures.models import Lecture
from apps.domains.students.services import import_students_from_rows
from apps.domains.fees.services import auto_assign_fees_on_roster
from apps.support.enrollment.registration_decision import InvalidRoster, ReceiptConflict, record_registration
from apps.domains.students.services.import_students import lock_import_accounts
from .namespace_lock import lock_student_creation_tenant_reference
from .course_plan import normalize_rows, resolve_candidates

CHANGED = "검토 후 명단이나 강의 설정이 변경됐습니다. 저장된 내용은 없습니다. 파일을 다시 선택해 주세요."


def _review(tenant, lecture, rows, errors, file_title, *, prior):
    candidates, details, student_first = normalize_rows(tenant, rows, errors)
    lock = prior is not None
    locked_users = None
    if lock:
        # Existing students never initialize credentials. Probe orphan parent users
        # only for reviewed new rows. Any change in this set invalidates the review.
        new_rows = {r["row"] for r in prior["rows"] if r["status"] == "new"}
        locked_users = lock_import_accounts(
            tenant, [(i.name, i.parent, i.phone, "") for i in candidates],
            parent_phones={i.parent for i in candidates if i.parent and i.row in new_rows},
        )
    matches = list(resolve_candidates(tenant, candidates, lock=lock))
    student_ids = [s.pk for _, s, reason in matches if s and not reason]
    enrollments = Enrollment.objects.filter(tenant=tenant, student_id__in=student_ids, lecture__tenant=tenant,
                                            lecture__is_system=False)
    fees = FeeTemplate.objects.filter(tenant=tenant, lecture=lecture, is_active=True, auto_assign=True)
    if lock:
        fees = fees.select_for_update()
        enrollments = enrollments.select_for_update(of=("self",))
    fee_data = list(fees.order_by("pk").values_list("pk", "name", "amount", "billing_cycle"))
    current, active = {}, set()
    for sid, lid, state in enrollments.order_by("pk").values_list("student_id", "lecture_id", "status"):
        if state == "ACTIVE":
            active.add(sid)
        if lid == lecture.pk:
            current[sid] = state

    new, existing, identity = [], [], []
    first_count = 0
    for item, student, reason in matches:
        if reason:
            status = "excluded"
        elif not student:
            new.append(item)
            status = "new"
        elif student.pk in current:
            status = "already" if current[student.pk] == "ACTIVE" else "excluded"
            if status == "excluded":
                reason = "퇴원 또는 대기 중입니다. 수강생 등록에서 재등록 여부를 확인해 주세요."
        else:
            status = "existing"
            existing.append({"row": item.row, "name": item.name, "student_id": student.pk})
            pending = student.pk not in active and bool(
                student.pending_account_notice_since or student.pending_account_notice_student_password_ciphertext
                or student.pending_account_notice_parent_password_ciphertext
            )
            first_count += int(pending)
            identity.append((item.row, student.pk, student.user_id, student.parent_id, student.phone,
                             student.parent_phone, pending, str(student.pending_account_notice_since)))
        details.append({"row": item.row, "name": item.name, "status": status, "reason": reason})

    details.sort(key=lambda row: row["row"])
    counts = Counter(item["status"] for item in details)
    parent_rows = sum(bool(item.parent) for item in new)
    preview = {
        "lecture": lecture.pk, "lecture_title": lecture.title, "file_lecture_title": file_title or "",
        "new_count": len(new), "existing_count": len(existing), "already_count": counts["already"],
        "excluded_count": counts["excluded"], "rows": details, "fee_count": len(fee_data),
        "first_count": first_count + len(new), "student_phone_available": all(item.phone for item in new),
        "student_first": student_first, "parent_account_row_count": parent_rows,
        "parent_phone_available": bool(parent_rows), "parent_required": bool(parent_rows),
    }
    version = json.dumps([preview, identity, fee_data], ensure_ascii=False, sort_keys=True)
    preview["revision"] = salted_hmac("course-import-v1", version, algorithm="sha256").hexdigest()
    return preview, [item.source for item in new], existing, locked_users


def run_course_import(*, job_id, payload, rows, errors, file_title, file_path,
                      initial_password, parent_initial_password, on_row_progress):
    meta = payload["course_import"]
    commit = meta["stage"] == "confirm"
    tenant = Tenant.objects.filter(pk=payload["tenant_id"], is_active=True).first()
    actor = get_user_model().objects.filter(pk=meta["actor"], is_active=True).first()
    if not tenant or not user_has_active_staff_access(actor, tenant):
        raise ExcelValidationError("등록 권한이 변경됐습니다. 관리자에게 확인해 주세요.")
    if (payload.get("password_mode") != "reviewed_course_v1" or meta["stage"] not in ("preview", "confirm")
            or hashlib.sha256(file_path.read_bytes()).hexdigest() != meta["file_digest"]
            or not AIJobModel.objects.filter(job_id=job_id, tenant_id=str(tenant.pk), source_domain="students",
                                             job_type="excel_parsing", payload=payload).exists()):
        raise ExcelValidationError(CHANGED)
    prior = None
    lectures = Lecture.objects.filter(tenant=tenant, pk=meta["lecture"], is_system=False, is_active=True)
    if commit:
        prior = AIJobModel.objects.filter(tenant_id=str(tenant.pk), job_id=meta["preview_job_id"], status="DONE",
                                          job_type="excel_parsing", source_domain="students").first()
        expected = {"actor": actor.pk, "lecture": meta["lecture"], "file_digest": meta["file_digest"], "stage": "preview"}
        if (not prior or prior.payload.get("course_import") != expected
                or prior.payload.get("worksheet_name") != payload.get("worksheet_name")
                or prior.payload.get("confirmed_job_id") != str(job_id)
                or prior.payload.get("confirmed_choices") != [meta["student_notice"], meta["parent_notice"]]
                or not {meta["student_notice"], meta["parent_notice"]} <= {"skip", "auto"}):
            raise ExcelValidationError(CHANGED)
        lock_student_creation_tenant_reference(tenant_id=tenant.pk)
        lectures = lectures.select_for_update(no_key=True)
    lecture = lectures.first()
    if not lecture:
        raise ExcelValidationError("등록할 수 있는 강의를 다시 선택해 주세요.")
    reviewed = prior.result.payload["course_preview"] if prior else None
    preview, new, existing, locked_users = _review(tenant, lecture, rows, errors, file_title, prior=reviewed)
    preview["worksheet_name"] = payload.get("worksheet_name", "")
    if not commit:
        return {"course_preview": preview, "processed_by": "worker"}
    if reviewed != preview:
        raise ExcelValidationError(CHANGED)

    result = {"created": 0, "created_rows": [], "restored": [], "duplicates": [], "failed": []}
    if new:
        result = import_students_from_rows(
            tenant_id=tenant.pk, students_data=new, initial_password=initial_password,
            password_mode=payload["create_mode"], parent_initial_password=parent_initial_password,
            parent_initial_password_mode=payload.get("parent_initial_password_mode"),
            on_row_progress=on_row_progress, source_job_id=str(job_id), locked_user_ids=locked_users,
        )
        if result["restored"] or result["duplicates"]:
            raise ExcelValidationError(CHANGED)

    ids = [entry["student_id"] for entry in result["created_rows"] + existing]
    if ids:
        if len(set(ids)) != len(ids):
            raise ExcelValidationError(CHANGED)

        def add_only(locked_ids):
            # The review has excluded every existing membership, including withdrawals.
            # Any concurrent registration invalidates this decision. Never reactivate it.
            if Enrollment.objects.filter(tenant=tenant, lecture=lecture, student_id__in=locked_ids).exists():
                raise ExcelValidationError(CHANGED)
            saved = Enrollment.objects.bulk_create(
                [Enrollment(tenant=tenant, lecture=lecture, student_id=sid, status="ACTIVE") for sid in locked_ids],
                batch_size=500,
            )
            auto_assign_fees_on_roster(tenant=tenant, lecture=lecture, enrollments=saved)

        try:
            record_registration(
                tenant=tenant, actor_id=actor.pk, lecture_obj=lecture, students=ids, request_id=UUID(prior.job_id),
                student_notice=meta["student_notice"], parent_notice=meta["parent_notice"], enroll=add_only,
            )
        except (ReceiptConflict, InvalidRoster) as exc:
            raise ExcelValidationError(CHANGED) from exc
    result["failed"].extend(
        {"row": item["row"], "name": item["name"], "error": item["reason"],
         "reason_code": "invalid_row", "conflict_student_id": None}
        for item in preview["rows"] if item["status"] == "excluded"
    )
    result["failed"].sort(key=lambda item: item["row"])
    result.update(
        duplicates=existing, total=len(preview["rows"]), processed_by="worker",
        course_registration={
            "lecture": lecture.pk, "lecture_title": lecture.title, "request_id": prior.job_id,
            "student_first": preview["student_first"],
            "enrolled_count": len(ids), "already_count": preview["already_count"],
            "student_notice": meta["student_notice"], "parent_notice": meta["parent_notice"],
        },
    )
    return result
