"""Synthetic JSW workbook exercised only in the disposable wrong-note scenario."""
from io import BytesIO
from time import monotonic

from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas


def workbook_files(font):
    pdfmetrics.registerFont(TTFont("QaWorkbook", str(font)))
    result = {}
    for teacher in (False, True):
        stream = BytesIO()
        pdf = Canvas(stream, pagesize=(600, 840))

        def line(x, y, text, white=False):
            pdf.setFillColorRGB(*((1, 1, 1) if white else (0, 0, 0)))
            pdf.setFont("QaWorkbook", 10)
            pdf.drawString(x, 840 - y, text)

        line(43, 30, "DAY 01")
        line(182, 40, "해설" if teacher else "WORKBOOK")
        if not teacher:
            line(42, 80, "1. 합성 연습")
        for i in range(3):
            x = 42 + (180 * i if teacher else 0)
            y = 120 if teacher else 120 + i * 196
            pdf.setFillColorRGB(.1, .1, .6)
            pdf.rect(x - 2, 840 - y - 3, 16, 15, stroke=0, fill=1)
            line(x, y, f"{i+1:02}", True)
            line(x + 20, y, f"{i+1}강")
            if i == 0:
                lines = (["D-C-B", "(A) 설명"] if teacher else
                         ["(A) Start (B) End (C) Middle (D) Earlier", "____ → ____ → ____"])
            if i == 1:
                if teacher:
                    lines = [f"{n}) red" for n in range(1, 10)] + [
                        "주제 완성", "ⓐwater (rain도정답)", "ⓑair", "ⓒthe soil", "근거: 합성 예시",
                    ]
                else:
                    lines = [f"[red / blue]{n})" for n in range(1, 10)] + ["주제 완성 ⓐ ⓑ ⓒ"]
            if i == 2:
                lines = ["1) fast 빠르게", "2) now 지금"] if teacher else ["Run f", "and stop n", "."]
            for j, text in enumerate(lines, 1):
                line(x, y + 15 * j, text)
        pdf.showPage()
        pdf.save()
        key = "explanation_file" if teacher else "file"
        result[key] = (key + ".pdf", stream.getvalue(), "application/pdf")
    return result


def verify_grading(http, tenant, exam, password, enrollments):
    import requests
    from apps.core.models.user import user_display_username
    from apps.core.services.wrong_note_development_scenario import api, login, require
    from apps.domains.exams.models import AnswerKey, ExamQuestion

    questions = list(ExamQuestion.objects.filter(sheet__exam=exam).order_by("number"))
    keys = AnswerKey.objects.get(exam=exam).answers
    require([keys.get(str(q.id)) for q in questions] == list(KEYS), "Approved workbook key changed")
    answers = {str(q.pk): ans for q, ans in zip(questions, ("d→c→b", CORRECT, "fast/now"), strict=True)}
    order, _, blanks = answers
    first, other = enrollments
    path = f"results/admin/exams/{exam.pk}/enrollments/{first.pk}/manual-answers/"
    payload = {"answers": {**answers, order: "B-C-D"}, "expected_version": None, "note": "합성 답안"}
    preview = api(http, "POST", path, json=payload)
    require(preview["total_score"] == 20, "Order was ignored in offline grading")
    api(http, "POST", path, json={**payload, "apply": True, "preview_token": preview["preview_token"]})
    require(api(http, "GET", path)["answers"] == payload["answers"], "Manual workbook answers changed")
    with requests.Session() as student:
        login(student, tenant, user_display_username(other.student.user), password)
        root = f"student/exams/{exam.pk}/"
        items = api(student, "GET", root + "questions/")
        require([row["answer_format"] for row in items] == [
            "workbook:order:3", "workbook:grammar:12", "workbook:blank:2",
        ] and all(not ({"answer", "region_meta", "correct_answer"} & row.keys()) for row in items),
                "Student received a key or incorrect workbook format")
        api(student, "POST", root + "submit/", 400, json={"answers": {**answers, blanks: "fast"}})
        api(student, "POST", root + "submit/", 201, json={"answers": answers})
        grade = api(student, "GET", f"results/me/exams/{exam.pk}/")
        require(grade["total_score"] == 30, "Student workbook result differs after reload")
    return {"offline": 20, "online": 30, "invalid_rejected": True}


KEYS = ("[순서] D-C-B", "[어법·주제] " + "red / " * 9 + "water|rain / air / the soil", "[빈칸] fast / now")
CORRECT = "RED/" * 9 + "rain/air/the  soil"


def verify_workbook(http, tenant, seal, password, lesson, enrollments):
    from pathlib import Path
    from django.conf import settings
    from apps.core.services.wrong_note_development_scenario import (
        api, poll, require, require_acks, require_learning_scenario,
    )
    from apps.domains.ai.models import AIJobModel
    from apps.domains.exams.models import AnswerKey, Exam, ExamEnrollment

    require_learning_scenario(tenant, seal)
    exam = Exam.objects.create(tenant=tenant, title="합성 연습", exam_type="regular", grading_mode="choice",
                               choice_question_count=3, max_score=30, pass_score=10)
    exam.sessions.add(lesson)
    ExamEnrollment.objects.bulk_create([ExamEnrollment(exam=exam, enrollment=e) for e in enrollments])
    files = workbook_files(Path(settings.BASE_DIR) / "domains/assets/omr/renderer/fonts/NotoSansKR-Regular.ttf")
    start = monotonic()
    upload = api(http, "POST", "exams/pdf-extract/", 202,
                 data={"exam_id": exam.pk, "workbook_answers": "ordered_v1"}, files=files)
    path = f"exams/{exam.pk}/segmentation-review/"
    review = poll(lambda: api(http, "GET", path), lambda r: r["status"] == "review_required",
                  lambda r: r["status"] == "failed", "Workbook segmentation", 420)
    elapsed = round((monotonic() - start) * 1000)
    items = sorted(review["items"], key=lambda row: row["number"])
    require([row["answer"] for row in items] == list(KEYS) and review["paired_source_status"] == "complete"
            and all(row["answer_source_image_url"] and row["explanation_image_url"] for row in items)
            and not AnswerKey.objects.filter(exam=exam).exists(), "Workbook proposal differs")
    submitted = [{k: row[k] for k in ("id", "number", "included", "answer")} for row in items]
    api(http, "POST", path + "approve/", 400, json={"items": [*submitted[:2], {**submitted[2], "answer": "1"}]})
    require(not AnswerKey.objects.filter(exam=exam).exists(), "Rejected workbook was saved")
    api(http, "POST", path + "approve/", json={"items": submitted})
    jobs = AIJobModel.objects.filter(tenant_id=str(tenant.pk), job_id=upload["job_id"],
                                     job_type="question_segmentation", source_domain="exams", source_id=str(exam.pk))
    job = poll(jobs.get, lambda row: row.status == "DONE" and row.completed_at is not None,
               lambda row: row.status == "FAILED", "Workbook receipt", 45)
    require_acks(seal, [job])
    return {"acknowledged_job": job.job_id, "upload_to_review_ms": elapsed,
            **verify_grading(http, tenant, exam, password, enrollments)}
