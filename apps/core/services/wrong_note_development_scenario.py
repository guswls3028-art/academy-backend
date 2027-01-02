"""Exercise the candidate's public API and verify the two students' actual ZIP members."""
import io
import json
import os
import uuid
import re
import time
import zipfile
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote, urlsplit

import fitz
import requests
from django.conf import settings
from django.core.management.base import CommandError
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from apps.core.models import OpsAuditLog, Program, TenantMembership
from apps.core.services.jsw_academy import jsw_enabled
from apps.core.services.learning_features import learning_features_enabled
from apps.core.services.development_qa_ownership import WRONG_NOTE_SETUP_SCHEMA
from apps.core.models.user import user_display_username
from apps.core.services.development_qa_queue_ack import require_acks
from apps.domains.ai.models import AIJobModel
from apps.domains.enrollment.models import Enrollment
from apps.domains.exams.models import AnswerKey, Exam, ExamEnrollment, ExamQuestion, Sheet
from apps.domains.homework.models import HomeworkAssignment
from apps.domains.homework_results.models import Homework, HomeworkScore
from apps.domains.lectures.models import Lecture, Session
from apps.domains.results.models import ExamAttempt, Result, WrongNotePDF
from apps.domains.results.services.wrong_note_batch_archive import batch_archive_key, student_filename


def require(condition, detail):
    if not condition:
        raise CommandError(detail)


def expected_answer(number):
    return str((number - 1) % 5 + 1)


def synthetic_paper(count, *, numbered_paper=False):
    """A wholly synthetic two-column paper, with independently numbered solutions."""
    font = Path(settings.BASE_DIR) / "domains/assets/omr/renderer/fonts/NotoSansKR-Regular.ttf"
    pdfmetrics.registerFont(TTFont("QaExam", str(font)))
    buffer = io.BytesIO()
    pdf = Canvas(buffer, pagesize=(595, 842))

    def line(x, y, text, size=11):
        pdf.setFont("QaExam", size)
        pdf.drawString(x, 842 - y, text)

    choices = "①②③④⑤"
    for first in range(1, count + 1, 5):
        if numbered_paper:
            line(46, 40, "검증용 평가 · 2학년 과목코드 03", 15)
            pdf.rect(28, 42, 539, 740)
            pdf.line(297.5, 42, 297.5, 782)
            line(48, 76, "[1~3] 다음 자료를 읽고 물음에 답하시오.", 9)
            line(48, 90, "All numbers are positive integers.", 9)
        else:
            line(46, 34 if first == 6 else 56, "검증용 평가 · 수리 영역", 15)
        if first == 6:
            line(48, 74, "[6~8] 다음 자료를 읽고 물음에 답하시오.", 9)
            line(48, 90, "모든 수는 양의 정수입니다.", 9)
        # Write the first page across rows so each pair of stems shares one
        # PDF text block. The remaining pages keep the ordinary column order.
        lines = []
        for slot, n in enumerate(range(first, min(first + 5, count + 1))):
            column, row = (0, slot) if slot < 3 else (1, slot - 3)
            x, y = 48 + column * 255, 110 + row * 220
            if first == 6 and column:
                x += 24
            # The short form exercises two alternate labels in the deployed worker.
            label = {1: "[1]", 4: "Q4."}.get(n, f"{n}.") if count == 5 and not numbered_paper else f"{n}."
            if n in (1, 4):
                lines.append((x, y, f"{label} ({n} + 1) 의 값은?", 9))
            elif n in (2, 5):
                lines.extend([(x, y, f"{n}. Let x be {n}.", 9), (x, y + 11, "What is x + 1?", 9)])
            else:
                lines.append((x, y, f"{n}. 다음 중 {n} + 1 의 값은 무엇입니까?", 9))
            pdf.roundRect(x, 842 - y - 66, 185, 38, 4, stroke=1)
            lines.append((x + 8, y + 51, f"{n} + 1 = □", 11))
            options = "   ".join(f"{choice} {n + 1 + ((i - (n - 1)) % 5)}" for i, choice in enumerate(choices))
            lines.append((x, y + 101, options, 9))
        if first == 1:
            lines.sort(key=lambda item: item[1])
        for args in lines:
            line(*args)
        pdf.showPage()
    for first in range(1, count + 1, 8):
        if numbered_paper:
            line(45, 42, "정답 및 해설", 16)
            for n in range(1, count + 1):
                line(48 + (n - 1) * 52, 70, f"{n} {choices[(n - 1) % 5]}")
        else:
            line(45, 52, "빠른 정답" if first == 1 else "선생님 풀이", 16)
        for slot, n in enumerate(range(first, min(first + 8, count + 1))):
            column, row = divmod(slot, 4)
            x, y = 48 + column * 255, 106 + row * 148
            choice = choices[(n - 1) % 5]
            line(x, y, f"{n}) {choice} [자료 {n}]" if numbered_paper else f"{n}. [답] {choice}")
            line(x, y + 25, "[풀이]")
            line(x, y + 45, f"확인용 풀이 {n}번")
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


class UncertainWrite(CommandError):
    """A disconnected HTTP writer can still commit after the client returns."""


def api(session, method, path, expected=200, *, binary=False, **kwargs):
    try:
        response = session.request(method, f"http://127.0.0.1:8000/api/v1/{path}",
                                   timeout=(5, 60), allow_redirects=False, **kwargs)
    except requests.RequestException:
        if method != "GET":
            raise UncertainWrite(f"Unconfirmed development write to {path}") from None
        raise CommandError(f"Development read failed for {path}") from None
    require(response.status_code == expected, f"{method} {path} returned {response.status_code}")
    return response.content if binary else response.json()


def login(http, tenant, username, password):
    http.trust_env = False
    http.headers["X-Tenant-Code"] = tenant.code
    token = api(http, "POST", "token/", json={"username": username, "password": password})
    http.headers["Authorization"] = f"Bearer {token['access']}"


def poll(read, complete, failed, label, timeout=300):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = read()
        require(not failed(value), f"{label} failed")
        if complete(value):
            return value
        time.sleep(2)
    raise CommandError(f"{label} did not complete within {timeout}s")


def verify_pdf(data, name, expected_numbers, *, shared_reference=None):
    problem_numbers, answer_pairs = [], []
    references = []
    with fitz.open(stream=data, filetype="pdf") as pdf:
        require(pdf.metadata.get("title") == f"{name} 오답노트", "PDF student identity differs")
        for page in pdf:
            text = page.get_text()
            references.extend(re.findall(r"공통 지문은 \d+쪽 \d+번 참조", text))
            numbers = [int(n) for n in re.findall(r"(?m)^\s*(\d+)번\s*$", text)]
            if not numbers:
                continue
            answer = re.search(r"(?m)^정답\s+([1-5])\s*$", text)
            if answer:
                require(len(numbers) == 1, "Answer page has ambiguous question number")
                answer_pairs.append((numbers[0], answer[1]))
            else:
                require(len(page.get_images()) >= len(numbers), "Selected problem image is missing")
                problem_numbers.extend(numbers)
    require(sorted(problem_numbers) == sorted(expected_numbers), "PDF problem selection differs")
    require(references == ([shared_reference] if shared_reference else []), "Wrong shared passage reference")
    require(sorted(answer_pairs) == sorted((n, expected_answer(n)) for n in expected_numbers),
            "PDF answer key differs")


def verify_segmentation_retry(exam, seal):
    """Exercise deferred dispatch in the QA command only. No synthetic job may reach a worker."""
    from unittest.mock import patch

    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.db import transaction
    from django.test import TestCase
    from rest_framework.test import APIRequestFactory

    from apps.domains.ai import gateway
    from apps.domains.ai.callbacks import dispatch_ai_result_to_domain
    from apps.domains.exams.serializers import exam_asset as asset_serializer
    from apps.domains.exams.views import exam_asset_view as assets
    from apps.domains.exams.views import pdf_question_extract_view as extract

    require_learning_scenario(exam.tenant, seal)
    jobs = AIJobModel.objects.filter(tenant_id=str(exam.tenant_id), source_domain="exams",
                                     source_id=str(exam.pk), job_type="question_segmentation")
    paper = synthetic_paper(1)

    def check_empty():
        exam.refresh_from_db()
        require(exam.segmentation_status == "none" and not exam.source_filename
                and not exam.assets.exists() and not jobs.exists(),
                "Segmentation retry requires an empty QA exam before and after rollback")

    def submit():
        request = APIRequestFactory().post("/api/v1/exams/pdf-extract/", {
            "exam_id": exam.pk, "file": SimpleUploadedFile("retry.pdf", paper, "application/pdf"),
        }, format="multipart")
        request.tenant = exam.tenant
        view = extract.PdfQuestionExtractView()
        # The ordinary authenticated HTTP upload follows after rollback.
        with TestCase.captureOnCommitCallbacks(execute=True):
            response = view.post(view.initialize_request(request))
        exam.refresh_from_db()
        return response

    def attach(asset_type):
        request = APIRequestFactory().post(f"/api/v1/exams/{exam.pk}/assets/", {
            "asset_type": asset_type, "file": SimpleUploadedFile("attachment.pdf", paper, "application/pdf"),
        }, format="multipart")
        request.tenant = exam.tenant
        view = assets.ExamAssetView()
        response = view.post(view.initialize_request(request), exam_id=exam.pk)
        require(response.status_code == 201 and response.data.get("file_key")
                and exam.assets.filter(asset_type=asset_type, file_key=response.data["file_key"]).exists(),
                f"Separate {asset_type} upload did not persist")
        return response.data["file_key"]

    check_empty()
    with (
        transaction.atomic(),
        patch.object(extract, "upload_fileobj_to_r2_storage") as upload,
        patch.object(extract, "delete_object_r2_storage") as discard,
        patch.object(extract, "generate_presigned_download_url", side_effect=lambda *, key: f"https://qa.invalid/{key}"),
        patch.object(extract, "sign_ai_asset", return_value="https://qa.invalid/asset"),
        patch.object(assets, "upload_fileobj_to_r2"),
        patch.object(assets, "delete_object_r2_ai") as discard_asset,
        patch.object(asset_serializer, "generate_presigned_get_url", return_value="https://qa.invalid/asset"),
        patch.object(asset_serializer, "generate_presigned_get_url_storage", return_value="https://qa.invalid/source"),
        patch.object(gateway, "publish_job", side_effect=[False, False, True]) as publish,
    ):
        # Interleave a teacher's independent save between the source snapshot and its locked recheck.
        with transaction.atomic():
            answers = []
            upload.side_effect = lambda **_: answers.append(attach("answer_source"))
            conflict = submit()
            upload.side_effect = None
            require(conflict.status_code == 409 and len(answers) == 1 and exam.segmentation_status == "none"
                    and dict(exam.assets.values_list("asset_type", "file_key")) == {"answer_source": answers[0]}
                    and not discard_asset.called and not jobs.exists() and not publish.called,
                    "Segmentation did not preserve a concurrently attached answer key")
            discard.assert_called_once_with(key=upload.call_args.kwargs["key"])
            transaction.set_rollback(True)
        check_empty()

        for result in ({"ok": False, "job_id": str(uuid.uuid4())}, {"ok": True, "job_id": None}):
            with patch.object(extract, "dispatch_ai_job", return_value=result), patch.object(extract.logger, "exception"):
                rejected = submit()
            require(rejected.status_code == 503 and rejected.data.get("detail")
                    and not rejected.data.get("processing_started") and exam.segmentation_status == "failed"
                    and not exam.assets.exists() and not jobs.exists() and not publish.called,
                    "Rejected segmentation left a running request or replaced the source")

        # Capture repeated operator signals locally, without reporting a synthetic incident.
        for attempt in (1, 2):
            with patch.object(gateway.logger, "exception") as signal:
                failed = submit()
            require(failed.status_code == 202 and signal.called and publish.call_count == attempt
                    and jobs.filter(job_id=failed.data["job_id"], status="FAILED", completed_at__isnull=False).exists()
                    and jobs.count() == attempt and exam.segmentation_status == "failed",
                    "Failed publication was not signalled or left segmentation processing")
        retry = submit()
        require(retry.status_code == 202 and retry.data.get("processing_started") and publish.call_count == 3
                and jobs.filter(job_id=retry.data["job_id"], status="PENDING").exists()
                and exam.segmentation_status == "processing", "Failed segmentation could not be retried")
        attach("omr_sheet")
        handled = dispatch_ai_result_to_domain(
            job_id=failed.data["job_id"], status="FAILED", result_payload={}, error="queue_publish_failed",
            source_domain="exams", source_id=str(exam.pk),
        )
        exam.refresh_from_db()
        require(handled and exam.segmentation_status == "processing" and not exam.question_proposals.exists(),
                "A repeated terminal callback overwrote the new segmentation")
        # Cleanup requires real queue acknowledgements for every committed job.
        transaction.set_rollback(True)
    check_empty()


