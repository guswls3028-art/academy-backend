"""Native numbered layouts and exact scoped matching through the worker and callback boundary."""

from pathlib import Path
from unittest.mock import Mock

import cv2
import fitz
import numpy as np
import pytest

from academy.adapters.ai.detection.numbered_paper import detect_numbered_paper
from academy.application.use_cases.ai.pipelines import numbered_pdf_pipeline as numbered
from academy.domain.tools.segmentation_review import match_numbered_source


FONT = str(Path("apps/domains/assets/omr/renderer/fonts/NotoSansKR-Regular.ttf"))


def text(p, x, y, value, color=(0, 0, 0)):
    p.insert_text((x, y), value, fontname="noto", fontfile=FONT, fontsize=11, color=color)


def run(doc, tmp_path, monkeypatch, *, fail=None):
    path = tmp_path / "paper.pdf"
    doc.save(path)
    doc.close()
    stored = {}

    def upload(*, Fileobj, Key, **kw):
        if fail and fail in Key:
            raise OSError("Storage unavailable")
        stored[Key] = cv2.imdecode(np.frombuffer(Fileobj.read(), np.uint8), 1)

    client = Mock()
    client.upload_fileobj.side_effect = upload
    monkeypatch.setattr("apps.infrastructure.storage.exam_images._get_s3_client", lambda: client)
    result = numbered.numbered_pdf_result(str(path), "problem", "7", "10", "123", lambda *a: None)
    client.close.assert_called_once_with()
    return result, stored


def page(doc, day):
    p = doc.new_page(width=600, height=840)
    text(p, 42, 22, f"DAY {day:02}")
    text(p, 42, 45, "WORKBOOK")
    return p


def test_same_local_numbers_are_preserved_and_dividers_are_not(tmp_path, monkeypatch):
    doc = fitz.open()
    for day in (1, 2):
        p = page(doc, day)
        text(p, 42, 99, "01  Read the sentence.", (.2, .1, .7))
        text(p, 42, 155, "first choice")
        p.draw_line((42, 159), (120, 159), color=(1, 0, 0), width=1)
        text(p, 280, 200, "long", (0, 0, 1))
        p.draw_line((42, 221), (290, 221), dashes="[1 2] 0", color=(0, 1, 0))
        text(p, 42, 246, "02  Another question", (.2, .1, .7))
        text(p, 42, 300, "another choice")
    result, saved = run(doc, tmp_path, monkeypatch)
    qs = result["questions"]
    assert [q["original_number"] for q in qs] == [1, 2, 1, 2]
    assert [q["workbook_ref"] for q in qs] == [[1, 1, 1], [1, 1, 2], [2, 1, 1], [2, 1, 2]]
    first = saved[result["question_image_keys"][1]]
    assert np.any(np.all(first == [0, 0, 255], axis=2))
    assert np.any(np.all(first == [255, 0, 0], axis=2))
    assert not np.any(np.all(first == [0, 255, 0], axis=2))
    assert not np.any(first[:, -1] < 180)
    entries = [{"workbook_ref": q["workbook_ref"], "question_number": q["original_number"],
                "answer": str(q["number"])} for q in reversed(qs)]
    for _ in range(2):  # worker result followed by callback revalidation
        matched, ambiguous, extra = match_numbered_source(qs, entries)
        assert not ambiguous and not extra
        assert {n: e["answer"] for n, e in matched.items()} == {n: str(n) for n in range(1, 5)}
        entries = list(matched.values())


def test_workbook_box_is_attached_once_to_each_question(tmp_path, monkeypatch):
    doc = fitz.open()
    p = page(doc, 3)
    text(p, 42, 80, "[01~02] Read the text.")
    text(p, 42, 107, "01  First", (.3, .1, .4))
    p.draw_rect((42, 135, 290, 290))
    text(p, 55, 160, "Shared passage", (1, 0, 0))
    text(p, 42, 331, "First choice")
    text(p, 42, 392, "02  Second", (.3, .1, .4))
    text(p, 42, 440, "Second choice")
    result, saved = run(doc, tmp_path, monkeypatch)
    one, two = [q["shared_passage_v1"] for q in result["questions"]]
    assert one["group"] == two["group"]
    a, b = [saved[key] for key in result["question_image_keys"].values()]
    h = one["height"]
    assert np.array_equal(a[:h], b[:h])
    for tile in (a, b):
        assert np.any(np.all(tile[:h] == [0, 0, 255], axis=2))
        assert not np.any(np.all(tile[h:] == [0, 0, 255], axis=2))


def test_partial_sequence_keeps_general_splitter(tmp_path):
    doc = fitz.open()
    p = page(doc, 1)
    for number in (1, 3):
        text(p, 42, 110 * number, f"{number:02}  Problem", (.2, .1, .7))
    target = tmp_path / "incomplete.pdf"
    doc.save(target)
    doc.close()
    assert not detect_numbered_paper(str(target))


