"""Follow real PDF segmentation, review and rendering. Only external storage/dispatch are fake."""

from hashlib import sha256
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import zipfile

import fitz
from PIL import Image
import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIRequestFactory, force_authenticate

from academy.adapters.ai.detection import segment_dispatcher
from academy.application.use_cases.ai.pipelines.pdf_question_pipeline import run_pdf_question_pipeline
from apps.core.models import Tenant, TenantMembership
from apps.core.services.wrong_note_development_scenario import expected_answer, synthetic_paper, verify_pdf
from apps.domains.ai.callbacks import _handle_exam_ai_result
from apps.domains.ai.models import AIJobModel
from apps.domains.enrollment.models import Enrollment
from apps.domains.exams.models import Exam, ExamEnrollment, ExamQuestion, Sheet
from apps.domains.exams.views.segmentation_review_view import ExamSegmentationApproveView
from apps.domains.lectures.models import Lecture, Session
from apps.domains.results.services import wrong_note_pdf_service as pdf
from apps.domains.students.models import Student
from apps.shared.contracts.ai_job import AIJob
from apps.support.results.wrong_note_passages import attach_passages


def _paper(path):
    font = Path("apps/domains/assets/omr/renderer/fonts/NotoSansKR-Regular.ttf")
    with fitz.open() as doc:
        for i in range(2):
            page = doc.new_page(width=595, height=842)
            def line(x, y, text):
                page.insert_text((x, y), text, fontname="noto", fontfile=str(font), fontsize=11)
            if not i:
                line(30, 52, "[1~3] 다음 글을 읽고 물음에 답하시오.")
                line(30, 78, "The birds fly home in spring.")
            for j, y in enumerate((164, 488)):
                line(33, y, f"{j + 1 + i * 2}. 다음 중 옳은 것은?")
                # The PDF assertions distinguish the first full crop and the
                # later repeated crop by dimensions after whitespace trimming.
                line(33, y + (72 if i else 90), "① 1   ② 2   ③ 3   ④ 4   ⑤ 5")
        doc.save(path)


@pytest.fixture
def workbook(db, tmp_path, monkeypatch, request):
    tenant = Tenant.objects.create(code="qa-print-passage", name="QA")
    teacher = get_user_model().objects.create_user(username="qa-teacher", tenant=tenant)
    TenantMembership.ensure_active(tenant=tenant, user=teacher, role="teacher")
    exam = Exam.objects.create(tenant=tenant, title="Reading", segmentation_status="processing")
    user = get_user_model().objects.create_user(username="qa-reader", tenant=tenant)
    student = Student.objects.create(tenant=tenant, user=user, name="Reader", ps_number="P01", omr_code="98765432")
    lecture = Lecture.objects.create(tenant=tenant, name="QA", title="Course", subject="SCIENCE")
    enrollment = Enrollment.objects.create(tenant=tenant, student=student, lecture=lecture)
    exam.sessions.add(Session.objects.create(lecture=lecture, title="Reading", order=1))
    ExamEnrollment.objects.create(exam=exam, enrollment=enrollment)
    path = tmp_path / "reading.pdf"
    smoke = getattr(request, "param", None) == "development"
    if smoke:
        path.write_bytes(synthetic_paper(25))
    else:
        _paper(path)
    objects = {}

    def save(*, key, fileobj, **kwargs):
        objects[key] = fileobj.read()

    client = Mock()
    client.upload_fileobj.side_effect = lambda *, Key, Fileobj, **kw: save(key=Key, fileobj=Fileobj)
    monkeypatch.setattr("apps.infrastructure.storage.exam_images._get_s3_client", lambda: client)
    monkeypatch.setattr(pdf, "get_object_bytes_r2_storage", lambda *, key, **kw: objects.get(key))
    monkeypatch.setattr(pdf, "upload_fileobj_to_r2_storage", save)
    job = AIJob.new(type="question_segmentation", payload={})
    AIJobModel.objects.create(
        job_id=job.id, job_type=job.type, tenant_id=str(tenant.pk), source_domain="exams", source_id=str(exam.pk),
    )
    segment_dispatcher.begin_pdf_seg_scope()
    try:
        output = run_pdf_question_pipeline(
            job=job, local_path=str(path), payload={"exam_id": str(exam.pk)},
            tenant_id=str(tenant.pk), record_progress=lambda *a, **kw: None,
        )
    finally:
        segment_dispatcher.cleanup_registered_pdf_seg_tmp_dirs()
    assert output.status == "DONE"
    payload = json.loads(json.dumps(output.result))
    assert "shared_passage_v1" not in payload["questions"][3]
    if smoke:
        assert not any(row.get("quality_flags") for row in payload["questions"])
        assert len(payload["answers"]) == len(payload["explanations"]) == 25
    with patch("apps.domains.ai.gateway.dispatch_job"), patch("apps.domains.ai.contracts.dispatch_job"):
        _handle_exam_ai_result(job_id=job.id, status="DONE", result_payload=payload, error=None, source_id=str(exam.pk))
        proposals = list(exam.question_proposals.all())
        assert len(proposals) == (25 if smoke else 4)
        assert not ExamQuestion.objects.filter(sheet__exam=exam).exists()
        group = proposals[5:8] if smoke else proposals[:3]
        assert len({p.region_meta["shared_passage_v1"]["group"] for p in group}) == 1
        items = [{"id": p.pk, "number": p.number, "answer": expected_answer(p.number)} for p in proposals]
        approval = APIRequestFactory().post("/", {
            "items": items, "acknowledge_segmentation_warnings": True,
        }, format="json")
        approval.tenant = tenant
        force_authenticate(approval, user=teacher)
        result = ExamSegmentationApproveView.as_view()(approval, exam_id=exam.pk)
        assert result.status_code == 200, result.data
    questions = {q.number: q for q in ExamQuestion.objects.filter(sheet__exam=exam)}

    def render(numbers, fmt="pdf"):
        note = SimpleNamespace(
            id=102, batch_id=18, lecture_id=lecture.pk, from_session_order=1, to_session_order=1,
            exam_id=None, output_format=fmt,
            source_selection=[{"type": "exam", "id": exam.pk, "numbers": numbers}],
        )
        key = pdf.generate_and_store_wrong_note_pdf(job=note, enrollment=enrollment, tenant=tenant)
        return objects[key]

    return tenant, exam, questions, objects, render


