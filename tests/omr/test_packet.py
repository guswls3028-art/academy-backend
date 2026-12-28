from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.apps import apps
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.domains.assets.omr.views.omr_document_views import ExamOMRPdfView
from apps.domains.submissions.models import OmrUploadBatchItem
from apps.domains.submissions.tests.omr_receipt_test_support import OmrReceiptFixture
from apps.domains.submissions.views.exam_omr_batch_upload_view import ExamOMRBatchUploadView
from apps.support.omr.payload_builder import build_omr_payload
from django.core.files.uploadedfile import SimpleUploadedFile

from academy.adapters.ai.omr.engine import AnswerDetectConfig, detect_omr_answers_v7
from academy.adapters.ai.omr.packet import is_unassembled
from academy.adapters.ai.omr.warp import align_to_a4_landscape
from academy.application.use_cases.ai.pipelines.dispatcher import _load_omr_image_bgr
from apps.domains.assets.omr.dto.omr_document import OMRDocument
from apps.domains.assets.omr.renderer.packet_pdf import render_packets
from apps.domains.assets.omr.services.meta_generator import build_omr_meta
from apps.domains.submissions.views.exam_omr_batch_upload_view import _file_validation_error
from apps.support.omr.packet import issue_packets, validate_front


def _paper(copies=2):
    doc = OMRDocument(exam_title="문항 풀이", mc_count=20, essay_count=2, choice_symbols="latin")
    contract = SimpleNamespace(
        essay_count=2, objective_question_numbers=range(1, 21), essay_question_numbers=(21, 22),
        questions=[SimpleNamespace(exam_question_id=i) for i in range(1, 23)], fingerprint=lambda: "scope",
    )
    with (
        patch("apps.support.omr.packet.resolve_template_exam_for_tenant") as template,
        patch("apps.support.omr.packet.build_omr_sheet_contract", return_value=contract),
    ):
        template.return_value.sheet = object()
        packets = issue_packets(
            tenant=SimpleNamespace(pk=82), exam=SimpleNamespace(pk=2937), doc=doc, count=3, copies=copies,
        )
    return doc, packets


def test_different_families_exams_and_replaced_structure_fail_closed():
    _, (first, second) = _paper()
    assert len(set(first + second)) == 6
    scope = dict(tenant_id=82, exam_id=2937, fingerprint="scope")
    assert validate_front(first[0], **scope) == first
    for other in ({"tenant_id": 5}, {"exam_id": 4}, {"fingerprint": "different"}):
        with pytest.raises(ValueError):
            validate_front(first[0], **(scope | other))
    for invalid in (first[1], first[0].replace(":13:", ":12:"), None, "", "H1:"):
        with pytest.raises(ValueError):
            validate_front(invalid, **scope)


@pytest.mark.parametrize("printed", [
    ["H1:2937:AF37307DDD400E:13:2649B2C9D570D58A2438",
     "H1:2937:AF37307DDD400E:23:B53EFD3704E38871AD9E",
     "H1:2937:AF37307DDD400E:33:B1A27CE842F474EFD50C"],
    ["H1:2937:B2525E55CF0B7B:13:A73269361530FF47B158",
     "H1:2937:B2525E55CF0B7B:23:B292D3D9E3893D679523",
     "H1:2937:B2525E55CF0B7B:33:300D6A00A1AF01E29093"],
    ["H1:2937:DEBD790E581DA5:13:DFAAE33771A77D6819D1",
     "H1:2937:DEBD790E581DA5:23:2D569F506AD78B312486",
     "H1:2937:DEBD790E581DA5:33:A16F1A1C661B59A77EAD"],
])
def test_printed_marker_sampling_does_not_skip_order_validation(tmp_path, printed):
    # Synthetic QR patterns missed at the original 200 dpi decoder scales.
    doc = OMRDocument(exam_title="OMR test", mc_count=20, essay_count=2, choice_symbols="latin")
    path = tmp_path / "synthetic.pdf"
    path.write_bytes(render_packets(doc, [printed]))
    _, details = _load_omr_image_bgr(str(path), packet=printed)
    assert details["pdf_page_count"] == 3
    with pytest.raises(ValueError):
        _load_omr_image_bgr(str(path), packet=[printed[0], printed[2], printed[1]])


