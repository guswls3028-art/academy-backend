"""Exercise roster uploads with the promoted API and Tools worker on a sealed QA tenant."""
import io

from apps.core.services.development_qa_queue_ack import require_acks
from apps.core.services.jsw_academy import jsw_enabled
from apps.core.services.wrong_note_development_scenario import api, poll, require, require_learning_scenario
from apps.domains.ai.models import AIJobModel
from apps.domains.enrollment.models import SessionEnrollment
from apps.domains.lectures.models import Session
from apps.domains.students.models import Student


def _workbook(current, previous=None, *, unnamed_style=False):
    from openpyxl import Workbook

    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, row in (("보관", previous), ("현재", current)):
        if row is None:
            continue
        sheet = workbook.create_sheet(title)
        sheet.append(["이름", "학생전화번호", "학부모전화번호"])
        sheet.append(row)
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


def verify_excel_roster(http, tenant, seal, enrollment, peer):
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

    # A student-only phone is valid in this academy. Leave the new account unenrolled
    # so this check never requests an initial account notice.
    selected = {"worksheet_name": "현재"}
    name = "합성명단학생"
    before = set(Student.objects.filter(tenant=tenant).values_list("pk", flat=True))
    result = upload("students/bulk_create_from_excel/", "students",
                    _workbook([name, "01000009764", None], ["보관학생", "01000009765", None], unnamed_style=True),
                    {**selected, "password_mode": "random"})
    require(result["total"] == result["created"] == len(result["created_rows"]) == 1
            and not result["failed"] and not result["duplicates"] and not result["restored"],
            "Unexpected Excel student import")
    student_id = result["created_rows"][0]["student_id"]
    require(student_id not in before and api(http, "GET", f"students/{student_id}/")["name"] == name
            and set(Student.objects.filter(tenant=tenant).values_list("pk", flat=True)) == before | {student_id},
            "Selected student did not persist in isolation")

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
    return receipts