def segment_and_approve(http, exam, count, *, attach_answers=False, numbered_paper=False, separate_teacher=False):
    paper = synthetic_paper(count, numbered_paper=numbered_paper)
    files = {"file": ("synthetic-science.pdf", paper, "application/pdf")}
    if separate_teacher:
        with fitz.open(stream=paper, filetype="pdf") as combined:
            require(len(combined) == 2, "Expected one question page and one teacher page")
            for field, index in (("file", 0), ("explanation_file", 1)):
                with fitz.open() as part:
                    part.insert_pdf(combined, from_page=index, to_page=index)
                    files[field] = (f"{field}.pdf", part.tobytes(), "application/pdf")
    if attach_answers:
        with fitz.open() as answers:
            page = answers.new_page()
            # A surplus key must remain visible and cannot create a canonical question.
            for number in range(1, count + 2):
                page.insert_text((60, 50 + number * 30), f"{number}. {expected_answer(number)}")
            files["answer_file"] = ("answers.pdf", answers.tobytes(), "application/pdf")
    submitted_at = time.monotonic()
    uploaded = api(http, "POST", "exams/pdf-extract/", 202, data={"exam_id": exam.pk}, files=files)
    require(uploaded.get("processing_started") and uploaded.get("job_id"), "Segmentation was not queued")
    review_path = f"exams/{exam.pk}/segmentation-review/"
    review = poll(lambda: api(http, "GET", review_path), lambda r: r["status"] == "review_required",
                  lambda r: r["status"] == "failed", "Question segmentation", 420)
    review_ms = round((time.monotonic() - submitted_at) * 1000)
    items = review["items"]
    require(len(items) == count and {row["number"] for row in items} == set(range(1, count + 1))
            and review["paired_source_status"] == ("partial" if attach_answers else "complete")
            and review["requires_segmentation_acknowledgement"] is attach_answers
            and review["unmatched_answer_numbers"] == ([count + 1] if attach_answers else [])
            and review["answer_source_requested"]
            and all(row["problem_image_url"] and row["answer"] == expected_answer(row["number"]) for row in items),
            "Synthetic PDF question or paired answer extraction differs")
    # The first page is laid out in PDF points and rendered at 200 dpi.
    # Check the persisted crop against the stem, diagram and final choices.
    boxes = dict(exam.question_proposals.filter(page_index=0).values_list("number", "region_meta"))
    for n in range(1, min(5, count) + 1):
        box = boxes[n]
        x, y, w, h = (box[key] * 72 / 200 for key in ("x", "y", "w", "h"))
        stem_x = 48 if n <= 3 else 303
        stem_y = 110 + ((n - 1) % 3) * 220
        require(x <= stem_x and x + w >= stem_x + 185 and y < stem_y and y + h > stem_y + 101
                and (x + w < 303 if n <= 3 else x > 233), "Question crop crosses columns or clips content")
    if separate_teacher:
        require(review["explanation_source_requested"] and not AnswerKey.objects.filter(exam=exam).exists()
                and all(row["explanation_image_url"] and row["answer_source_image_url"] for row in items),
                "Teacher PDF did not yield review-only choices with original images")
    if attach_answers:
        require(all(row["answer_source_image_url"] for row in items), "Attached answer page missing")
    progress = api(http, "GET", f"jobs/{uploaded['job_id']}/").get("progress") or {}
    require(progress.get("step") == "done" and progress.get("percent") == 100,
            "Segmentation progress did not finish after source matching")
    approval = {"items": [{k: row[k] for k in ("id", "number", "answer", "included")} for row in items]}
    if attach_answers:
        api(http, "POST", review_path + "approve/", 400, json=approval)
        require(api(http, "GET", review_path)["status"] == "review_required",
                "Unacknowledged warning did not preserve pending proposals")
        approval["acknowledge_segmentation_warnings"] = True
    else:
        require(review["grading_mode"] == "choice" and review["choice_question_count"] == count,
                "Review does not reflect the ordinary exam's choice boundary")
        approval.update(reviewed_grading_mode="choice", reviewed_choice_count=count)
        invalid = [{**row, "number": count + 1 if row["number"] == count else row["number"]}
                   for row in approval["items"]]
        api(http, "POST", review_path + "approve/", 400, json={**approval, "items": invalid})
        require(api(http, "GET", review_path)["status"] == "review_required",
                "A missing OMR slot consumed the pending review")
    images = f"exams/{exam.pk}/question-images/"
    if attach_answers:
        # Exercise staff edits on this tenant's real rendered workbook, including
        # a stale tab. Do not change the answers or the passage fixture.
        row = next(r for r in items if r["number"] == 2)
        data = {"kind": "problem", "id": row["id"], "image_version": row["image_version"]}
        png = api(http, "GET", images, params=data, binary=True)
        require(png.startswith(b"\x89PNG"), "Workbook crop download failed")
        capture = {"file": ("capture.png", png, "image/png")}
        api(http, "POST", images, data=data, files=capture)
        api(http, "POST", images, 409, data=data, files=capture)
        refreshed = api(http, "GET", review_path)["items"]
        new = next(r for r in refreshed if r["id"] == row["id"])
        require(new["manual_images"] and new["image_version"] != row["image_version"],
                "Manual workbook proposal was not saved")
        next(r for r in approval["items"] if r["id"] == row["id"])["image_version"] = new["image_version"]
    approved = api(http, "POST", review_path + "approve/", json=approval)
    require(approved["status"] == "ready" and api(http, "GET", review_path)["status"] == "ready",
            "Approved review did not persist")
    questions = list(ExamQuestion.objects.filter(sheet__exam=exam).values_list("pk", "number"))
    answers = AnswerKey.objects.get(exam=exam).answers
    require(len(questions) == count and answers == {str(pk): expected_answer(n) for pk, n in questions},
            "Approved canonical answers differ")
    if attach_answers:
        saved = api(http, "GET", images)["items"]
        row = next(r for r in saved if r["number"] == 2)
        data = {"kind": "explanation", "id": row["id"], "image_version": row["image_version"]}
        api(http, "POST", images, data=data, files=capture)
        latest = api(http, "GET", images)["items"]
        versions = {r["id"]: r["image_version"] for r in latest}
        require([r["number"] for r in saved if r["image_version"] != versions[r["id"]]] == [2],
                "One workbook edit affected other questions")
        data["image_version"] = versions[row["id"]]
        require(api(http, "GET", images, params=data, binary=True) == png,
                "Replaced explanation changed after reload")
    keys = api(http, "GET", "exams/answer-keys/", params={"exam": exam.pk})
    require([row["answers"] for row in keys["results"]] == [answers], "Staff answer key readback differs")
    return uploaded["job_id"], review_ms


def verify_exam_indexes(seal, jobs, exam, homework_exam, *, index_stats=None):
    """Confirm the approved sheets were indexed and separate queue time from execution."""
    from apps.domains.ai.models import AIResultModel
    from apps.domains.matchup.models import MatchupProblem

    exams = (exam, homework_exam)
    indexes = []
    for exam in exams:
        require(exam.tenant_id == seal.target_tenant_id, "Wrong index tenant")
        scoped = AIJobModel.objects.filter(
            tenant_id=str(exam.tenant_id), created_at__gte=seal.created_at,
            job_type="matchup_index_exam", source_domain="matchup_index", source_id=str(exam.pk),
        )
        indexes.append(poll(scoped.get, lambda job: job.status == "DONE" and job.completed_at,
                            lambda job: job.status in ("FAILED", "CANCELLED"), "Exam index", 120))
    require_acks(seal, [*jobs, *indexes])
    timings = {}
    for exam, index in zip(exams, indexes, strict=True):
        expected = [(n, n, key) for n, key in ExamQuestion.objects.filter(
            sheet__exam=exam,
        ).order_by("number").values_list("number", "image_key")]
        result = AIResultModel.objects.get(job=index).payload
        generated = [(q["number"], q["source_question_number"], q["image_key"]) for q in result["problems"]]
        rows = list(MatchupProblem.objects.filter(
            tenant_id=exam.tenant_id, document=None, source_type="exam", source_exam_id=exam.pk,
        ).order_by("number").values_list("number", "source_question_number", "image_key", "text"))
        texts = [q["text"] for q in result["problems"]]
        require(expected and all(key for _, _, key in expected)
                and result["downloaded_images"] == result["indexed"] == len(expected)
                and expected == generated == [row[:3] for row in rows]
                and texts == [row[3] for row in rows], "Missing or reordered approved exam index")
        if index_stats is not None:
            require(index.started_at, "Missing exam index start")
            index_stats["homework" if exam.pk == homework_exam.pk else "exam"] = {
                "worker_ms": round((index.completed_at - index.started_at).total_seconds() * 1000),
                "indexed": len(rows), "nonempty_texts": sum(bool(text.strip()) for text in texts),
                **{key: result[key] for key in ("read_ocr_ms", "embedding_ms") if key in result},
            }
    for job in jobs:
        if job.job_type != "question_segmentation" or not job.started_at:
            continue
        wait = max(0, (job.started_at - job.created_at).total_seconds())
        overlap = sum(max(0, (min(index.completed_at, job.started_at)
                              - max(index.started_at, job.created_at)).total_seconds())
                      for index in indexes if index.started_at)
        timings[job.job_id] = {"before_worker": round(wait * 1000), "index_overlap": round(min(wait, overlap) * 1000)}
    return timings


def verify_reanalysis(http, exam, seal):
    """Run the operator's existing-source path against only this disposable approved fixture."""
    from apps.domains.exams.management.commands.review_exam_source import review_source

    target = dict(tenant_id=exam.tenant_id, exam_id=exam.pk)
    ids = ExamQuestion.objects.filter(sheet__exam=exam).order_by("number")
    before = list(ids.values_list("pk", "number", "score", "question_kind"))
    answers = AnswerKey.objects.get(exam=exam).answers
    plan = review_source(**target)
    job_id = review_source(**target, stage=plan["version"])["job"]
    require(review_source(**target, stage=plan["version"])["job"] == job_id, "Rerun was duplicated")
    jobs = AIJobModel.objects.filter(tenant_id=str(exam.tenant_id), job_id=job_id,
                                     source_domain="exam_source_review", source_id=str(exam.pk))
    job = poll(jobs.get, lambda row: row.status == "DONE" and row.completed_at is not None,
               lambda row: row.status == "FAILED", "Existing source review", 420)
    require_acks(seal, [job])
    require(not exam.question_proposals.exists(), "Staging touched the exam")
    report = review_source(**target, inspect_job=job_id)
    require(report["questions"] == report["explanations"] == 5 and not report["full_page_explanations"],
            "Unexpected rerun image counts")
    retry = dict(**target, stage=plan["version"], retry_job=job_id)
    next_id = review_source(**retry)["job"]
    require(job_id != next_id and review_source(**retry)["job"] == next_id, "Duplicate retry")
    latest = AIJobModel.objects.filter(tenant_id=str(exam.tenant_id), job_id=next_id,
                                       source_domain="exam_source_review", source_id=str(exam.pk))
    retried = poll(latest.get, lambda row: row.status == "DONE" and row.completed_at is not None,
                   lambda row: row.status == "FAILED", "Retry source review", 420)
    require_acks(seal, [retried])
    require(review_source(**retry)["job"] == next_id and not exam.question_proposals.exists(),
            "Completed retry changed the exam or launched extra work")
    job_id = next_id
    review_source(**target, publish=job_id, expected_questions=5, expected_explanations=5)
    review_path = f"exams/{exam.pk}/segmentation-review/"
    review = api(http, "GET", review_path)
    exam.refresh_from_db()
    require(exam.segmentation_status == "ready" and review["status"] == "review_required"
            and review["existing_question_numbers"] == [1, 2, 3, 4, 5]
            and all(r["explanation_page_index"] == 1 for r in review["items"]),
            "Reanalysis blocked an approved sheet or lost its teacher page")
    proposed = list(exam.question_proposals.order_by("number").values_list(
        "number", "problem_image_key", "explanation_image_key",
    ))
    body = {"items": [{k: r[k] for k in ("id", "number", "included", "image_version")}
                      for r in review["items"]]}
    api(http, "POST", review_path + "approve/", 400, json=body)
    api(http, "POST", review_path + "approve/", json={**body, "review_existing_images": True})
    require(proposed == list(ids.values_list("number", "image_key", "explanation__image_key"))
            and before == list(ids.values_list("pk", "number", "score", "question_kind"))
            and answers == AnswerKey.objects.get(exam=exam).answers
            and api(http, "GET", review_path)["status"] == "ready"
            and not exam.question_proposals.exists(), "Image-only review changed grading data")
    return job_id


def synthetic_hwpx_paper():
    """Each pair has a short then a long first line. A response sheet and key follow."""
    source = io.BytesIO()
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("mimetype", "application/hwp+zip")
        entries = "".join(
            f'<p><run><ctrl><endNote number="{n}"><subList><p><run><t>{solution}</t></run></p>'
            f'</subList></endNote></ctrl><t>{prompt}</t></run></p>'
            '<p><run><t>① One ② Two ③ Three ④ Four ⑤ Five</t></run></p>'
            for n, prompt, solution in (
                (1, "제목을 고르시오.", "Solution one."),
                (2, "글의 중심 생각을 가장 잘 나타내는 제목을 고르시오.", "The second passage describes two different seasons."),
            )
        )
        sheet = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 300, 420), 0)
        sheet.clear_with(128)
        archive.writestr("BinData/sheet.png", sheet.tobytes("png"))
        archive.writestr("Contents/section0.xml",
                         '<sec><pagePr width="500" height="700"/>' + entries
                         + '<p pageBreak="1"><run><pic><sz width="500" height="700"/>'
                         '<pos vertRelTo="PAPER" horzRelTo="PAPER" treatAsChar="0"/>'
                         '<img binaryItemIDRef="sheet"/></pic></run></p>'
                         '<p pageBreak="1"><run><t>DAY 1 | 정답과 해설 | 2문항</t></run></p>'
                         '<p><run><t>Answer key</t></run></p></sec>')
    return source.getvalue()