def test_order_and_missing_versus_single_page_contract(tmp_path):
    doc, (first, second) = _paper()
    path = tmp_path / "exam.pdf"
    data = render_packets(doc, [first])
    path.write_bytes(data)
    upload = SimpleUploadedFile("exam.pdf", data, content_type="application/pdf")
    assert _file_validation_error(upload)[0] == "multipage_pdf"
    assert _file_validation_error(upload, packet_pages=first) is None
    assert _file_validation_error(upload, packet_pages=first[:2])[0] == "invalid_packet"
    with pytest.raises(ValueError):
        _load_omr_image_bgr(str(path))
    front, details = _load_omr_image_bgr(str(path), packet=first)
    assert details["pdf_page_count"] == 3
    meta = build_omr_meta(question_count=20, n_choices=5, essay_count=2)
    aligned = align_to_a4_landscape(image_bgr=front, meta=meta)
    assert aligned.success and is_unassembled(aligned.image)
    answers = detect_omr_answers_v7(image_bgr=aligned.image, meta=meta, config=AnswerDetectConfig())
    assert all(answer.status == "blank" for answer in answers)
    for wrong in (first[:2], [first[0], first[2], first[1]], [first[0], second[1], first[2]], [first[0]] * 3):
        with pytest.raises(ValueError):
            _load_omr_image_bgr(str(path), packet=wrong)


class PacketReceiptTests(OmrReceiptFixture, TestCase):
    def test_print_upload_retry_and_structure_change(self):
        sheet = self.exam.sheet
        sheet.total_questions = 2
        sheet.save()
        question = apps.get_model("exams", "ExamQuestion")
        question.objects.create(sheet=sheet, number=1, score=5, question_kind="choice")
        essay = question.objects.create(sheet=sheet, number=2, score=5, question_kind="essay")
        issued = []

        def issue(**kwargs):
            issued.extend(issue_packets(**kwargs))
            return issued

        with patch("apps.support.omr.packet.issue_packets", side_effect=issue):
            response = self.request(
                ExamOMRPdfView.as_view(), {"packet_pages": 3, "copies": 1}, exam_id=self.exam.pk,
            )
        self.assertEqual(response.status_code, 200, getattr(response, "data", None))
        self.assertIn("no-store", response["Cache-Control"])
        markers, = issued
        batch_id = self.initialize()

        def send(front):
            request = APIRequestFactory().post("/", {
                "batch_id": str(batch_id), "item_ordinals": ["1"], "packet_fronts": [front],
                "files": [SimpleUploadedFile("packet.pdf", response.content, content_type="application/pdf")],
            }, format="multipart")
            request.tenant = self.tenant
            force_authenticate(request, user=self.user)
            return ExamOMRBatchUploadView.as_view()(request, exam_id=self.exam.id)

        self.assertEqual(send(markers[1]).status_code, 400)
        self.storage.assert_not_called()
        result = send(markers[0])
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data["created_count"], 1, result.data)
        self.assertEqual(send(markers[0]).data["created_count"], 0)
        submission = OmrUploadBatchItem.objects.get(batch_id=batch_id).submission
        self.assertEqual(submission.payload["packet_front"], markers[0])
        with patch("apps.support.omr.payload_builder.generate_presigned_get_url", return_value="test"):
            for angle in (0, 180):
                submission.payload.update(manual_rotation_degrees=angle, verified_packet_pages=["stale"])
                self.assertEqual(build_omr_payload(submission)["verified_packet_pages"], markers)
            essay.question_kind = "choice"
            essay.save()
            with self.assertRaises(ValueError):
                build_omr_payload(submission)
