"""Exercise roster uploads with the promoted API and Tools worker on a sealed QA tenant."""
import io

from apps.core.services.development_qa_queue_ack import require_acks
from apps.core.services.jsw_academy import jsw_enabled
from apps.core.services.wrong_note_development_scenario import api, poll, require, require_learning_scenario
from apps.domains.ai.models import AIJobModel
from apps.domains.enrollment.models import SessionEnrollment
from apps.domains.lectures.models import Session
from apps.domains.students.models import Student


def _workbook(current, previous=None, *, unnamed_style=False, extra=(), school_column=False):
    from openpyxl import Workbook

    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, row in (("보관", previous), ("현재", current)):
        if row is None:
            continue
        sheet = workbook.create_sheet(title)
        headers = ["이름", "학생전화번호", "학부모전화번호"]
        if len(row) >= 5:
            headers.extend(["학교급", "학년"])
        if len(row) == 6:
            headers.append("학교명" if school_column else "메모")
        sheet.append(headers)
        sheet.append(row)
        if title == "현재":
            for item in extra:
                sheet.append(item)
    stream = io.BytesIO()
    workbook.save(stream)
    if not unnamed_style:
        return stream.getvalue()

    # Some spreadsheet editors export the built-in style without its display name.
    from zipfile import ZipFile

    payload = io.BytesIO()
    with ZipFile(stream) as source, ZipFile(payload, "w") as target:
        for member in source.infolist():
            data = source.read(member)
            if member.filename == "xl/styles.xml":
                require(data.count(b'name="Normal"') == 1, "Unexpected synthetic Excel stylesheet")
                data = data.replace(b'name="Normal"', b"")
            target.writestr(member, data)
    return payload.getvalue()


def _verify_imported_pair(tenant, student_id, job_id):
    from apps.domains.students.services.account_notice import _decrypt

    paired = Student.objects.select_related("user", "parent__user").get(tenant=tenant, pk=student_id)
    require(paired.parent_id and paired.parent.tenant_id == tenant.pk
            and paired.user.tenant_id == paired.parent.user.tenant_id == tenant.pk
            and paired.user.is_active and paired.parent.user.is_active
            and paired.user_id != paired.parent.user_id and paired.pending_account_notice_origin_type == "excel_import"
            and paired.pending_account_notice_origin_id == str(job_id), "Excel account scope mismatch")
    require(paired.user.check_password(_decrypt(paired.pending_account_notice_student_password_ciphertext))
            and paired.parent.user.check_password(_decrypt(paired.pending_account_notice_parent_password_ciphertext)),
            "Excel account notice does not match both logins")


def _verify_initial_repair(http, tenant, student_id):
    """Exercise the Tools-created accounts through the candidate staff and family APIs."""
    import secrets
    import requests
    from apps.core.services.wrong_note_development_scenario import login
    from apps.domains.students.services.account_notice import _decrypt

    path = "students/repair_initial_passwords/"
    values = {"student_ids": [student_id], "student_password": "0" + secrets.token_hex(6),
              "parent_password": "0" + secrets.token_hex(6)}
    preview = api(http, "POST", path, json=values)
    require(not preview["applied"] and preview["eligible"] == 2 and preview["notices"] == 0,
            "Initial credential preview scope mismatch")
    commit = dict(values, preview_token=preview["preview_token"])
    api(http, "POST", path, 409, json=dict(commit, parent_password=values["student_password"]))
    saved = api(http, "POST", path, json=commit)
    require(saved["applied"] and saved["eligible"] == 2 and saved["notices"] == 0, "Correction did not persist")
    api(http, "POST", path, 409, json=commit)
    student = Student.objects.select_related("user", "parent__user").get(tenant=tenant, pk=student_id)
    for user, username, role in ((student.user, student.ps_number, "student"),
                                 (student.parent.user, student.parent_phone, "parent")):
        value = values[role + "_password"]
        require(user.token_version == 1 and user.must_change_password
                and _decrypt(getattr(student, f"pending_account_notice_{role}_password_ciphertext")) == value,
                "Initial notice did not follow correction")
        with requests.Session() as client:
            login(client, tenant, username, value)
            require(api(client, "GET", "core/me/")["id"] == user.pk, "Repaired login mismatch")