def _hwpx_body_lines(tile):
    """Measure ink widths below the number banner of this fixed synthetic paper."""
    image = fitz.Pixmap(fitz.csGRAY, fitz.Pixmap(tile))
    require(image.width == 1600 and image.n == 1, "Unexpected HWPX image format")
    pixels = image.samples
    lines = []
    previous = -100
    # The renderer reserves the top 136 px for the question/solution number.
    for y in range(136, image.height):
        offset = y * image.stride
        row = pixels[offset:offset + image.width]
        if min(row) >= 180:
            continue
        if y - previous > 12:
            lines.append(0)
        right = next(x for x in range(image.width - 1, -1, -1) if row[x] < 180)
        lines[-1] = max(lines[-1], right - 72)
        previous = y
    return image.height, lines


def verify_hwpx_tiles(kind, tiles):
    (height, first), (last_height, last) = map(_hwpx_body_lines, tiles)
    expected_lines = 2 if kind == "problem" else 1
    require(height == last_height and len(first) == len(last) == expected_lines and 100 < first[0] < last[0] - 200,
            "HWPX prompt or solution is missing, duplicated, out of order or includes the response sheet")
    if kind == "problem":
        require(first[1] == last[1] and first[1] > 550, "HWPX choices differ or are clipped")


def verify_hwpx_paper(http, tenant, seal):
    require_learning_scenario(tenant, seal)
    exam = Exam.objects.create(tenant=tenant, title="합성 한글 시험", exam_type="regular",
                               grading_mode="choice", choice_question_count=2, max_score=100)
    files = {"file": ("synthetic.hwpx", synthetic_hwpx_paper(), "application/vnd.hancom.hwpx")}
    upload = api(http, "POST", "exams/pdf-extract/", 202, data={"exam_id": exam.pk}, files=files)
    path = f"exams/{exam.pk}/segmentation-review/"
    review = poll(lambda: api(http, "GET", path), lambda r: r["status"] == "review_required",
                  lambda r: r["status"] in {"failed", "conversion_required"}, "HWPX source review", 420)
    job = AIJobModel.objects.get(tenant_id=str(tenant.pk), job_id=upload["job_id"], status="DONE",
                                 job_type="question_segmentation", source_domain="exams", source_id=str(exam.pk))
    require_acks(seal, [job])
    require([row["number"] for row in review["items"]] == [1, 2], "HWPX review lost a prompt")
    for kind in ("problem", "explanation"):
        tiles = []
        for row in review["items"]:
            params = {"id": row["id"], "kind": kind, "image_version": row["image_version"]}
            tiles.append(api(http, "GET", f"exams/{exam.pk}/question-images/", params=params, binary=True))
        verify_hwpx_tiles(kind, tiles)
    return job.job_id


def verify_numbered_paper(http, tenant, seal):
    """Keep the numbered-paper worker receipt separate from both student print fixtures."""
    require_learning_scenario(tenant, seal)
    exam = Exam.objects.create(tenant=tenant, title="합성 번호형 시험", exam_type="regular",
                               grading_mode="choice", choice_question_count=5, max_score=100)
    job_id, combined_ms = segment_and_approve(http, exam, 5, numbered_paper=True)
    jobs = AIJobModel.objects.filter(tenant_id=str(tenant.pk), job_id=job_id, job_type="question_segmentation",
                                     source_domain="exams", source_id=str(exam.pk))
    job = poll(jobs.get, lambda row: row.status == "DONE" and row.completed_at is not None,
               lambda row: row.status == "FAILED", "Numbered paper terminal receipt", 45)
    require_acks(seal, [job])
    rows = ExamQuestion.objects.filter(sheet__exam=exam).values_list("number", "region_meta")
    shared = {n: meta["shared_passage_v1"] for n, meta in rows if meta.get("shared_passage_v1")}
    require(set(shared) == {1, 2, 3} and len({s["group"] for s in shared.values()}) == 1
            and all(s["number"] == n and s["height"] > 0 for n, s in shared.items()),
            "Numbered paper lost its shared passage or included an unrelated question")
    require(all(meta.get("source_render_mode") == "source_region_preserved"
                and meta.get("source_attachment_image_key") for _, meta in rows),
            "Numbered paper lost its teacher crops or originals")
    path = f"exams/{exam.pk}/question-images/"
    crops = set()
    for row in api(http, "GET", path)["items"]:
        params = {"kind": "explanation", "id": row["id"], "image_version": row["image_version"]}
        png = api(http, "GET", path, params=params, binary=True)
        image = fitz.Pixmap(png)
        require(100 < image.width < 800 and 100 < image.height < 250,
                "Numbered explanation is clipped or includes another solution")
        if not crops:
            original = api(http, "GET", path, params={**params, "source": "attachment"}, binary=True)
            page = fitz.Pixmap(original)
            require(page.width > 1200 and page.height > 1800, "Numbered source page unavailable")
        crops.add(png)
    require(len(crops) == 5, "Numbered explanation crops are missing or duplicated")
    separate = Exam.objects.create(tenant=tenant, title="합성 별첨 해설", exam_type="regular",
                                   grading_mode="choice", choice_question_count=5, max_score=100)
    separate_id, separate_ms = segment_and_approve(http, separate, 5, numbered_paper=True, separate_teacher=True)
    separate_job = AIJobModel.objects.get(tenant_id=str(tenant.pk), job_id=separate_id,
                                          job_type="question_segmentation", source_domain="exams",
                                          source_id=str(separate.pk))
    require(separate_job.status == "DONE" and separate_job.completed_at is not None,
            "Teacher PDF job did not complete")
    require_acks(seal, [separate_job])
    return {"acknowledged_job": job_id, "explanation_crops": len(crops),
            "acknowledged_teacher_key_job": separate_id,
            "upload_to_review_ms": {"combined": combined_ms, "separate": separate_ms},
            "acknowledged_source_review": verify_reanalysis(http, exam, seal)}


def verify_mixed_review(http, source_exam):
    """Exercise the review API using only this disposable tenant's own synthetic crops."""
    source = list(ExamQuestion.objects.filter(sheet__exam=source_exam).order_by("number")[:2])
    require(len(source) == 2, "Expected two synthetic questions")
    exam = Exam.objects.create(
        tenant=source_exam.tenant, title="합성 혼합형 검수", exam_type="regular",
        grading_mode="mixed", choice_question_count=2, max_score=100,
        segmentation_status="review_required",
    )
    for n, question in enumerate(source, start=1):
        exam.question_proposals.create(
            number=n, position=n, detected_number=n, problem_image_key=question.image_key,
            problem_crop_ratio=1, region_meta={"answer_source_requested": True},
        )
    root = f"exams/{exam.pk}/segmentation-review/"
    review = api(http, "GET", root)
    require(review["grading_mode"] == "mixed" and review["choice_question_count"] == 2,
            "Mixed review lost its grading settings")
    items = [{"id": row["id"], "number": 3 - row["number"], "answer": "4" if row["number"] == 2 else "",
              "problem_crop_ratio": 1} for row in review["items"]]
    payload = {"items": items, "reviewed_grading_mode": "mixed", "reviewed_choice_count": 2}
    api(http, "POST", root + "approve/", 400, json=payload)
    api(http, "POST", root + "approve/", 400, json={**payload, "mixed_choice_count": 1, "reviewed_choice_count": 3})
    require(api(http, "GET", root)["status"] == "review_required" and exam.question_proposals.count() == 2,
            "A rejected mixed approval consumed the review")
    api(http, "POST", root + "approve/", json={**payload, "mixed_choice_count": 1})
    exam.refresh_from_db()
    saved = list(ExamQuestion.objects.filter(sheet__exam=exam).order_by("number"))
    require(api(http, "GET", root)["status"] == "ready" and exam.choice_question_count == exam.sheet.choice_count == 1
            and [(q.number, q.question_kind, q.image_key) for q in saved] == [
                (1, "choice", source[1].image_key), (2, "essay", source[0].image_key)]
            and AnswerKey.objects.get(exam=exam).answers == {str(saved[0].pk): "4"},
            "Mixed grading labels, image order or answer key changed after reload")


def verify_roster_and_homework(http, tenant, lesson, enrollment):
    homework = Homework.objects.create(tenant=tenant, session=lesson, title="합성 배정")
    path = "lectures/attendance/"
    payload = {"session": lesson.pk, "students": [enrollment.student_id, enrollment.student_id]}
    api(http, "POST", path + "bulk_create/", 400, json={**payload, "session": lesson.pk + 0.5})
    created = api(http, "POST", path + "bulk_create/", 201, json=payload)
    require(len(created) == 2 and created[0]["id"] == created[1]["id"] and created[0]["status"] == "UNSET",
            "Repeated student did not yield one attendance row")
    marked = api(http, "POST", path + "bulk_set_present/", json={"session": lesson.pk})
    restored = api(http, "POST", path + "bulk_undo_present/", json={"undo_token": marked["undo_token"]})
    require(marked["updated"] == restored["restored"] == 1, "Unexpected attendance undo")
    detail = path + f"{created[0]['id']}/"
    require(api(http, "GET", detail)["status"] == "UNSET", "Original attendance not restored")

    repeated = api(http, "POST", path + "bulk_set_present/", json={"session": lesson.pk})
    require(repeated["updated"] == 1 and repeated["undo_token"], "Second attendance update missing")
    api(http, "POST", path + "bulk_undo_present/", 409, json={"undo_token": marked["undo_token"]})
    require(api(http, "GET", detail)["status"] == "PRESENT", "Old undo changed a newer batch")
    for status in ("LATE", "PRESENT"):
        saved = api(http, "PATCH", detail, json={"status": status})
        require(saved["status"] == status, "Manual attendance not saved")
    api(http, "POST", path + "bulk_undo_present/", 409, json={"undo_token": repeated["undo_token"]})
    require(api(http, "GET", detail)["status"] == "PRESENT", "Stale undo changed manual attendance")
    api(http, "PATCH", detail, json={"status": "UNSET"})
    require(api(http, "GET", detail)["status"] == "UNSET", "Fixture attendance not reset")

    work = f"results/admin/sessions/{lesson.pk}/work-roster/"
    scope = {"work_unset": 1, "work_session": lesson.pk, "work_enrollment": enrollment.pk}
    roster = api(http, "GET", work)
    require(roster["session_id"] == lesson.pk and roster["lecture_id"] == lesson.lecture_id
            and roster["schedule_id"] is None and not roster["grading"]
            and [(row["enrollment_id"], row["attendance_id"]) for row in roster["unset"]]
            == [(enrollment.pk, created[0]["id"])], "Lesson work does not match the pending mark")
    api(http, "PATCH", detail, params=scope, json={"status": "PRESENT"})
    require(api(http, "GET", work)["unset"] == [], "Saved mark remained in pending work")
    api(http, "PATCH", detail, 409, params=scope, json={"status": "LATE"})
    require(api(http, "GET", detail)["status"] == "PRESENT", "Stale work overwrote a saved attendance mark")
    api(http, "PATCH", detail, json={"status": "UNSET"})
    require(api(http, "GET", work) == roster, "Ordinary correction did not restore the same work row")

    assignments = f"homework/assignments/?homework_id={homework.pk}"
    original = homework.assignments.get(enrollment=enrollment)
    for step, ids in enumerate(([enrollment.pk], [], [enrollment.pk])):
        api(http, "PUT", assignments, json={"enrollment_ids": ids})
        rows = api(http, "GET", assignments)["items"]
        require([r["enrollment_id"] for r in rows if r["is_selected"]] == ids, "Homework roster differs")
        if not ids:
            require(not homework.assignments.exists(), "Homework removal not persisted")
        elif step == 0:
            require(homework.assignments.get().pk == original.pk, "Unchanged homework assignment replaced")


def verify_attempt_sitting(http, exam, enrollment, result):
    """Confirm a single synthetic sitting without changing the representative grade."""
    lesson = exam.sessions.get()
    params = {"exam_id": exam.pk, "enrollment_id": enrollment.pk}

    def sitting():
        history = api(http, "GET", "results/admin/attempt-history/", params=params)
        rows = [row for row in history["attempts"] if row["attempt_id"] == result.attempt_id]
        require(len(rows) == 1, "Missing or duplicated representative attempt")
        return rows[0]["sitting"]

    grade = Result.objects.values().get(pk=result.pk)
    attempt = result.attempt
    original = (attempt.meta, attempt.is_representative, attempt.updated_at)
    initial = sitting()
    require(initial["kind"] == "unconfirmed" and not initial["sessions"]
            and [s["id"] for s in initial["choices"]] == [lesson.pk], "Unexpected initial sitting")
    path = f"results/admin/exams/{exam.pk}/enrollments/{enrollment.pk}/attempts/{attempt.pk}/sitting/"
    payload = {"session_ids": [lesson.pk], "revision": initial["revision"], "confirmed": True}
    saved = api(http, "POST", path, json=payload)
    require(saved["attempt_id"] == attempt.pk and saved["sitting"]["kind"] == "single"
            and saved["sitting"]["sessions"] == initial["choices"], "Wrong sitting confirmed")
    require(api(http, "POST", path, json=payload) == saved and sitting() == saved["sitting"],
            "Sitting retry or readback differed")
    # A historical clinic retake can outlive its link. Keep this fixture out of later reports.
    retake = ExamAttempt.objects.create(
        exam=exam, enrollment=enrollment, attempt_index=attempt.attempt_index + 1,
        is_retake=True, is_representative=False, status="done",
        meta={"source": "clinic_remediation", "total_score": 45, "max_score": 100},
    )
    try:
        rows = api(http, "GET", "results/admin/attempt-history/", params=params)["attempts"]
        by_id = {row["attempt_id"]: row for row in rows}
        require(by_id[attempt.pk]["source"] == "grade" and by_id[attempt.pk]["sitting"] == saved["sitting"]
                and by_id[retake.pk]["source"] == "clinic" and by_id[retake.pk]["score"] == 45
                and by_id[retake.pk]["sitting"]["kind"] == "unconfirmed",
                "Detached clinic retake changed the source, score or sitting")
    finally:
        retake.delete()
    attempt.refresh_from_db()
    require(Result.objects.values().get(pk=result.pk) == grade
            and (attempt.meta, attempt.is_representative, attempt.updated_at) == original,
            "Sitting confirmation changed the grade or representative attempt")


