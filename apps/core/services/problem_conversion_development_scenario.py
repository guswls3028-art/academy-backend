"""Verify the two-question review on the exact isolated AI worker."""
import io
import json
import re
import time
import zipfile

from reportlab.pdfgen.canvas import Canvas

from apps.core.services.development_qa_ownership import WRONG_NOTE_SETUP_SCHEMA
from apps.core.services.development_qa_queue_ack import require_acks
from apps.domains.ai.models import AIJobModel, AIResultModel
from apps.domains.tools.problem_studio.models import ProblemReviewReport, ProblemStudioConversion


_QUESTIONS = (("Find the sum of 12 and 5.", "17"), ("Find the product of 6 and 4.", "24"))


def _paper():
    output = io.BytesIO()
    pdf = Canvas(output, pagesize=(595, 842))
    for number, (prompt, _) in enumerate(_QUESTIONS, 1):
        pdf.drawString(52, 760 - 250 * (number - 1), f"{number}. {prompt}")
    pdf.save()
    return output.getvalue()


def _check_scope(http, tenant, seal):
    from apps.core.services.wrong_note_development_scenario import require

    require(seal.action == "development.wrong-note.setup" and seal.result == "success"
            and seal.target_tenant_id == tenant.pk and tenant.code.startswith("qa-ymath-realuse-wn-")
            and seal.payload.get("schema") == WRONG_NOTE_SETUP_SCHEMA
            and seal.payload.get("tenant_code") == tenant.code and seal.payload.get("tenant_id") == tenant.pk
            and http.headers.get("X-Tenant-Code") == tenant.code, "Expected the sealed conversion QA scope")


def verify_conversion_review(http, tenant, seal):
    from apps.core.services.wrong_note_development_scenario import api, download_print_file, poll, require

    _check_scope(http, tenant, seal)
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


def verify_review_archive(http, tenant, seal):
    from apps.core.services.wrong_note_development_scenario import api, poll, require
    from apps.infrastructure.storage.r2 import head_object_r2_storage

    _check_scope(http, tenant, seal)
    root = "tools/problem-review/reports/"
    submitted = time.monotonic()
    ticket = api(http, "POST", root, 202, data={"external_ai_confirmed": "true",
                 "metadata": json.dumps({"title": "QA arithmetic", "subject": "Math"})},
                 files={"source_files": ("qa-review.pdf", _paper(), "application/pdf")})
    path = f"{root}{ticket['id']}/"
    review = poll(lambda: api(http, "GET", path), lambda r: r["status"] == "draft",
                  lambda r: r["status"] == "failed", "Report analysis", 480)
    elapsed_ms = round((time.monotonic() - submitted) * 1000)
    report = ProblemReviewReport.objects.get(pk=ticket["id"], tenant=tenant)
    job = AIJobModel.objects.get(job_id=report.analysis_job_id, tenant_id=str(tenant.pk),
                                 job_type="problem_review_analysis", status="DONE")
    key = f"tenants/{tenant.pk}/tools/problem-review/tmp/{report.pk}/sources.zip"
    require(job.source_domain == "tools_problem_review" and job.source_id == str(report.pk)
            and job.payload.get("source_archive_key") == key and job.completed_at
            and str(job.payload.get("request_user_id")) == str(report.requested_by_id),
            "Report job identity mismatch")
    require_acks(seal, [job], wait_seconds=60)
    require(head_object_r2_storage(key=key) == (False, 0), "Report archive survived terminal processing")
    result = AIResultModel.objects.get(job=job).payload
    require(result["generation_engine"] == "ai" and review["source_summary"]["question_count"] == 2
            and api(http, "GET", path)["draft"] == review["draft"], "Missing or unstable report")
    questions = review["draft"]["questions"]
    require(len(questions) == 2 and all(q["source_number"] == i and prompt in q["source_excerpt"]
            for i, (q, (prompt, _)) in enumerate(zip(questions, _QUESTIONS, strict=True), 1)),
            "Incorrect report source excerpts")
    draft = review["draft"]
    require(all(q["key_point"] and q["review_status"] == "unverified" and not q["answer"] and not q["points"]
                for q in questions) and not draft["summary"]["total_points"]
            and 3 <= len(draft["assessment_axes"]) <= 5 and draft["key_items"]
            and all(item["evidence"] and len(item["collapse_branches"]) == 3 and len(item["recovery_steps"]) == 4
                    and item["question_numbers"] and set(item["question_numbers"]) <= {"1", "2"}
                    for item in draft["key_items"])
            and all(draft["recovery_protocol"].values()) and all(draft["parent_guidance"].values())
            and all(draft["conclusion"].values()), "Missing or ungrounded report sections")
    return {"acknowledged_job": job.job_id, "report_items": len(questions), "archive_deleted": True,
            "upload_to_review_ms": elapsed_ms, "assessment_axes": len(draft["assessment_axes"]),
            "key_items": len(draft["key_items"])}