def verify_excel_roster(http, tenant, seal, enrollment, peer):
    from django.db.models import Q
    from apps.domains.messaging.models import NotificationLog, ScheduledNotification

    require_learning_scenario(tenant, seal)
    require(jsw_enabled(tenant) and enrollment.tenant_id == peer.tenant_id == tenant.pk
            and enrollment.lecture_id == peer.lecture_id and enrollment.student_id != peer.student_id,
            "Unexpected development Excel scope")
    receipts = []

    def upload(path, domain, content, fields):
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        sent = api(http, "POST", path, 202, data=fields, files={"file": ("qa.xlsx", content, mime)})
        job_id = sent["job_id"]
        endpoint = path.split("/")[0]
        reply = poll(lambda: api(http, "GET", f"{endpoint}/excel_job_status/{job_id}/"),
                     lambda row: row["status"] == "DONE",
                     lambda row: row["status"] in {"REJECTED_BAD_INPUT", "FAILED", "REVIEW_REQUIRED"}, "Tools roster", 120)
        job = AIJobModel.objects.get(tenant_id=str(tenant.pk), job_id=job_id, source_domain=domain,
                                     job_type="excel_parsing", status="DONE", completed_at__isnull=False,
                                     created_at__gte=seal.created_at)
        require(reply["job_id"] == job_id and reply["job_type"] == job.job_type and job_id not in receipts
                and job.payload.get("worksheet_name") == fields.get("worksheet_name")
                and job.payload.get("session_id") == fields.get("session_id"), "Unexpected Excel job")
        require_acks(seal, [job])
        receipts.append(job_id)
        return reply["result"]

    # Keep both new students unenrolled. No initial account notices should be sent.
    def deliveries():
        return (NotificationLog.objects.filter(Q(tenant=tenant) | Q(source_tenant=tenant)).count(),
                ScheduledNotification.objects.filter(tenant=tenant).count())

    initial_deliveries = deliveries()
    selected = {"worksheet_name": "현재"}
    name = "합성명단학생"
    paired_name = "합성가족학생"
    before = set(Student.objects.filter(tenant=tenant).values_list("pk", flat=True))
    result = upload("students/bulk_create_from_excel/", "students",
                    _workbook([name, "01000009764", None, "초등", 6], ["보관학생", "01000009765", None], unnamed_style=True,
                              extra=([paired_name, "01000009891", "01000009892"],)),
                    {**selected, "password_mode": "random", "parent_initial_password_mode": "random"})
    require(result["total"] == result["created"] == len(result["created_rows"]) == 2
            and not result["failed"] and not result["duplicates"] and not result["restored"],
            "Unexpected Excel student import")
    student_id, paired_id = [item["student_id"] for item in result["created_rows"]]
    elementary = api(http, "GET", f"students/{student_id}/")
    standard = api(http, "GET", f"students/{paired_id}/")
    require(elementary["school_type"] == "ELEMENTARY" and elementary["grade"] == 6
            and not elementary["elementary_school"] and standard["school_type"] == "HIGH"
            and Student.objects.filter(tenant=tenant, pk=student_id, school_type="ELEMENTARY",
                                       grade=6, elementary_school__isnull=True).exists()
            and Student.objects.filter(tenant=tenant, pk=paired_id, school_type="HIGH").exists(),
            "Mixed school levels did not survive worker import and staff readback")
    require(student_id != paired_id and not before.intersection({student_id, paired_id})
            and elementary["name"] == name
            and standard["name"] == paired_name
            and Student.objects.filter(tenant=tenant, pk=student_id, parent__isnull=True).exists()
            and set(Student.objects.filter(tenant=tenant).values_list("pk", flat=True)) == before | {student_id, paired_id},
            "Selected student did not persist in isolation")
    _verify_imported_pair(tenant, paired_id, receipts[-1])
    _verify_initial_repair(http, tenant, paired_id)
    _verify_imported_pair(tenant, paired_id, receipts[-1])
    registration_job = receipts[-1]
    changed = upload("students/bulk_create_from_excel/", "students",
                     _workbook([name, "01000009764", None, None, None, "합성 메모"],
                               extra=([paired_name, "01000009891", "01000009892", None, 2],
                                      ["다른 이름", "01000009767", "오류", None, 3])),
                     {**selected, "password_mode": "random", "existing_student_mode": "update"})
    progress = api(http, "GET", f"jobs/{receipts[-1]}/progress/")
    require(changed["created"] == 0 and not changed.get("credentials") and not changed["duplicates"]
            and [item["student_id"] for item in changed["updated"]] == [student_id, paired_id]
            and [item["row"] for item in changed["failed"]] == [4]
            and progress["result"]["updated"] == changed["updated"], "Profile update result mismatch")
    saved = api(http, "GET", f"students/{student_id}/")
    require(saved["memo"] == "합성 메모" and saved["school_type"] == "ELEMENTARY" and saved["grade"] == 6
            and api(http, "GET", f"students/{paired_id}/")["grade"] == 2
            and set(Student.objects.filter(tenant=tenant).values_list("pk", flat=True)) == before | {student_id, paired_id},
            "Excel partial update did not preserve the roster")
    _verify_imported_pair(tenant, paired_id, registration_job)
    require(deliveries() == initial_deliveries, "Excel import unexpectedly requested a notice")

    # Two enrolled fixtures have no pending notices. Replay via the original single-sheet
    # contract to prove both callers converge on the same session membership.
    lesson = Session.objects.create(lecture=enrollment.lecture, order=906, title="합성 명단 검증")
    fields = {"lecture_id": enrollment.lecture_id, "session_id": lesson.pk}
    current = [enrollment.student.name, enrollment.student.phone, None]
    other = [peer.student.name, peer.student.phone, None]
    member_ids = []
    for previous, options in ((other, selected), (None, {})):
        result = upload("enrollments/lecture_enroll_from_excel/", "enrollment",
                        _workbook(current, previous), {**fields, **options})
        require(result["total"] == result["enrolled_count"] == result["session_enrolled_count"] == 1
                and result["session_id"] == lesson.pk and result["excluded_count"] == result["created_students_count"] == 0,
                "Unexpected Excel session import")
        rows = api(http, "GET", "enrollments/session-enrollments/", params={"session": lesson.pk})
        member = SessionEnrollment.objects.get(tenant=tenant, session=lesson)
        require(member.enrollment_id == enrollment.pk and len(rows) == 1 and rows[0]["id"] == member.pk
                and rows[0]["student_id"] == enrollment.student_id, "Excel session readback mismatch")
        member_ids.append(member.pk)
    require(member_ids[0] == member_ids[1], "Excel retry replaced a session membership")
    # Mixed roster, one review, one durable receipt. Never send a real QA notice.
    combined = _workbook([name, "01000009764", None, "초등", 6, None], unnamed_style=True, school_column=True,
                         extra=(["합성통합등록", "01000009766", None, None, 2, "고양중학교"],
                                current, ["잘못된번호", "123", None]))
    fields = {"lecture": enrollment.lecture_id}
    reviewed = upload("students/course-import-preview/", "students", combined, fields)["course_preview"]
    preview_id = receipts[-1]
    require((reviewed["new_count"], reviewed["existing_count"], reviewed["already_count"],
             reviewed["excluded_count"]) == (1, 1, 1, 1)
            and not Student.objects.filter(tenant=tenant, name="합성통합등록").exists(), "Review mutated the roster")
    choices = dict(fields, preview_job_id=preview_id, student_notice="skip", parent_notice="skip",
                   password_mode="random")
    registered = upload("students/course-import-confirm/", "students", combined, choices)
    require(registered["created"] == 1 and registered["course_registration"]["enrolled_count"] == 2
            and registered["course_registration"]["request_id"] == preview_id, "Combined roster import failed")
    new_id = registered["created_rows"][0]["student_id"]
    middle = api(http, "GET", f"students/{new_id}/")
    require(middle["school_type"] == "MIDDLE" and middle["grade"] == 2
            and middle["middle_school"] == "고양중학교" and not middle["high_school"]
            and Student.objects.filter(tenant=tenant, pk=new_id, school_type="MIDDLE", grade=2,
                                       middle_school="고양중학교", high_school__isnull=True).exists(),
            "School level did not survive course review and registration")
    persisted = api(http, "GET", f"students/excel_job_status/{preview_id}/")
    require(persisted["result"]["course_preview"]["confirmed_job_id"] == receipts[-1], "Lost confirmation link")
    notice = api(http, "GET", "enrollments/registration-notices/",
                 params={"lecture": enrollment.lecture_id, "request_id": preview_id})
    require({item["id"] for item in notice["students"]} == {student_id, new_id}
            and all(item[role]["status"] == "skipped" for item in notice["students"] for role in ("student", "parent")),
            "Account notice choices or students changed")
    listing = api(http, "GET", "enrollments/", params={"lecture": enrollment.lecture_id})
    enrolled = listing if isinstance(listing, list) else listing["results"]
    require({new_id, student_id} <= {row["student"]["id"] for row in enrolled if row["status"] == "ACTIVE"}
            and not SessionEnrollment.objects.filter(tenant=tenant, enrollment__student_id__in=[new_id, student_id]).exists(),
            "Expected lecture enrollment without implicit sessions")
    return receipts