def verify_offline_answers(http, exam, enrollment, *, on_first_save=None):
    path = f"results/admin/exams/{exam.pk}/enrollments/{enrollment.pk}/manual-answers/"
    questions = list(ExamQuestion.objects.filter(sheet__exam=exam).order_by("number"))
    answers = {str(q.pk): expected_answer(q.number) for q in questions}
    version = None
    for first_answer in ("2", "1"):
        answers[str(questions[0].pk)] = first_answer
        payload = {"answers": answers, "expected_version": version, "note": "합성 답안 정정 확인"}
        preview = api(http, "POST", path, json=payload)
        saved = api(http, "POST", path, json={**payload, "preview_token": preview["preview_token"], "apply": True})
        require(saved["applied"] and saved["total_score"] == preview["total_score"], "Offline grade differs")
        version = saved["expected_version"]
        if first_answer == "2" and on_first_save:
            # The initial submission has a genuine wrong answer, unlike the corrected submission.
            on_first_save()
    summary = api(http, "POST", f"exams/{exam.pk}/recalculate/", json={})
    require(summary["manual_graded"] == 1 and not summary["failed"], "Offline regrade failed")
    require(api(http, "GET", path)["answers"] == answers, "Regrade changed student answers")
    result = Result.objects.get(target_type="exam", target_id=exam.pk, enrollment=enrollment)
    require(result.attempt.meta["initial_snapshot"]["total_score"] == exam.max_score,
            "Corrected first grade not retained")
    publication = f"results/admin/exams/{exam.pk}/choice-analysis/?lecture_id={enrollment.lecture_id}"
    state = api(http, "GET", publication)
    require(not state["published"] and state["items"][0]["respondents"] == 1,
            "Unexpected first-sitting choice counts or publication")
    enabled = api(http, "PUT", publication, json={
        "published": True, "grade_boundaries": [], "expected_version": state["version"],
    })
    require(api(http, "GET", publication)["published"], "Choice publication did not persist")
    withdrawn = api(http, "PUT", publication, json={"published": False, "expected_version": enabled["version"]})
    require(not withdrawn["published"] and withdrawn["items"] == state["items"],
            "Choice withdrawal changed the distribution")
    require(Result.objects.get(pk=result.pk).updated_at == result.updated_at, "Publication modified a grade")
    verify_attempt_sitting(http, exam, enrollment, result)


def verify_manual_grades(http, tenant, enrollment, lesson):
    from apps.domains.progress.models import SessionProgress

    exam = Exam.objects.create(tenant=tenant, title="합성 직접 채점", exam_type="regular", grading_mode="written",
                               manual_grading_method="score", choice_question_count=0, max_score=100, pass_score=50)
    exam.sessions.add(lesson)
    draft = api(http, "GET", f"results/admin/exams/{exam.pk}/enrollments/{enrollment.pk}/manual-answers/")
    require(not draft["answers"] and not ExamEnrollment.objects.filter(exam=exam).exists(),
            "Draft read changed the unassigned exam roster")
    ExamEnrollment.objects.create(exam=exam, enrollment=enrollment)
    sheet = Sheet.objects.create(exam=exam, total_questions=2, essay_count=2)
    first, second = [ExamQuestion.objects.create(sheet=sheet, number=n, score=50, question_kind="essay")
                     for n in (1, 2)]
    listed = api(http, "GET", "exams/", params={"session_id": lesson.pk})["results"]
    matches = [item for item in listed if item["id"] == exam.pk]
    require(len(matches) == 1 and matches[0]["session_ids"] == [lesson.pk]
            and matches[0]["structure_owner_id"] == exam.pk, "Teacher session exam readback differs")
    path = f"results/admin/exams/{exam.pk}/manual-grading/"
    row = {"enrollment_id": enrollment.pk, "expected_version": None,
           "cells": {str(first.pk): {"score": 50}, str(second.pk): {"score": 40}}}
    preview = api(http, "POST", path, json={"rows": [row]})
    require(preview["ok"] and not preview["applied"] and preview["rows"][0]["total_score"] == 90
            and not Result.objects.filter(target_type="exam", target_id=exam.pk).exists(),
            "Grade preview differs or wrote a result")
    peer = Enrollment.objects.filter(tenant=tenant, lecture=lesson.lecture).exclude(pk=enrollment.pk).get()
    ExamEnrollment.objects.create(exam=exam, enrollment=peer)
    payload = {"rows": [row], "apply": True}
    api(http, "POST", path, 400, json={**payload, "rows": [{**row, "enrollment_id": enrollment.pk + 0.5}]})
    require(not Result.objects.filter(target_type="exam", target_id=exam.pk).exists(),
            "Malformed enrollment was graded")
    batch = {**payload, "rows": [row, {**row, "enrollment_id": peer.pk}]}
    require(api(http, "POST", path, json=batch)["applied"], "Initial grades not applied")
    other_progress = SessionProgress.objects.get(session=lesson, enrollment=peer)
    unchanged = other_progress.updated_at

    def read_student_row():
        return next(r for r in api(http, "GET", path)["rows"] if r["enrollment_id"] == enrollment.pk)

    saved = read_student_row()
    require(saved["enrollment_id"] == enrollment.pk and saved["cells"][str(second.pk)]["score"] == 40,
            "Initial grade reload differs")
    row["cells"][str(second.pk)]["score"] = 45
    api(http, "POST", path, 400, json=payload)
    row["expected_version"] = saved["expected_version"]
    require(api(http, "POST", path, json=payload)["applied"], "Grade correction not applied")
    corrected = read_student_row()
    require(corrected["cells"][str(second.pk)]["score"] == 45, "Corrected grade reload differs")
    other_progress.refresh_from_db()
    require(other_progress.updated_at == unchanged, "Single-row correction rewrote another student's progress")
    verify_grade_detail(http, lesson, enrollment, exam, 95)
    return exam.pk


def verify_grade_detail(http, lesson, enrollment, exam, expected_score):
    path = "results/admin/student-grades/"

    def read_row(**params):
        detail = api(http, "GET", path, params={"student_id": enrollment.student_id, **params})
        row, = [item for item in detail["exams"] if item["exam_id"] == exam.pk]
        require((row["enrollment_id"], row["session_id"], row["total_score"]) == (enrollment.pk, lesson.pk, expected_score),
                "Student grade identity or initial score differs")
        return row

    require("correction" not in read_row(), "Default grade report unexpectedly includes staff notes")
    require(read_row(include_exam_corrections=1)["correction"]["correction_status"] == "PENDING",
            "Student detail missing pending correction")
    edit = f"results/admin/sessions/{lesson.pk}/score-correction/"
    payload = {"enrollment_id": enrollment.pk, "source_type": "exam", "source_id": exam.pk,
               "completed": True, "note": "합성 재풀이 확인", "expected_updated_at": None}
    api(http, "PATCH", edit, json=payload)
    api(http, "PATCH", edit, 409, json={**payload, "completed": False})
    saved = read_row(include_exam_corrections=1)["correction"]
    require(saved["correction_status"] == "COMPLETED" and saved["correction_note"] == payload["note"]
            and saved["correction_updated_at"], "Student detail correction readback differs")
    api(http, "PATCH", edit, json={**payload, "completed": False, "expected_updated_at": saved["correction_updated_at"]})
    require(read_row(include_exam_corrections=1)["correction"]["correction_status"] == "PENDING",
            "Reopened correction differs")


def verify_session_copy(http, tenant, enrollment):
    from datetime import date
    from apps.domains.attendance.models import Attendance
    from apps.domains.enrollment.models import SessionEnrollment
    from apps.domains.fees.models import FeeTemplate, StudentFee

    lecture = enrollment.lecture
    peer = Enrollment.objects.filter(tenant=tenant, lecture=lecture).exclude(pk=enrollment.pk).get()
    source = Session.objects.create(lecture=lecture, order=3, title="QA source", date=date(2030, 8, 7))
    target = Session.objects.create(lecture=lecture, order=4, title="QA target", date=date(2030, 8, 14))
    homework = Homework.objects.create(tenant=tenant, session=target, title="QA copied roster")
    template = FeeTemplate.objects.create(
        tenant=tenant, lecture=lecture, name="QA tuition", fee_type=FeeTemplate.FeeType.TUITION, amount=5000,
    )
    fee = StudentFee.objects.create(
        tenant=tenant, enrollment=enrollment, student=enrollment.student, fee_template=template,
    )
    fee_path = f"fees/student-fees/{fee.pk}/"
    api(http, "PATCH", fee_path, json={"billing_start_month": "2030-12", "billing_end_month": "2030-12"})
    for member in (enrollment, peer):
        SessionEnrollment.objects.create(tenant=tenant, session=source, enrollment=member)
        Attendance.objects.create(tenant=tenant, session=source, enrollment=member, status="UNSET")
    source_path = f"lectures/sessions/{source.pk}/schedules/"
    target_path = f"lectures/sessions/{target.pk}/schedules/"
    row = {"label": "QA", "date": source.date.isoformat(), "enrollment_ids": [enrollment.pk, peer.pk]}
    api(http, "PUT", source_path, json={"version": api(http, "GET", source_path)["version"], "schedules": [row]})
    # A different session was restored. Preserve the original withdrawal on this active enrollment.
    Attendance.objects.filter(tenant=tenant, session=source, enrollment=peer).update(status="SECESSION")
    version = api(http, "GET", target_path)["version"]
    api(http, "POST", target_path, json={"version": version, "source_session": source.pk})
    copied = api(http, "GET", target_path)
    require([r["enrollment_id"] for r in copied["roster"]] == [enrollment.pk]
            and copied["schedules"][0]["enrollment_ids"] == [enrollment.pk]
            and copied["schedules"][0]["date"] == target.date.isoformat()
            and not Attendance.objects.filter(session=target, enrollment=peer).exists(),
            "Schedule copy restored a withdrawn student or lost an active one")
    require(homework.assignments.get().enrollment_id == enrollment.pk, "Copied roster missing homework")
    payload = {"session": target.pk, "enrollments": [enrollment.pk, enrollment.pk]}
    repeated = api(http, "POST", "enrollments/session-enrollments/bulk_create/", 201, json=payload)
    require(len(repeated) == 2 and repeated[0]["id"] == repeated[1]["id"], "Roster retry mismatch")
    require(api(http, "GET", fee_path)["billing_end_month"] == "2030-12", "Fee end month reopened")
    for year, month, count in ((2030, 12, 1), (2031, 1, 0)):
        result = api(http, "POST", "fees/invoices/generate/", json={
            "billing_year": year, "billing_month": month, "due_date": f"{year}-{month:02d}-20",
        })
        require(result["created"] == count and not result["errors"], "Unexpected post-roster invoice")
    from apps.domains.progress.models import SessionProgress
    batch_session = Session.objects.create(lecture=lecture, order=5, title="QA attendance batch")
    progress = SessionProgress.objects.create(
        enrollment=peer, session=batch_session, video_progress_rate=97, homework_submitted=True,
    )
    students = [peer.student_id, enrollment.student_id, peer.student_id]
    batch = {"session": batch_session.pk, "students": students}
    for _ in range(2):
        rows = api(http, "POST", "lectures/attendance/bulk_create/", 201, json=batch)
        require([row["student_id"] for row in rows] == students and rows[0]["id"] == rows[2]["id"],
                "Attendance batch order or retry differs")
    progress.refresh_from_db()
    require((progress.video_progress_rate, progress.homework_submitted, progress.attendance_type) ==
            (97, True, "offline"), "Attendance batch overwrote learning progress")
    require(StudentFee.objects.filter(tenant=tenant, fee_template=template, is_active=True).count() == 2
            and api(http, "GET", fee_path)["billing_end_month"] == "2030-12", "Batch fees differ")
    return verify_homework_correction(http, target, homework, enrollment)


def verify_homework_correction(http, lesson, homework, enrollment):
    root = f"results/admin/sessions/{lesson.pk}/"
    headers = {"X-Score-Editor-Client": "qa-copied-roster", "X-Score-Session-Id": str(lesson.pk)}
    api(http, "PUT", root + "score-draft/", headers=headers, json={"changes": []})
    missing = api(http, "PATCH", "homework/scores/quick/", headers=headers, json={
        "session_id": lesson.pk, "homework_id": homework.pk, "enrollment_id": enrollment.pk,
        "score": None, "meta_status": "NOT_SUBMITTED", "expected_updated_at": None,
    })
    require(missing["meta"]["status"] == "NOT_SUBMITTED", "Missing mark was not persisted")
    detail = f"homework/scores/{missing['id']}/"
    api(http, "PATCH", detail, 400, headers=headers, json={"score": -1})
    api(http, "PATCH", detail, headers=headers, json={"score": 85})
    api(http, "POST", root + "score-draft/commit/", 204, binary=True, headers=headers, json={})
    rows = api(http, "GET", root + "scores/")["rows"]
    total = next(row["homework_total"] for row in rows if row["enrollment_id"] == enrollment.pk)
    require(total["score"] == 85 and total["scored_count"] == 1, "Homework correction absent from total")
    return lesson.pk, total


