"""Verify the two-question review on the exact isolated AI worker."""
import io
import json
import re
import zipfile

from reportlab.pdfgen.canvas import Canvas

from apps.core.services.development_qa_ownership import WRONG_NOTE_SETUP_SCHEMA
from apps.core.services.development_qa_queue_ack import require_acks
from apps.domains.ai.models import AIJobModel
from apps.domains.tools.problem_studio.models import ProblemStudioConversion


_QUESTIONS = (("Find the sum of 12 and 5.", "17"), ("Find the product of 6 and 4.", "24"))


def _paper():
    output = io.BytesIO()
    pdf = Canvas(output, pagesize=(595, 842))
    for number, (prompt, _) in enumerate(_QUESTIONS, 1):
        pdf.drawString(52, 760 - 250 * (number - 1), f"{number}. {prompt}")
    pdf.save()
    return output.getvalue()


def verify_conversion_review(http, tenant, seal):
    from apps.core.services.wrong_note_development_scenario import api, download_print_file, poll, require

    require(seal.action == "development.wrong-note.setup" and seal.result == "success"
            and seal.target_tenant_id == tenant.pk and tenant.code.startswith("qa-ymath-realuse-wn-")
            and seal.payload.get("schema") == WRONG_NOTE_SETUP_SCHEMA
            and seal.payload.get("tenant_code") == tenant.code and seal.payload.get("tenant_id") == tenant.pk
            and http.headers.get("X-Tenant-Code") == tenant.code, "Expected the sealed conversion QA scope")
    root = "tools/problem-studio/conversions/"
    options = {"level": "explanations", "external_ai_confirmed": True, "redraw": False}
    ticket = api(http, "POST", root, 202, data={"payload": json.dumps({"options": options})},
                 files={"source_files": ("qa-review.pdf", _paper(), "application/pdf")})
    path = f"{root}{ticket['id']}/"
    review = poll(lambda: api(http, "GET", path), lambda r: r["status"] == "REVIEW",
                  lambda r: r["status"] in ("FAILED", "DONE"), "Conversion review", 180)
    questions = review["document"]["questions"]
    require(len(questions) == review["review_count"] == 2 and len(review["document"]["pages"]) == 1,
            "Incomplete conversion or unexpected automatic approval")
    for number, (question, (prompt, answer)) in enumerate(zip(questions, _QUESTIONS, strict=True), 1):
        require(question["source_number"] == number and question["page_index"] == 0
                and question["prompt"] == question["original"]["prompt"] == prompt
                and question["analysis_complete"] and not question["reviewed"]
                and re.findall(r"[-−]?\d+", question["answer"]) == [answer] and question["explanation"].strip(),
                "Missing, reordered or incorrect conversion proposal")
    row = ProblemStudioConversion.objects.get(pk=ticket["id"], tenant=tenant)
    job = poll(lambda: AIJobModel.objects.get(job_id=row.job_id, tenant_id=str(tenant.pk)),
               lambda j: j.status == "DONE" and j.completed_at, lambda j: j.status in ("FAILED", "CANCELLED"),
               "Conversion completion", 45)
    require(job.job_type == "problem_studio_transcription" and job.source_domain == "tools_problem_studio_conversion"
            and job.source_id == str(row.pk) and job.payload.get("operation_token") == row.operation["token"]
            and str(job.payload.get("request_user_id")) == str(row.owner_id), "Conversion job identity mismatch")
    require_acks(seal, [job])
    key = row.artifacts["manuscript"]["key"]
    require(key.startswith(f"tenants/{tenant.pk}/tools/problem-studio/conversions/{row.pk}/"),
            "Unexpected conversion artifact scope")
    data = download_print_file(review["artifacts"]["manuscript"]["url"], key, "conversion HWPX")
    with zipfile.ZipFile(io.BytesIO(data)) as doc:
        require(doc.testzip() is None and doc.read("mimetype") == b"application/hwp+zip"
                and doc.read("Contents/section0.xml"), "Invalid conversion draft")

    edit = {"question_id": questions[0]["id"], "version": review["version"],
            "question": {"explanation": "QA teacher revision"}}
    saved = api(http, "PATCH", path, json=edit)
    api(http, "PATCH", path, 409, json={**edit, "question": {"answer": "stale"}})
    fresh = api(http, "GET", path)
    first, second = fresh["document"]["questions"]
    require(fresh["version"] == saved["version"] == review["version"] + 1 and not fresh["artifacts"]
            and first["explanation"] == "QA teacher revision" and first["answer"] == questions[0]["answer"]
            and second["answer"] == questions[1]["answer"] and second["explanation"] == questions[1]["explanation"],
            "Teacher edit or sibling checkpoint did not persist")
    return {"reviewed_by_model": len(questions), "acknowledged_job": job.job_id, "teacher_edit_reloaded": True}