@pytest.mark.parametrize("fail", [None, "/questions/"])
def test_exam_continues_across_columns_and_ends_in_left_column(tmp_path, monkeypatch, fail):
    doc = fitz.open()
    for i in range(2):
        p = doc.new_page(width=600, height=840)
        p.draw_line((300, 65), (300, 790))
        text(p, 42, 42, "2학년 과목코드 12")
        if not i:
            text(p, 31, 100, "[1~2] Common text")
            text(p, 31, 170, "1. First")
            text(p, 31, 690, "2. Second")
            text(p, 320, 120, "continued", (1, 0, 0))
        else:
            text(p, 31, 120, "3. Last")
            text(p, 120, 400, "- 끝 -")
            text(p, 42, 450, "Note", (0, 1, 0))
    result, saved = run(doc, tmp_path, monkeypatch, fail=fail)
    assert result["total_questions"] == 3
    if fail:
        assert not saved
        assert all(q["quality_flags"] == ["image_missing"] for q in result["questions"])
        assert all("shared_passage_v1" not in q for q in result["questions"])
    else:
        _, second, last = [saved[key] for key in result["question_image_keys"].values()]
        assert np.any(np.all(second == [0, 0, 255], axis=2))
        assert last.shape[0] < 80


def test_no_cross_day_or_ambiguous_number_reuse():
    qs = [{"original_number": 1, "number": i, "workbook_ref": [2, i, 1]} for i in [1, 2]]
    entry = {"workbook_ref": [2, 2, 1], "question_number": 1}
    assert match_numbered_source(qs, [entry, entry]) == ({}, {2}, set())
    assert match_numbered_source(qs, [{**entry, "workbook_ref": [1, 2, 1]}]) == ({}, set(), {1})
    assert match_numbered_source(qs, [{"question_number": 1}])[:2] == ({}, {1, 2})
    assert not match_numbered_source(qs, [{**entry, "workbook_ref": [True, 1, 1]}])[0]
    assert not match_numbered_source([qs[0], qs[0]], [entry])[0]
    assert not match_numbered_source([{"number": 1}], [entry, {**entry, "workbook_ref": [2, 1, 1]}])[0]


def test_callback_keeps_local_numbers_after_approval(db):
    from unittest.mock import patch

    from django.contrib.auth import get_user_model
    from rest_framework.test import APIRequestFactory, force_authenticate

    from apps.core.models import Tenant, TenantMembership
    from apps.domains.ai.callbacks import _handle_exam_ai_result
    from apps.domains.ai.models import AIJobModel
    from apps.domains.exams.models import AnswerKey, Exam, ExamQuestion
    from apps.domains.exams.views.segmentation_review_view import ExamSegmentationApproveView
    from apps.shared.contracts.ai_job import AIJob

    tenant = Tenant.objects.create(name="QA", code="qa-workbook-days")
    user = get_user_model().objects.create_user(username="qa-workbook", tenant=tenant)
    TenantMembership.ensure_active(tenant=tenant, user=user, role="teacher")
    exam = Exam.objects.create(tenant=tenant, title="Workbook", segmentation_status="processing")
    job = AIJob.new(type="question_segmentation", payload={})
    AIJobModel.objects.create(
        job_id=job.id, job_type=job.type, tenant_id=str(tenant.pk), source_domain="exams", source_id=str(exam.pk),
    )
    payload = {
        "exam_id": exam.pk, "total_questions": 2, "answer_source_requested": True,
        "question_image_keys": {i: f"tenants/{tenant.pk}/exams/questions/{exam.pk}/q{i}.png" for i in (1, 2)},
        "questions": [{"number": i, "original_number": 1, "workbook_ref": [i, 1, 1]} for i in (1, 2)],
        "answers": [{"question_number": i, "workbook_ref": [i, 1, 1], "answer": str(i + 1)} for i in (2, 1)],
        "explanations": [{"question_number": i, "workbook_ref": [i, 1, 1], "text": f"Day {i}"} for i in (2, 1)],
    }
    with patch("apps.domains.ai.gateway.dispatch_job"), patch("apps.domains.ai.contracts.dispatch_job"):
        _handle_exam_ai_result(job_id=job.id, status="DONE", result_payload=payload, error=None, source_id=str(exam.pk))
        rows = exam.question_proposals.order_by("number")
        assert [(p.detected_number, p.explanation_text) for p in rows] == [(1, "Day 1"), (1, "Day 2")]
        items = [{"id": p.pk, "number": p.number, "answer": p.region_meta["answer_candidate"]} for p in rows]
        request = APIRequestFactory().post("/", {"items": items}, format="json")
        request.tenant = tenant
        force_authenticate(request, user=user)
        response = ExamSegmentationApproveView.as_view()(request, exam_id=exam.pk)
        assert response.status_code == 200, response.data
    saved = list(ExamQuestion.objects.filter(sheet__exam=exam).order_by("number"))
    assert [q.region_meta["workbook_ref"] for q in saved] == [[1, 1, 1], [2, 1, 1]]
    assert AnswerKey.objects.get(exam=exam).answers == {str(q.pk): str(q.number + 1) for q in saved}