def verify_inventory_recovery(http):
    root = "storage/inventory/"
    upload = {"file": ("session.txt", b"synthetic inventory", "text/plain")}
    invalid = api(http, "POST", root + "upload/", 400, files=upload, data={"display_name": "x" * 256})
    require(invalid.get("code") == "inventory_metadata_too_long", "Long file label not rejected")

    def new_folder(name, parent=None):
        return api(http, "POST", root + "folders/", json={"parent_id": parent, "name": name})["id"]

    source = new_folder("자료")
    child = new_folder("하위", source)
    target = new_folder("목적지")
    new_folder("자료", target)
    saved = api(http, "POST", root + "upload/", files=upload,
                data={"display_name": "session.txt", "folder_id": child})
    parent = None
    for _ in range(4):
        parent = new_folder("가" * 100, parent)
    rejected = api(http, "POST", root + "move/", 400,
                   json={"type": "file", "source_id": saved["id"], "target_folder_id": parent})
    require(rejected.get("code") == "inventory_metadata_too_long", "Long file move not rejected")
    same = [row for row in api(http, "GET", root)["files"] if row["name"] == "session.txt"]
    require(len(same) == 1 and same[0]["id"] == saved["id"] and same[0]["folderId"] == child
            and same[0]["r2Key"] == saved["r2Key"], "Rejected move did not preserve the original file")
    api(http, "POST", root + "move/", json={"type": "folder", "source_id": source,
                                           "target_folder_id": target, "on_duplicate": "rename"})
    moved = [row for row in api(http, "GET", root)["files"] if row["id"] == saved["id"]]
    require(len(moved) == 1 and moved[0]["folderId"] == child and "/목적지/자료_복사본/하위/" in moved[0]["r2Key"],
            "Renamed folder lost a nested file or path")


def _student_deletion_fixtures(tenant, lesson, link, peer, exam):
    """Only local rows in the isolated tenant. Never publish push or playback work."""
    from datetime import timedelta

    from django.apps import apps
    from django.utils import timezone

    def create(model_label, **fields):
        return apps.get_model(model_label).objects.create(**fields)

    member = create("enrollment.SessionEnrollment", tenant=tenant, session=lesson, enrollment=link)
    slot = create("lectures.SessionSchedule", session=lesson, date=timezone.localdate(), label="QA")
    membership = create("lectures.SessionScheduleMembership", schedule=slot, session_enrollment=member)
    video = create("video.Video", tenant=tenant, session=lesson, order=1, title="QA", status="READY", duration=60)
    playback = create("video.VideoPlaybackSession", video=video, enrollment=link, session_id=str(uuid.uuid4()),
                      device_id="qa", event_protocol_version=2, expires_at=timezone.now() - timedelta(minutes=1))
    batch = create("video.VideoPlaybackEventBatch", playback_session=playback, batch_id=uuid.uuid4(),
                   payload_sha256="a" * 64, event_count=1, violated_count=0)
    participant = create("clinic.SessionParticipant", tenant=tenant, student=link.student, enrollment=link,
                         status="booked", source="student_request")
    referral = create("progress.ClinicLink", tenant=tenant, enrollment=link, session=lesson,
                      is_auto=True, reason="AUTO_FAILED")
    plan = create("clinic.SessionParticipantPlanItem", participant=participant, clinic_link=referral)
    owner = dict(tenant=tenant, user=link.student.user, endpoint=f"https://example.invalid/{uuid.uuid4()}")
    device = create("teacher_app.StudentPushDevice", **owner, student=link.student)
    chat = create("teacher_app.ChatPushDevice", **owner, learning_device=device)
    kept = create("submissions.Submission", tenant=tenant, enrollment=peer, user=peer.student.user,
                  target_type="exam", target_id=exam.pk, source="omr_manual", status="done")
    prior = create("submissions.OMRStudentMatch", tenant=tenant, submission=kept, enrollment=link, is_current=False)
    current = create("submissions.OMRStudentMatch", tenant=tenant, submission=kept, enrollment=peer, is_current=True)
    return (membership, batch, plan, chat), (exam, slot, video, kept), prior, current


def verify_student_registration(http, tenant, peer):
    from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

    from apps.domains.attendance.models import Attendance
    from apps.domains.progress.models import AssessmentCorrection
    from apps.domains.students.models import Student
    from apps.domains.students.services.account_notice import _decrypt

    # Register without enrollment first. No notice is dispatched.
    payload = {
        "name": "신규등록 검증", "phone": "01000009761", "parent_phone": "01000009762",
        "initial_password_mode": "random", "parent_initial_password_mode": "random",
        "school_type": "HIGH", "grade": 1,
    }
    created = api(http, "POST", "students/", 201, json=payload)
    student = Student.objects.select_related("user", "parent__user").get(tenant=tenant, pk=created["id"])
    require(api(http, "GET", f"students/{student.pk}/")["name"] == payload["name"]
            and not Enrollment.objects.filter(tenant=tenant, student=student).exists(),
            "New student registration did not persist independently of enrollment")
    for user, encrypted in (
        (student.user, student.pending_account_notice_student_password_ciphertext),
        (student.parent.user, student.pending_account_notice_parent_password_ciphertext),
    ):
        with requests.Session() as client:
            login(client, tenant, user_display_username(user), _decrypt(encrypted))
            require(api(client, "GET", "core/me/")["id"] == user.pk, "Initial login identity mismatch")

    # Only this freshly registered disposable student is archived and purged.
    tokens = list(OutstandingToken.objects.filter(user=student.user).values_list("pk", flat=True))
    require(bool(tokens), "New student login did not record a refresh token")
    link = Enrollment.objects.create(tenant=tenant, lecture=peer.lecture, student=student)
    lesson = Session.objects.create(lecture=peer.lecture, order=905, title="합성 오답 판정 정리")
    Attendance.objects.create(tenant=tenant, session=lesson, enrollment=link, status="PRESENT")
    exam = Exam.objects.create(tenant=tenant, title="합성 오답 확인", exam_type="regular", max_score=100)
    exam.sessions.add(lesson)
    ExamEnrollment.objects.create(exam=exam, enrollment=link)
    Result.objects.create(target_type="exam", target_id=exam.pk, enrollment=link, total_score=85, max_score=100)
    homework = Homework.objects.create(tenant=tenant, session=lesson, title="합성 과제 확인")
    HomeworkAssignment.objects.create(tenant=tenant, homework=homework, session=lesson, enrollment=link)
    HomeworkScore.objects.create(homework=homework, enrollment=link, session=lesson, score=90, max_score=100, passed=True)
    for kind, source, done in (("exam", exam, True), ("homework", homework, False)):
        api(http, "PATCH", f"results/admin/sessions/{lesson.pk}/score-correction/", json={
            "enrollment_id": link.pk, "source_type": kind, "source_id": source.pk, "completed": done,
            "note": "합성 풀이 확인", "expected_updated_at": None,
        })
    children, originals, prior, current = _student_deletion_fixtures(tenant, lesson, link, peer, exam)
    decisions = AssessmentCorrection.objects.filter(tenant=tenant, enrollment_id=link.pk)
    target = {"ids": [student.pk]}
    require(api(http, "POST", "students/bulk_delete/", json=target)["deleted"] == 1
            and set(decisions.values_list("source_type", "completed")) == {("exam", True), ("homework", False)},
            "Archival lost an assessment decision")
    require(api(http, "POST", "students/bulk_permanent_delete/", json=target)["deleted"] == 1
            and not decisions.exists() and not Enrollment.objects.filter(pk=link.pk).exists()
            and not OutstandingToken.objects.filter(pk__in=tokens).exists()
            and not any(type(row)._base_manager.filter(pk=row.pk).exists() for row in children),
            "Permanent deletion scope differs")
    for row in (*originals, homework, prior, current):
        row.refresh_from_db()
    require(prior.enrollment_id is None and not prior.is_current and current.is_current
            and current.enrollment_id == peer.pk, "Reassigned submission ownership changed")
    api(http, "GET", f"students/{student.pk}/", 404)


def verify_domain_lists(http, tenant, enrollment):
    from datetime import date, time as clock_time
    from django.utils import timezone
    from apps.domains.clinic.models import Session as ClinicSession, SessionParticipant
    from apps.domains.community.models import PostEntity
    from apps.domains.fees.models import FeePayment, StudentInvoice
    from apps.domains.staffs.models import ExpenseRecord, Staff

    post = PostEntity.objects.create(tenant=tenant, title="QA Board", content="synthetic", post_type="board",
                                     author_role="staff", status="published")
    api(http, "POST", f"community/posts/{post.pk}/like/", json={})
    posts = api(http, "GET", "community/admin/posts/", params={"q": post.title})["results"]
    require([(row["id"], row["is_liked"], row["like_count"]) for row in posts] == [(post.pk, True, 1)],
            "Admin post reaction missing")

    day = date(2030, 8, 1)
    session = ClinicSession.objects.create(tenant=tenant, date=day, start_time=clock_time(16),
                                           location="QA", max_participants=3)
    participant = SessionParticipant.objects.create(tenant=tenant, session=session, student=enrollment.student,
                                                    enrollment=enrollment, staff_memo="QA staff only")
    participants = f"clinic/participants/?session={session.pk}"
    rows = api(http, "GET", participants)["results"]
    require(len(rows) == 1 and rows[0]["id"] == participant.pk and rows[0]["staff_memo"] == "QA staff only",
            "Teacher clinic readback differs")

    summary_path = "teacher-app/notifications/summary/"
    baseline = api(http, "GET", summary_path)
    participant.status = "pending"
    participant.save(update_fields=["status"])
    PostEntity.objects.bulk_create([
        PostEntity(tenant=tenant, post_type=kind, title="QA pending", content="QA",
                   author_role="student", created_by=enrollment.student, status="published")
        for kind in ("qna", "counsel")
    ])
    summary = api(http, "GET", summary_path)
    require(all(summary[k] == baseline[k] + 1 for k in ("qna_pending", "counsel_pending", "clinic_pending")),
            "Teacher pending counts differ")
    correction = verify_session_copy(http, tenant, enrollment)
    verify_student_registration(http, tenant, enrollment)

    staff = Staff.objects.create(tenant=tenant, name="QA Staff", is_active=False)
    ExpenseRecord.objects.create(tenant=tenant, staff=staff, date=day, title="QA", amount=3000, status="PENDING")
    payroll = "staffs/payroll-overview/?year=2030&month="
    current = [r for r in api(http, "GET", payroll + "8")["rows"] if r["staff_id"] == staff.pk]
    require(len(current) == 1 and current[0]["pending_expense_amount"] == 3000
            and not any(r["staff_id"] == staff.pk for r in api(http, "GET", payroll + "9")["rows"]),
            "Departed staff appeared in the wrong monthly roster")

    invoice = StudentInvoice.objects.create(tenant=tenant, student=enrollment.student, invoice_number="QA-2030-08",
                                            billing_year=2030, billing_month=8, total_amount=5000,
                                            paid_amount=3000, status="PARTIAL", due_date=day)
    paid = timezone.now()
    payments = FeePayment.objects.bulk_create([
        FeePayment(tenant=tenant, invoice=invoice, student=enrollment.student, amount=amount,
                   payment_method="CASH", status=status, paid_at=paid)
        for amount, status in ((1000, "SUCCESS"), (2000, "SUCCESS"), (1000, "CANCELLED"))
    ])
    path = f"fees/invoices/{invoice.pk}/"
    expected = [payments[1].pk, payments[0].pk]
    require([p["id"] for p in api(http, "GET", path)["payments"]] == expected, "Fee installment order differs")
    verify_inventory_recovery(http)
    return participants, participant.pk, path, expected, correction


def verify_student_lists(http, checks):
    participants, participant_id, invoice_path, expected, (session_id, corrected) = checks
    board = api(http, "GET", "student/grades/")
    totals = board["session_totals"]
    require([t["homework_total"] for t in totals if t["session_id"] == session_id] == [corrected],
            "Student did not receive the corrected homework total")
    home = api(http, "GET", "student/grades/", params={"scope": "rows"})
    require(set(home) == {"exams", "homeworks"}, "Home projection includes board-only data")
    for key, fields in (
        ("exams", ("exam_id", "enrollment_id", "session_id", "total_score", "learning_todo_eligible")),
        ("homeworks", ("homework_id", "enrollment_id", "session_id", "score", "learning_todo_eligible",
                       "teacher_accepted", "submission_media_locked")),
    ):
        require([[row[field] for field in fields] for row in board[key]] ==
                [[row[field] for field in fields] for row in home[key]], "Home and full grade rows differ")
    require(any(row["session_id"] == session_id and row["score"] == corrected["score"]
                for row in home["homeworks"]), "Corrected homework missing from Home")
    rows = api(http, "GET", participants)["results"]
    require(len(rows) == 1 and rows[0]["id"] == participant_id and
            not {"staff_memo", "memo", "completion_history", "recipient_contacts"}.intersection(rows[0]),
            "Student clinic visibility differs")
    invoice = api(http, "GET", "student/" + invoice_path)
    require([p["id"] for p in invoice["payments"]] == expected and invoice["paid_amount"] == 3000,
            "Student fee readback differs")
    api(http, "GET", "community/admin/posts/", 403)