def _pdf_rows(data):
    with fitz.open(stream=data, filetype="pdf") as doc:
        return [(page.get_text(), [(i[2], i[3]) for i in page.get_images()]) for page in doc][1:]


@pytest.mark.parametrize("workbook", ["development"], indirect=True)
def test_development_smoke_has_both_shared_and_standalone_selections(workbook):
    *_, render = workbook
    verify_pdf(render([6, 8, 25]), "Reader", [6, 8, 25], shared_reference="공통 지문은 2쪽 6번 참조")
    verify_pdf(render([7]), "Reader", [7])


def test_nonconsecutive_selection_single_selection_and_cross_page_reference(workbook):
    _, _, questions, objects, render = workbook
    third = questions[3]
    with Image.open(io.BytesIO(objects[third.image_key])) as original:
        size = original.size
    height = third.region_meta["shared_passage_v1"]["height"]
    reduced = (size[0], size[1] - height)
    first = _pdf_rows(render([1, 3]))[0]
    assert "공통 지문은 2쪽 1번 참조" in first[0]
    assert reduced in first[1] and size not in first[1]
    single = _pdf_rows(render([3]))[0]
    assert "공통 지문" not in single[0] and single[1] == [size]
    second = _pdf_rows(render([1, 2, 3]))[1]
    assert "공통 지문은 2쪽 1번 참조" in second[0] and second[1] == [reduced]
    with zipfile.ZipFile(io.BytesIO(render([1, 3], "hwpx"))) as archive:
        xml = "".join(archive.read(p).decode() for p in archive.namelist() if p.startswith("Contents/section"))
        assert "공통 지문은 1번째 문제(1번) 참조" in xml
        images = [archive.read(p) for p in archive.namelist() if p.startswith("BinData/") and p.endswith(".png")]
        with Image.open(io.BytesIO(objects[third.image_key])) as original:
            expected = original.convert("RGB").crop((0, height, *size))
        # Every original body pixel and all of the answer choices remain.
        assert any(Image.open(io.BytesIO(raw)).convert("RGB").tobytes() == expected.tobytes() for raw in images)


def test_manual_edits_lookalikes_and_legacy_keep_full_images(workbook):
    _, _, questions, objects, render = workbook
    third = questions[3]
    key = third.image_key
    meta = third.region_meta
    with Image.open(io.BytesIO(objects[key])) as image:
        changed = image.convert("RGB")
    changed.putpixel((5, 5), (180, 55, 20))
    buffer = io.BytesIO()
    changed.save(buffer, format="PNG")
    alternate = buffer.getvalue()

    def unchanged():
        text, sizes = _pdf_rows(render([1, 3]))[0]
        assert "공통 지문" not in text and changed.size in sizes

    original = objects[key]
    objects[key] = alternate
    unchanged()
    objects[key] = original
    for replacement in ({}, {**meta, "problem_crop_ratio": 0.9}, {**meta, "detected_number": 12}):
        third.region_meta = replacement
        third.save(update_fields=["region_meta"])
        unchanged()
    mark = meta["shared_passage_v1"]
    new_digest = sha256(alternate).hexdigest()
    third.image_key = key.replace(mark["png"], new_digest)
    third.region_meta = {**meta, "shared_passage_v1": {**mark, "png": new_digest}}
    third.save(update_fields=["region_meta", "image_key"])
    objects[third.image_key] = alternate
    unchanged()


def test_other_workbook_sheet_or_tenant_cannot_supply_a_reference(workbook):
    tenant, exam, questions, _, _ = workbook
    first, third = questions[1], questions[3]
    other = Exam.objects.create(tenant=tenant, title="Other")
    clone = ExamQuestion.objects.create(
        sheet=Sheet.objects.create(exam=other), number=3, region_meta=third.region_meta,
        image_key=third.image_key.replace(f"questions/{exam.pk}/", f"questions/{other.pk}/"),
    )
    def row(q, kind="exam"):
        return {"question_id": q.pk, "question_number": q.number, "exam_id": exam.pk,
                "_question_image_key": q.image_key, "source_type": kind, "source_id": exam.pk}

    for rows in ([row(first), row(third, "homework")], [row(first), row(clone)]):
        attach_passages(rows, tenant_id=tenant.pk)
        assert "_passage" not in rows[0] or rows[0]["_passage"] is not rows[1].get("_passage")
    rows = [row(first), row(third)]
    attach_passages(rows, tenant_id=tenant.pk + 1)
    assert all("_passage" not in r for r in rows)