@pytest.mark.parametrize(("fail", "expected_mode", "issue"), [
    ("/explanation-sources/", "source_region_preserved", "explanation_source_processing_failed"),
    ("/explanations/", "source_page_preserved", "explanation_source_preserved_manual_review"),
])
def test_independent_teacher_storage_failure_keeps_other_image_and_warns(
    tmp_path, monkeypatch, fail, expected_mode, issue,
):
    from academy.application.use_cases.ai.pipelines.paired_source_pipeline import attach_paired_source_results
    from apps.core.services.wrong_note_development_scenario import synthetic_paper
    from apps.shared.contracts.ai_job import AIJob
    from apps.shared.contracts.ai_result import AIResult

    paper = fitz.open(stream=synthetic_paper(5, numbered_paper=True), filetype="pdf")
    result, saved = run(paper, tmp_path, monkeypatch, fail=fail)
    job = AIJob.new(type="question_segmentation", payload={})
    review = attach_paired_source_results(
        job=job, primary_result=AIResult.done(job.id, result), payload={"exam_id": "10"},
        tenant_id="7", record_progress=lambda *a, **k: None,
    ).result
    assert review["paired_source_status"] == "partial"
    assert issue in review["source_issues"]
    assert len(review["explanations"]) == 5
    for e in review["explanations"]:
        assert e["image_key"] in saved and not e.get("source_attachment_image_key")
        assert e["source_render_mode"] == expected_mode
    assert len({e["image_key"] for e in review["explanations"]}) == (1 if fail == "/explanations/" else 5)


def test_numbered_upload_failure_hides_only_missing_image_and_retries_same_bytes(tmp_path, monkeypatch):
    from apps.core.services.wrong_note_development_scenario import synthetic_paper

    paper = synthetic_paper(5, numbered_paper=True)
    failed, saved = run(fitz.open(stream=paper, filetype="pdf"), tmp_path, monkeypatch, fail="q003.png")
    assert set(failed["question_image_keys"]) == {1, 2, 4, 5}
    third = failed["questions"][2]
    assert third["quality_flags"] == ["image_missing"] and "shared_passage_v1" not in third
    assert failed["explanations"][2]["source_render_mode"] == "source_page_preserved"
    assert failed["explanations"][2]["image_key"] in saved
    retry, retried = run(fitz.open(stream=paper, filetype="pdf"), tmp_path, monkeypatch)
    assert len(retry["question_image_keys"]) == 5 and set(saved) < set(retried)
    assert all(np.array_equal(saved[key], retried[key]) for key in saved)


def test_separate_teacher_pdf_proposes_choices_without_second_upload(tmp_path, monkeypatch):
    from academy.application.use_cases.ai.pipelines import paired_source_pipeline as paired
    from apps.core.services.wrong_note_development_scenario import synthetic_paper
    from apps.shared.contracts.ai_job import AIJob

    with fitz.open(stream=synthetic_paper(5, numbered_paper=True), filetype="pdf") as combined:
        for index in (0, 1):
            with fitz.open() as part:
                part.insert_pdf(combined, from_page=index, to_page=index)
                part.save(tmp_path / f"{index}.pdf")
    client = Mock()
    monkeypatch.setattr("apps.infrastructure.storage.exam_images._get_s3_client", lambda: client)
    download = Mock(return_value=str(tmp_path / "1.pdf"))
    monkeypatch.setattr(paired, "download_to_tmp", download)
    monkeypatch.setattr(paired, "cleanup_tmp_for_path", Mock())
    payload = dict(exam_id="10", explanation_filename="teacher.pdf", explanation_source_requested=True,
                   explanation_download_url="offline")
    job = AIJob.new(type="question_segmentation", payload=payload)
    ctx = dict(job=job, tenant_id="7", record_progress=Mock(), payload=payload)
    primary = paired.run_pdf_question_pipeline(local_path=str(tmp_path / "0.pdf"), **ctx)
    result = paired.attach_paired_source_results(primary_result=primary, **ctx).result
    download.assert_called_once()
    assert result["paired_source_status"] == "complete" and result["answer_source_requested"]
    assert [a["answer"] for a in result["answers"]] == list("12345")
    assert len(result["explanations"]) == 5
    original = {e["source_attachment_image_key"] for e in result["explanations"]}
    assert len(original) == 1 and {a["source_image_key"] for a in result["answers"]} == original
    assert client.upload_fileobj.call_count == 11


def test_right_column_leading_choices_stay_with_previous_question(tmp_path, monkeypatch):
    doc = fitz.open()
    p = page(doc, 3)
    text(p, 42, 110, "01  Question", (.2, .3, .6))
    text(p, 42, 690, "First option")
    text(p, 311, 104, "Second option", (1, 0, 0))
    text(p, 311, 175, "02  Next question", (.3, .1, .6))
    text(p, 311, 244, "First option")
    result, saved = run(doc, tmp_path, monkeypatch)
    one, two = [saved[key] for key in result["question_image_keys"].values()]
    assert np.any(np.all(one == [0, 0, 255], axis=2))
    assert not np.any(np.all(two == [0, 0, 255], axis=2))