def verify_student_exam(tenant, password, student, exam, first_session, graded_exam_id, checks):
    with requests.Session() as http:
        login(http, tenant, user_display_username(student.user), password)
        me = api(http, "GET", "core/me/")
        require(me["id"] == student.user_id and me["tenantRole"] == "student", "Unexpected student identity")
        api(http, "GET", "results/admin/student-grades/", 403,
            params={"student_id": student.pk, "include_exam_corrections": 1})
        verify_student_lists(http, checks)
        items = api(http, "GET", "student/exams/")["items"]
        matching = [row for row in items if row["id"] == exam.pk]
        require(len(matching) == 1, "Shared exam must appear once for the enrolled student")
        path = f"student/exams/{exam.pk}/"
        detail = api(http, "GET", path)
        for row in (matching[0], detail):
            require((row["id"], row["session_id"], row["pass_score"]) == (exam.pk, first_session.pk, exam.pass_score),
                    "Student exam session or fractional cutoff differs")
        questions = api(http, "GET", path + "questions/")
        total = sum(Decimal(str(row["score"])) for row in questions)
        require([row["number"] for row in questions] == list(range(1, exam.choice_question_count + 1))
                and total == Decimal(str(exam.max_score)), "Student question numbers or approved score total differ")
        offline = api(http, "GET", f"results/me/exams/{exam.pk}/")
        require(offline["total_score"] == exam.max_score, "Student objective grade differs after regrade")
        grade = api(http, "GET", f"results/me/exams/{graded_exam_id}/")
        require(grade["total_score"] == 95, "Student did not receive the corrected grade")
    return {"manual_score": grade["total_score"], "offline_score": offline["total_score"],
            "listed": len(matching), "pass_score": detail["pass_score"], "question_points": str(total)}


def require_learning_scenario(tenant, seal):
    """Keep the checks on the sealed, disposable tenant without changing its program."""
    require(os.environ.get("ACADEMY_RUNTIME_ENV") == "development"
            and tenant.code.startswith("qa-ymath-realuse-wn-")
            and seal.action == "development.wrong-note.setup" and seal.result == "success"
            and seal.target_tenant_id == tenant.pk and seal.payload.get("tenant_id") == tenant.pk
            and seal.payload.get("tenant_code") == tenant.code and seal.payload.get("schema") == WRONG_NOTE_SETUP_SCHEMA,
            "Unexpected development report scope")
    require(learning_features_enabled(tenant), "Learning tools unavailable")


def enable_jsw_scenario(tenant, seal):
    """Opt in only the sealed disposable tenant, after the common workflows."""
    require_learning_scenario(tenant, seal)
    program = Program.objects.get(tenant=tenant, is_active=True)
    program.feature_flags = {**program.feature_flags, "jsw_academy": True}
    program.save(update_fields=["feature_flags"])
    require(jsw_enabled(tenant), "Dedicated reports unavailable")


def download_print_file(url, key, label):
    target = urlsplit(url)
    require(target.scheme == "https" and target.netloc == urlsplit(settings.R2_ENDPOINT).netloc
            and unquote(target.path) == f"/{settings.R2_STORAGE_BUCKET}/{key}", f"Unexpected {label} destination")
    # Never send the API session's authorization header to the signed attachment.
    with requests.Session() as download:
        download.trust_env = False
        try:
            response = download.get(url, timeout=(5, 45), allow_redirects=False)
        except requests.RequestException:
            raise CommandError(f"Development {label} download failed") from None
    require(response.status_code == 200 and 0 < len(response.content) < 20_000_000, f"Invalid development {label}")
    return response.content


def download_custom_hwpx(url, key):
    return download_print_file(url, key, "HWPX")


def verify_custom_hwpx(http, tenant, exam, enrollment, seal):
    path = "results/wrong-notes/documents/"
    options = {"title": "QA English", "accent": "#16465C", "writing_space_mm": 48}
    requested = api(http, "POST", path, 202, json={
        "enrollment_id": enrollment.pk, "exam_id": exam.pk, "output_format": "hwpx", "document_options": options,
    })
    pk = requested["job_id"]
    status = poll(lambda: api(http, "GET", f"{path}{pk}/"), lambda row: row["status"] == "DONE",
                  lambda row: row["status"] == "FAILED", "Customized HWPX")
    doc = WrongNotePDF.objects.get(pk=pk, enrollment=enrollment, enrollment__tenant=tenant, exam=exam)
    key = f"tenants/{tenant.pk}/results/wrong-notes/{pk}.hwpx"
    require(doc.file_path == key and doc.document_options == options and status["output_format"] == "hwpx",
            "Saved custom print settings differ")
    content = download_custom_hwpx(status["file_url"], key)
    with zipfile.ZipFile(io.BytesIO(content)) as package:
        require("QA English" in package.read("Contents/section0.xml").decode()
                and "#16465C" in package.read("Contents/header.xml").decode().upper()
                and package.read("Contents/section1.xml").count(b"_____________________________") == 5,
                "Custom HWPX title, accent or writing space differs")
    job_id = f"wrong-note-pdf-{pk}"
    jobs = AIJobModel.objects.filter(tenant_id=str(tenant.pk), job_id=job_id,
                                     job_type="wrong_note_pdf_generation", source_id=str(pk))
    job = poll(jobs.get, lambda row: row.status == "DONE" and row.completed_at is not None,
               lambda row: row.status == "FAILED", "Custom HWPX terminal receipt", 45)
    require_acks(seal, [job])
    return job_id


def _check_box_positions(section, boxes):
    page = section.find(".//{*}pagePr")
    width, height = int(page.get("width")), int(page.get("height"))
    pictures = section.findall(".//{*}pic")
    require(1 <= len(pictures) <= 2, "The positioned HWPX is missing the problem")
    found = set()
    for picture in pictures:
        pos, size = picture.find("{*}pos"), picture.find("{*}sz")
        require(pos.get("horzRelTo") == pos.get("vertRelTo") == "PAPER" and pos.get("treatAsChar") == "0",
                "An HWPX picture moves with the paragraph")
        w, h = int(size.get("width")), int(size.get("height"))
        cx, cy = int(pos.get("horzOffset")) + w / 2, int(pos.get("vertOffset")) + h / 2
        for key in ("문제", "해설"):
            x, y, bw, bh = boxes[key]
            if (abs(cx - width * (x + bw / 2)) < 2 and abs(cy - height * (y + bh / 2)) < 2
                    and 0 < w <= width * bw + 1 and 0 < h <= height * bh + 1):
                found.add(key)
    require("문제" in found and len(found) == len(pictures), "HWPX pictures do not fit their paper boxes")


def _form_sections(data, *, boxes=None):
    from hwpx import validate_package
    from lxml import etree

    require(validate_package(data).ok, "Generated HWPX package is incomplete")
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        manifest = etree.fromstring(package.read("Contents/content.hpf"))
        files = {item.get("id"): item.get("href") for item in manifest.findall(".//{*}item")}
        count = int(etree.fromstring(package.read("Contents/header.xml")).get("secCnt"))
        sections = []
        for index in range(count):
            section = etree.fromstring(package.read(files[f"section{index}"]))
            tables = section.findall(".//{*}tbl")
            images = [package.read(files[img.get("binaryItemIDRef")]) for img in section.findall(".//{*}img")]
            text = "".join(section.itertext())
            if boxes:
                _check_box_positions(section, boxes)
            label = "나의 오답노트" if boxes else "RETRY"
            require(len(tables) == 2 and images and "{{" not in text and label in text,
                    "HWPX lost its template tables, fields or problem image")
            require(not index or section.find("{*}p").get("pageBreak") == "1", "Missing HWPX page break")
            sections.append(("".join(tables[0].itertext()), text, images))
    return sections


def verify_form_batches(http, tenant, payload, seal):
    from apps.domains.results.services.wrong_note_native_form import sample_hwpx
    from apps.domains.results.services.wrong_note_pdf_service import wrong_note_pdf_storage_key

    root = "results/wrong-notes/"
    name = "QA English handout"
    form = api(http, "POST", root + "forms/", 201, data={"name": name},
               files={"file": ("academy-form.hwpx", sample_hwpx(), "application/vnd.hancom.hwpx")})
    require(form["kind"] == "hwpx" and form["name"] == name and form in api(http, "GET", root + "forms/"),
            "Uploaded HWPX was not persisted in the academy forms list")
    options = {"template_id": form["id"]}
    api(http, "POST", root + "batches/", 400, json={**payload, "output_format": "pdf", "document_options": options})

    def create(students, output_format, settings):
        requested = api(http, "POST", root + "batches/", 202, json={
            **payload, "students": students, "output_format": output_format, "document_options": settings,
        })
        pk = requested["id"]
        path = root + f"batches/{pk}/"
        status = poll(lambda: api(http, "GET", path), lambda row: row["status"] == "DONE",
                      lambda row: row["status"] == "FAILED", f"Form batch {output_format}")
        docs = list(WrongNotePDF.objects.filter(
            batch_id=pk, enrollment__tenant=tenant, lecture__tenant=tenant, lecture_id=payload["lecture_id"],
        ).select_related("enrollment__student").order_by("pk"))
        require(status["output_format"] == output_format
                and sorted(doc.enrollment_id for doc in docs) == sorted(s["enrollment_id"] for s in students)
                and all(doc.status == "DONE" and doc.document_options == settings and doc.output_format == output_format
                        and doc.file_path == wrong_note_pdf_storage_key(job=doc, tenant=tenant) for doc in docs),
                "Saved form batch settings or membership differ")
        return pk, path + "download/", docs

    batch_id, path, docs = create(payload["students"], "hwpx", options)
    require(len(docs) == 2, "Expected two HWPX student files")
    separate = api(http, "GET", path)
    data = download_print_file(separate["url"], batch_archive_key(batch_id, tenant.pk, docs), "HWPX ZIP")
    expected = []
    student_images = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        require(sorted(archive.namelist()) == sorted(student_filename(d) for d in docs), "Unexpected HWPX ZIP members")
        for doc in docs:
            sections = _form_sections(archive.read(student_filename(doc)))
            require(len(sections) == 2 and all(doc.enrollment.student.name in s[0] for s in sections),
                    "HWPX student name or question count differs")
            student_images[doc.enrollment_id] = [images for _, _, images in sections]
            expected.extend(sections)
    combined = api(http, "GET", path, params={"variant": "combined"})
    key = batch_archive_key(batch_id, tenant.pk, docs, combined=True)
    require(_form_sections(download_custom_hwpx(combined["url"], key)) == expected,
            "Combined HWPX differs from the student documents")

    raw = api(http, "GET", root + "forms/sample/", params={"variant": "blank"}, binary=True)
    boxes = {"문제": [0.16, 0.21, 0.66, 0.25], "해설": [0.16, 0.52, 0.66, 0.25], "학생명": [0.23, 0.134, 0.3, 0.04]}
    placed = api(http, "POST", root + "forms/", 201,
                 data={"name": "QA Paper", "settings": json.dumps({"boxes": boxes})},
                 files={"file": ("paper.hwpx", raw, "application/vnd.hancom.hwpx")})
    require(placed["settings"] == {"boxes": boxes} and placed in api(http, "GET", root + "forms/"),
            "HWPX paper coordinates did not persist")
    paper_id, paper_path, (paper,) = create(payload["students"][:1], "hwpx", {"template_id": placed["id"]})
    data = download_custom_hwpx(api(http, "GET", paper_path)["url"], paper.file_path)
    require(api(http, "GET", root + "forms/preview/", params={"batch_id": paper_id}, binary=True) == data,
            "The HWPX paper preview differs from the saved document")
    pages = _form_sections(data, boxes=boxes)
    student = paper.enrollment.student.name
    require(len(pages) == 2 and all(student in text for _, text, _ in pages)
            and [images for _, _, images in pages] == student_images[paper.enrollment_id],
            "The positioned HWPX did not retain the student, problems or explanations")

    journal = {"layout": "journal", "title": "QA Journal", "prompt": "Try again"}
    single, path, (doc,) = create(payload["students"][:1], "pdf", journal)
    data = download_print_file(api(http, "GET", path)["url"], doc.file_path, "journal PDF")
    preview = api(http, "GET", root + "forms/preview/", params={"batch_id": single}, binary=True)
    require(preview == data, "The private preview differs from the downloaded student file")
    with fitz.open(stream=data, filetype="pdf") as pdf:
        text = "".join(page.get_text() for page in pdf)
        require(all(value in text for value in (journal["title"], journal["prompt"], doc.enrollment.student.name))
                and sum(len(page.get_images()) for page in pdf) >= 2, "Journal PDF fields or images differ")
    ids = {f"wrong-note-pdf-{d.pk}" for d in [*docs, paper, doc]}
    jobs = AIJobModel.objects.filter(tenant_id=str(tenant.pk), job_id__in=ids,
                                     job_type="wrong_note_pdf_generation", source_domain="results_wrong_note_pdf")
    completed = poll(lambda: list(jobs.all()),
                     lambda rows: len(rows) == len(ids) and all(j.status == "DONE" and j.completed_at for j in rows),
                     lambda rows: any(j.status == "FAILED" for j in rows), "Form terminal receipts", 45)
    require_acks(seal, completed)
    return sorted(ids)


def verify_jsw_photo_marks(staff, student, homework, target, root, day, first):
    # Exercise a real student photo resubmission under the disposable tenant.
    with fitz.open() as doc:
        page = doc.new_page(width=240, height=100)
        for line, text in enumerate(("1. 1", "2.", "3. 2 3")):
            page.insert_text((12, 22 + line * 25), text)
        image = page.get_pixmap().tobytes("png")
    media_url = f"submissions/submissions/homework/{homework.pk}/media/"
    data = {**target, "position": 0, "client_file_id": str(uuid.uuid4()), "upload_batch_id": str(uuid.uuid4())}
    files = {"file": ("qa-weekly.png", image, "image/png")}
    legacy = api(student, "POST", media_url, 409, data=data, files=files)
    require(legacy["code"] == "HOMEWORK_MEDIA_KIND_CHANGED", "A stale pre-upgrade submission was accepted")
    conflict = api(student, "POST", media_url, 409, data={**data, "submission_kind": "ordinary"}, files=files)
    require(conflict["code"] == "HOMEWORK_MEDIA_KIND_CHANGED", "A stale ordinary submission was accepted")
    media = api(student, "POST", media_url, 201, data={**data, "submission_kind": "weekly_omr"}, files=files)

    def staff_photos():
        rows = api(staff, "GET", f"submissions/submissions/homework/{homework.pk}/", params=target)
        return {str(item["id"]) for row in rows for item in row["files"]}

    require(str(media["id"]) not in staff_photos(), "An unsubmitted photo entered staff review")
    attempt = {**target, "revision": day["revision"], "previous_revision": first["revision"]}
    api(student, "POST", root + "submit/", 400, json={**attempt, "choices": "1-*"})
    photo = api(student, "POST", root + "submit/", 201, json={**attempt, "photo_id": media["id"]})
    require(str(media["id"]) in staff_photos(), "Submitted photo missing from staff review")
    require(photo["attempt"] == 2 and photo["correct"] is None, "An unreviewed photo was graded")
    marks = {**target, "revision": photo["revision"], "day_revision": day["revision"], "choices": "1-*"}
    api(staff, "PATCH", root, json=marks)
    api(staff, "PATCH", root, 409, json={**marks, "choices": "123"})
    state = api(staff, "GET", root)
    require(state["distribution"] == [[1, 0, 0, 0, 0], [0] * 5, [0] * 5], "Invalid photo marks entered the distribution")
    days = api(student, "GET", "homeworks/weekly-omr/mine/")
    saved = next(item["response"] for item in days if item["homework_id"] == homework.pk
                 and item["enrollment_id"] == target["enrollment_id"])
    require(saved["choices"] == "1-*" and saved["correct"] == 1 and not saved["achieved"],
            "Photo mark positions or score changed after reload")


def verify_jsw_retake_report(staff, student, tenant, enrollment, peer):
    """Replay the historical attendance-only roster and first-sitting corrections."""
    from django.utils import timezone
    from apps.domains.attendance.models import Attendance
    from apps.domains.results.models import ExamAttempt, ResultFact, ResultItem

    lesson = Session.objects.create(lecture=enrollment.lecture, order=901, title="합성 실모 재시험")
    Attendance.objects.create(tenant=tenant, enrollment=enrollment, session=lesson, status="PRESENT")
    exam = Exam.objects.create(tenant=tenant, title="합성 1차 답안", exam_type="regular", max_score=100,
                               choice_question_count=2, student_results_published=True)
    exam.sessions.add(lesson)
    sheet = Sheet.objects.create(exam=exam, total_questions=2)
    questions = [ExamQuestion.objects.create(sheet=sheet, number=n, score=50) for n in (1, 2)]
    first = ExamAttempt.objects.create(exam=exam, enrollment=enrollment, attempt_index=1, status="done",
                                       is_representative=False, meta={"initial_snapshot": {"total_score": 50, "max_score": 100}})
    retake = ExamAttempt.objects.create(exam=exam, enrollment=enrollment, attempt_index=2, is_retake=True, status="done")
    result = Result.objects.create(target_type="exam", target_id=exam.pk, enrollment=enrollment, attempt=retake,
                                   total_score=100, max_score=100, submitted_at=timezone.now())
    for q in questions:
        ResultItem.objects.create(result=result, question=q, source="manual", is_correct=True, score=50, max_score=50)

    def mark(index, source, correct):
        ResultFact.objects.create(target_type="exam", target_id=exam.pk, enrollment=enrollment, attempt=first,
                                  submission_id=0, question_id=questions[index].pk, source=source, is_correct=correct)

    mark(0, "manual", True)
    mark(0, "online_pending", False)
    mark(1, "omr_scan", False)
    base = f"results/admin/exams/{exam.pk}/review-report/"
    api(staff, "PUT", base + "settings/", json={
        "version": 0, "enabled": True, "questions": [{"id": q.pk, "label": "QA"} for q in questions],
    })
    own = f"results/me/exams/{exam.pk}/review-report/"
    path = base + f"{enrollment.pk}/"
    initial = api(staff, "GET", path)
    require(initial["status"] == "ready" and initial["trends"][-1]["correct"] is None
            and [row["correct"] for row in initial["questions"]] == [None, False]
            and not ExamEnrollment.objects.filter(exam=exam).exists(), "Legacy report invented a grade or assignment")
    api(student, "GET", own, 404)
    ExamEnrollment.objects.create(exam=exam, enrollment=peer)
    detail = api(staff, "GET", "results/admin/student-grades/",
                 params={"student_id": enrollment.student_id, "include_exam_corrections": 1})
    row, = [item for item in detail["exams"] if item["exam_id"] == exam.pk]
    require(row["correction"] is None, "Retained score exposed a decision outside the updated assignment")
    api(staff, "PATCH", f"results/admin/sessions/{lesson.pk}/score-correction/", 400, json={
        "enrollment_id": enrollment.pk, "source_type": "exam", "source_id": exam.pk,
        "completed": True, "note": "합성 배정 변경", "expected_updated_at": None,
    })
    ExamEnrollment.objects.create(exam=exam, enrollment=enrollment)
    require(api(student, "GET", own)["questions"][0]["correct"] is None, "Pending first answer reported as graded")
    mark(0, "manual_grid", True)
    for client, url in ((student, own), (staff, path)):
        report = api(client, "GET", url)
        require(report["trends"][-1]["score"] == 50 and report["trends"][-1]["correct"] == 1
                and [row["correct"] for row in report["questions"]] == [True, False],
                "Reloaded report mixed a retake with the corrected first sitting")
    verify_grade_detail(staff, lesson, enrollment, exam, 50)
    result.refresh_from_db()
    require(result.total_score == 100, "First-sitting correction changed a perfect retake")


def verify_chat_settings(owner, staff, student, chat, messages, group):
    path = chat + "settings/"
    api(student, "GET", path, 403)
    initial = api(owner, "GET", path)
    require(initial == {"version": 0, "allow_group_messages": False}, "Unexpected initial settings")
    grant = {**initial, "allow_group_messages": True}
    api(staff, "PUT", path, 403, json=grant)
    saved = api(owner, "PUT", path, json=grant)
    api(owner, "PUT", path, 409, json=grant)
    require(saved == api(owner, "GET", path) == {"version": 1, "allow_group_messages": True},
            "Group permission did not persist")
    contacts = api(student, "GET", chat + "contacts/")["contacts"]
    require([r["role"] for r in contacts] == ["owner"], "Unexpected direct recipient after enabling groups")
    api(student, "POST", messages, 403, json={"client_id": str(uuid.uuid4()), "body": "QA direct"})
    group_path = chat + f"rooms/{group}/messages/"
    rooms = api(student, "GET", chat + "rooms/")["rooms"]
    require(any(r["id"] == group and r["can_send"] for r in rooms), "Group permission missing")
    sent = api(student, "POST", group_path, 201, json={"client_id": str(uuid.uuid4()), "body": "QA allowed"})
    require(api(staff, "GET", group_path)["messages"][-1]["id"] == sent["id"], "Student group message missing")
    restored = api(owner, "PUT", path, json={**saved, "allow_group_messages": False})
    require(api(owner, "GET", path) == restored == {"version": 2, "allow_group_messages": False},
            "Reset did not persist")
    api(student, "POST", group_path, 403, json={"client_id": str(uuid.uuid4()), "body": "QA revoked"})
    require(api(student, "GET", group_path)["messages"][-1]["id"] == sent["id"], "Group history changed")


def verify_jsw_private_chat(staff, student, tenant, password, enrollment):
    person = TenantMembership.objects.get(tenant=tenant, role="student", is_active=True, user=enrollment.student.user)
    chat = "community/review-chat/"
    room = api(staff, "POST", chat + "direct/", json={"member_ids": [person.pk]})["rooms"][0]["id"]
    messages = chat + f"rooms/{room}/messages/"
    message = {"client_id": str(uuid.uuid4()), "body": "QA staff message"}
    sent = api(staff, "POST", messages, 201, json=message)
    require(sent["id"] == api(staff, "POST", messages, json=message)["id"], "Message was not idempotent")
    inbox = api(student, "GET", messages)["messages"]
    require(len(inbox) == 1 and inbox[0]["body"] == message["body"], "Missing private teacher message")
    api(student, "POST", chat + f"rooms/{room}/read/", json={"message_id": sent["id"]})
    rooms = api(student, "GET", chat + "rooms/")["rooms"]
    require(any(r["id"] == room and not r["can_send"] and r["unread_count"] == 0 for r in rooms),
            "The admin notice must remain readable but read-only.")
    reply = {"client_id": str(uuid.uuid4()), "body": "QA student reply"}
    api(student, "POST", messages, 403, json=reply)
    group = f"lecture-{enrollment.lecture_id}"
    require(any(r["id"] == group and r["can_send"] is False for r in rooms), "Lecture must be read-only")
    api(student, "POST", chat + f"rooms/{group}/messages/", 403, json=reply)
    contacts = api(student, "GET", chat + "contacts/")["contacts"]
    require([r["role"] for r in contacts] == ["owner"], "Unexpected student direct contacts")
    owner_room = api(student, "POST", chat + "direct/", json={"member_ids": [contacts[0]["member_id"]]})["rooms"][0]
    require(owner_room["can_send"], "Student cannot message the owner")
    thread = chat + f"rooms/{owner_room['id']}/messages/"
    question = api(student, "POST", thread, 201, json=reply)
    with requests.Session() as owner:
        login(owner, tenant, "ymath-qa-organization-owner", password)
        require(api(owner, "GET", thread)["messages"][-1]["id"] == question["id"], "Student message missing")
        answer = api(owner, "POST", thread, 201, json={"client_id": str(uuid.uuid4()), "body": "QA answer"})
        require(api(student, "GET", thread)["messages"][-1]["id"] == answer["id"], "Owner reply missing")
        history = api(staff, "GET", messages)["messages"]
        require([row["id"] for row in history] == [sent["id"]], "Rejected student reply was saved")
        verify_chat_settings(owner, staff, student, chat, messages, group)


def verify_learning_reports(staff, tenant, password, exam, homework, enrollment, peer):
    root = f"homeworks/{homework.pk}/weekly-omr/"
    target = {"enrollment_id": enrollment.pk}
    day = api(staff, "PUT", root, json={
        "revision": None, "week": 1, "day": 1, "first_number": 1, "answer_key": "123",
        "question_types": ["Grammar | QA", "Reading | QA", "Grammar | QA"], "threshold": 70, "online": True,
    })["day"]
    report = root + "report/"
    comment = {**target, "comment": "QA teacher feedback", "comment_version": 0}
    api(staff, "PUT", report, json=comment)
    api(staff, "PUT", report, 409, json=comment)
    base = f"results/admin/exams/{exam.pk}/review-report/"
    settings_path = base + "settings/"
    original = api(staff, "GET", settings_path)
    api(staff, "PUT", settings_path, json={
        "version": original["version"], "enabled": True,
        "questions": [{"id": row["id"], "label": "Reading | QA"} for row in original["questions"]],
    })
    teacher_report = api(staff, "GET", base + f"{enrollment.pk}/")
    require(teacher_report["status"] == "ready" and teacher_report["questions"][0]["source"] == "QA",
            "Teacher report did not retain the paper source")
    with requests.Session() as student:
        login(student, tenant, user_display_username(enrollment.student.user), password)
        api(student, "GET", report, 404, params={"enrollment_id": peer.pk})
        api(student, "PUT", report, 403, json=comment)
        api(student, "GET", settings_path, 403)
        answer = {**target, "revision": day["revision"], "choices": "121"}
        first = api(student, "POST", root + "submit/", 201, json=answer)
        require(api(student, "POST", root + "submit/", json=answer)["attempt"] == 1, "Duplicate booklet attempt")
        grades = api(student, "GET", "student/grades/", params={"scope": "rows"})
        require(any(row["homework_id"] == homework.pk and row["enrollment_id"] == enrollment.pk
                    and row.get("is_weekly_omr") is True and row["submission_state"] == "awaiting_review"
                    for row in grades["homeworks"]), "Weekly submission missing from student grades")
        own = api(student, "GET", report, params=target)
        require(own["comment"] == comment["comment"] and own["days"][0]["correct"] == 2
                and own["rounds"] == [{"number": 1, "complete": True}]
                and own["days"][0]["class_average_pct"] is None and "answer_key" not in own,
                "Weekly answer readback or small-cohort privacy differs")
        verify_jsw_photo_marks(staff, student, homework, target, root, day, first)
        exam_report = api(student, "GET", f"results/me/exams/{exam.pk}/review-report/")
        require(exam_report["status"] == "ready" and exam_report["rounds"] == teacher_report["rounds"]
                and exam_report["trends"][-1]["score"] == exam.max_score
                and exam_report["questions"][0]["class"]["rate"] is None, "Student report differs")
        verify_jsw_retake_report(staff, student, tenant, enrollment, peer)
        verify_jsw_private_chat(staff, student, tenant, password, enrollment)
    latest = api(staff, "GET", report, params=target)
    require(latest["days"][0]["correct"] == 1 and [item["number"] for item in latest["wrong"]] == [2, 3],
            "Teacher report did not preserve the latest photo marks")
    require(latest["days"][0]["class_average_pct"] == 33.3
            and [q["class_correct_pct"] for q in latest["questions"]] == [100, 0, 0],
            "Day average and per-question rates must use the same graded photo")
    return {"weekly": True, "mock_exam": True, "private_chat": True}


def verify_online_access(staff, student, exam_id, enrollment):
    path = f"exams/{exam_id}/online-access/"
    detail = f"student/exams/{exam_id}/"

    def entry(roster):
        return next(row for row in roster["items"] if row["student_id"] == enrollment.student_id)

    row = entry(api(staff, "GET", path))
    require(row["online_allowed"] and row["can_change"], "New exam should allow online answers")
    payload = {"items": [{"enrollment_id": row["enrollment_id"], "online_allowed": False,
                          "expected_version": row["version"]}]}
    restricted = entry(api(staff, "PUT", path, json=payload))
    api(staff, "PUT", path, 409, json=payload)
    require(not api(student, "GET", detail)["online_allowed"], "In-person restriction missing")
    api(student, "GET", detail + "questions/", 403)
    payload["items"][0].update(online_allowed=True, expected_version=restricted["version"])
    api(staff, "PUT", path, json=payload)
    require(api(student, "GET", detail)["online_allowed"], "Online answers not restored")


def verify_wrong_note_reports(staff, tenant, password, scope, materials, enrollment, selection):
    """Use one student report and one manual row in the same real Tools print run."""
    root = "results/wrong-notes/"
    for source in selection["sources"]:
        item = materials[source["type"], source["id"]]
        require(item["collection_available"] and not item["collection_enabled"],
                "New course must start with collection closed")
        api(staff, "PUT", root + "collection/", json={
            "lecture_id": scope["lecture_id"], "type": item["type"], "id": item["id"],
            "enabled": True, "expected_version": item["collection_version"],
        })
    with requests.Session() as student:
        login(student, tenant, user_display_username(enrollment.student.user), password)
        exam_id = next(item["id"] for item in selection["sources"] if item["type"] == "exam")
        verify_online_access(staff, student, exam_id, enrollment)
        path = root + "my-reports/"
        rows = api(student, "GET", path)
        require(rows["can_edit"] and len(rows["results"]) == 2, "Student materials are incomplete")
        for item in rows["results"]:
            require(item["enrollment_id"] == enrollment.pk and item["numbers"] is None
                    and "correct_answer" not in item, "Student saw an unexpected row")
            source = next(s for s in selection["sources"] if (s["type"], s["id"]) == (item["type"], item["id"]))
            body = {"enrollment_id": enrollment.pk, "type": item["type"], "id": item["id"],
                    "numbers": source["numbers"], "expected_version": item["version"]}
            saved = api(student, "PUT", path, json=body)
            api(student, "PUT", path, 409, json={**body, "numbers": []})
            require(saved["numbers"] == source["numbers"], "Student selection changed on save")
        reloaded = api(student, "GET", path)["results"]
        require(len(reloaded) == 2 and all(item["numbers"] for item in reloaded),
                "Student submissions did not survive reload")
    updated = api(staff, "GET", root + "range/", params=scope)
    for source in selection["sources"]:
        item = next(r for r in updated["sources"] if (r["type"], r["id"]) == (source["type"], source["id"]))
        reports = item["reports"]
        require(len(reports) == 1 and reports[0]["enrollment_id"] == enrollment.pk
                and reports[0]["numbers"] == source["numbers"], "Staff report selection differs")
        source["report_version"] = reports[0]["version"]
        api(staff, "PUT", root + "collection/", json={
            "lecture_id": scope["lecture_id"], "type": item["type"], "id": item["id"],
            "enabled": False, "expected_version": item["collection_version"],
        })


def run(tenant, password):
    lecture = Lecture.objects.filter(tenant=tenant).order_by("pk").first()
    lessons = list(Session.objects.filter(lecture=lecture, session_type="REGULAR").order_by("regular_order"))
    enrollments = list(Enrollment.objects.filter(tenant=tenant, lecture=lecture).select_related("student__user").order_by("pk"))
    require([s.regular_order for s in lessons] == [1, 2] and len(enrollments) == 2, "Unexpected QA roster")
    exam = Exam.objects.create(tenant=tenant, title="합성 과학", exam_type="regular", grading_mode="choice",
                               choice_question_count=25, max_score=99.99, pass_score=50.5)
    exam.sessions.add(lessons[0])
    ExamEnrollment.objects.bulk_create([ExamEnrollment(exam=exam, enrollment=e) for e in enrollments])
    seal = OpsAuditLog.objects.get(action="development.wrong-note.setup", target_tenant=tenant, result="success")
    verify_segmentation_retry(exam, seal)
    with requests.Session() as http:
        login(http, tenant, "ymath-qa-teacher", password)
        exam_job, exam_review_ms = segment_and_approve(http, exam, 25)
        homework = Homework.objects.create(tenant=tenant, session=lessons[1], title="합성 실험 과제")
        api(http, "POST", f"homeworks/{homework.pk}/source-exam/")
        homework.refresh_from_db()
        hw_job, hw_review_ms = segment_and_approve(http, homework.source_exam, 5, attach_answers=True)
        for enrollment in enrollments:
            HomeworkAssignment.objects.create(tenant=tenant, session=lessons[1], homework=homework, enrollment=enrollment)
        scope = {"lecture_id": lecture.pk, "from_session_order": 1, "to_session_order": 2}
        root = "results/wrong-notes/"
        catalog = api(http, "GET", root + "range/", params=scope)
        materials = {(row["type"], row["id"]): row for row in catalog["sources"]}
        for identity, count in [(("exam", exam.pk), 25), (("homework", homework.pk), 5)]:
            row = materials[identity]
            require(row["ready"] and sorted(row["question_numbers"]) == list(range(1, count + 1))
                    and not row["unavailable_numbers"]
                    and set(row["enrollment_ids"]) == {e.pk for e in enrollments}, "Range source is incomplete")
        numbers = [(25, 4), (7, 2)]
        selection = [{"enrollment_id": e.pk, "sources": [
            {"type": "exam", "id": exam.pk, "numbers": [a]}, {"type": "homework", "id": homework.pk, "numbers": [b]},
        ]} for e, (a, b) in zip(enrollments, numbers)]
        payload = {**scope, "students": selection}
        # Preserve the original two-page form assertions. The standard PDF also
        # exercises nonconsecutive members of a real [6~8] passage and a singleton.
        form_payload = deepcopy(payload)
        selection[0]["sources"][0]["numbers"] = [6, 8, 25]
        def grading_state():
            return (
                list(Result.objects.filter(enrollment__in=enrollments).order_by("pk").values()),
                list(HomeworkScore.objects.filter(enrollment__in=enrollments).order_by("pk").values()),
                list(AnswerKey.objects.filter(exam_id__in=[exam.pk, homework.source_exam_id]).order_by("pk").values()),
            )
        before = grading_state()
        verify_wrong_note_reports(http, tenant, password, scope, materials, enrollments[0], selection[0])
        batch = api(http, "POST", root + "batches/", 202, json=payload)
        duplicate = api(http, "POST", root + "batches/", 202, json=payload)
        require(duplicate["id"] == batch["id"], "Repeating an identical print request created another batch")
        path = root + f"batches/{batch['id']}/"
        poll(lambda: api(http, "GET", path), lambda r: r["status"] == "DONE",
             lambda r: r["status"] == "FAILED", "Student PDFs", 300)
        docs = list(WrongNotePDF.objects.filter(batch_id=batch["id"], lecture=lecture).select_related("enrollment__student"))
        require(len(docs) == 2, "Unexpected number of student PDFs")
        link = api(http, "GET", path + "download/")["url"]
        key = batch_archive_key(batch["id"], tenant.pk, docs)
        with zipfile.ZipFile(io.BytesIO(download_print_file(link, key, "ZIP"))) as archive:
            names = [student_filename(d) for d in docs]
            require(sorted(archive.namelist()) == sorted(names), "ZIP members differ from the two enrolled students")
            for doc in docs:
                ix = [e.pk for e in enrollments].index(doc.enrollment_id)
                verify_pdf(
                    archive.read(student_filename(doc)), doc.enrollment.student.name,
                    [6, 8, *numbers[ix]] if ix == 0 else numbers[ix],
                    shared_reference="공통 지문은 2쪽 6번 참조" if ix == 0 else None,
                )
        expected_jobs = {exam_job, hw_job, *(f"wrong-note-pdf-{d.pk}" for d in docs)}
        def done_jobs():
            return set(AIJobModel.objects.filter(tenant_id=str(tenant.pk), job_id__in=expected_jobs,
                                                 status="DONE", completed_at__isnull=False).values_list("job_id", flat=True))
        poll(done_jobs, lambda ids: ids == expected_jobs, lambda _ids: False, "AI and Tools terminal receipts", 45)
        completed_jobs = list(AIJobModel.objects.filter(tenant_id=str(tenant.pk), job_id__in=expected_jobs))
        ai_ids = sorted(j.job_id for j in completed_jobs if j.job_type == "question_segmentation")
        tools_ids = sorted(j.job_id for j in completed_jobs if j.job_type == "wrong_note_pdf_generation")
        require(set(ai_ids) == {exam_job, hw_job} and set(tools_ids) == expected_jobs - set(ai_ids),
                "Completed jobs have unexpected worker types")
        index_stats = {}
        index_timings = verify_exam_indexes(seal, completed_jobs, exam, homework.source_exam, index_stats=index_stats)
        # One observation per fixture, without extra uploads or performance gates.
        timings = {}
        for job in completed_jobs:
            if job.job_id not in ai_ids:
                continue
            is_exam = job.job_id == exam_job
            sample = {"upload_to_review": exam_review_ms if is_exam else hw_review_ms}
            sample.update(index_timings.get(job.job_id, {}))
            if job.started_at and job.completed_at:
                sample["worker"] = round((job.completed_at - job.started_at).total_seconds() * 1000)
            timings["exam" if is_exam else "homework"] = sample
        require(grading_state() == before, "Printing changed the approved keys or student grades")
        checks = verify_domain_lists(http, tenant, enrollments[0])
        verify_roster_and_homework(http, tenant, lessons[0], enrollments[0])
        require_learning_scenario(tenant, seal)
        before = grading_state()
        custom = {"acknowledged_form_jobs": verify_form_batches(http, tenant, form_payload, seal)}
        from apps.core.services.teacher_draft_development_scenario import verify_teacher_drafts
        feedback = api(http, "GET", f"results/admin/exams/{exam.pk}/enrollments/{enrollments[0].pk}/feedback-context/")
        require(set(feedback) == {"history", "references"}, "Unexpected feedback preview")
        custom["teacher_draft_jobs"] = verify_teacher_drafts(http, tenant, seal, lessons[0])
        from apps.core.services.problem_conversion_development_scenario import verify_conversion_review, verify_review_archive
        custom["conversion_review"] = verify_conversion_review(http, tenant, seal)
        custom["review_archive"] = verify_review_archive(http, tenant, seal)
        require(grading_state() == before, "Form printing changed the approved keys or student grades")

        def verify_first_print():
            custom["acknowledged_hwpx_job"] = verify_custom_hwpx(http, tenant, exam, enrollments[0], seal)

        verify_offline_answers(http, exam, enrollments[0], on_first_save=verify_first_print)
        api(http, "GET", f"homeworks/{homework.pk}/weekly-omr/", 404)
        api(http, "GET", f"results/admin/exams/{exam.pk}/review-report/settings/", 404)
        enable_jsw_scenario(tenant, seal)
        custom.update(verify_learning_reports(http, tenant, password, exam, homework, *enrollments))
        graded_exam_id = verify_manual_grades(http, tenant, enrollments[0], lessons[0])
        verify_mixed_review(http, exam)
        custom["numbered_paper"] = verify_numbered_paper(http, tenant, seal)
        custom["acknowledged_hwpx_review"] = verify_hwpx_paper(http, tenant, seal)
        from apps.core.services.excel_roster_development_scenario import verify_excel_roster
        custom["acknowledged_excel_roster"] = verify_excel_roster(http, tenant, seal, *enrollments)
        from apps.core.services.workbook_development_scenario import verify_workbook

        custom["workbook"] = verify_workbook(http, tenant, seal, password, lessons[0], enrollments)
    # Extend the same exam only after both students' original ZIP members have been checked.
    exam.sessions.add(lessons[1])
    student_exam = verify_student_exam(tenant, password, enrollments[0].student, exam, lessons[0], graded_exam_id, checks)
    return {"exam_questions": 25, "homework_questions": 5, "approved_answers": 30, "students": 2, "pdf_members": 2,
            "student_exam": student_exam, "domain_lists_verified": True, "segmentation_retry_verified": True, "jsw": custom,
            "lesson_work": {"stale_mark_rejected": True, "sitting_retry_preserved_grade": True},
            "segmentation_ms": timings,
            "exam_indexes": index_stats,
            "acknowledged_segmentation_jobs": ai_ids, "acknowledged_print_jobs": tools_ids}
