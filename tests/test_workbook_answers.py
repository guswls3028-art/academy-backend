"""Verify native workbook pairing, review and both answer writers without external calls."""
from itertools import permutations
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests

from academy.adapters.ai.detection.workbook_keys import recognize_workbook_key
from academy.application.use_cases.ai.pipelines import paired_source_pipeline as paired
from academy.domain.tools.workbook_answers import parse_workbook_key
from apps.core.services.workbook_development_scenario import KEYS, workbook_files
from apps.shared.contracts.ai_job import AIJob


def test_order_is_not_a_multiple_choice_set():
    key = parse_workbook_key(KEYS[0])
    for letters in permutations("BCD"):
        for sep in ("", " ", "-", "→"):
            assert key.matches(sep.join(letters)) == (letters == ("D", "C", "B"))
    for bad in ("DCB-D", "CCB", "BC", "D-C-B!", "D|C|B", ["D", "C", "B"], None, ""):
        assert not key.matches(bad)
    for bad in ("[순서] CDD", "[어법·주제] red / blue", "[빈칸] fast /", "[빈칸] dog||cat / air"):
        assert parse_workbook_key(bad) is None


def test_alias_is_local_and_spelling_matters():
    key = parse_workbook_key("[빈칸] à la carte|a menu / well-known / a menu")
    assert key.matches("A\u0300   LA carte / well-known/ a menu")
    assert key.matches("a menu / well-known / a menu")
    for bad in ("a menu / a menu / well-known", "a menu / wellknown / a menu", "a menu / / a menu",
                "a menu / well-known / -", "à la carte|a menu / well-known / a menu", "a menu",
                "a menu / well-known / a menu / extra", "a menu / well-known / a men\u200bu"):
        assert not key.matches(bad)


def test_incomplete_conflicting_or_unrelated_text_does_not_become_a_key():
    prompt = "01\nBook 1강\nRun f\nor stop n\n."
    solution = "01\n1강\n1) fast 빠르게\n2) now 지금"
    assert recognize_workbook_key(prompt, solution, 1) == KEYS[2]
    for bad in (solution.replace("2)", "3)"), solution.replace("fast", "slow"), solution.replace("1강", "11강"),
                solution.replace("01", "06"), solution + "\n2) now 지금", solution.splitlines()[0]):
        assert recognize_workbook_key(prompt, bad, 1) is None
    ordered = "01\n1강\n(A) (B) (C) (D) ____ → ____ → ____"
    assert not recognize_workbook_key(ordered, "01\n1강\nD-C-B\nC-B-D", 1)
    prompt = "01\n1강\n" + "\n".join(f"[red / blue]{i})" for i in range(1, 10)) + "\n주제 완성 ⓐ ⓑ ⓒ"
    solution = "01\n1강\n" + "\n".join(f"{i}) red" for i in range(1, 10))
    solution += "\n주제 완성\nⓐwater (rain도정답)\nⓑair\nⓒthe soil\n근거: 예시"
    assert recognize_workbook_key(prompt, solution, 1) == KEYS[1]
    for bad in (solution.replace("ⓒ", "ⓑ"), solution.replace("5)", "4)"),
                solution.replace("1) red", "1) sun"), solution.replace("도정답", "아님")):
        assert recognize_workbook_key(prompt, bad, 1) is None


def paired_result(tmp_path, tenant, exam, files, **kw):
    for name, data, _ in files.values():
        (tmp_path / name).write_bytes(data)
    payload = dict(exam_id=str(exam), explanation_filename="teacher.pdf", explanation_source_requested=True,
                   explanation_download_url="offline", **kw)
    job = AIJob.new(type="question_segmentation", payload=payload)
    ctx = dict(job=job, tenant_id=str(tenant), record_progress=Mock(), payload=payload)
    with (
        patch("apps.infrastructure.storage.exam_images._get_s3_client"),
        patch.object(paired, "download_to_tmp", return_value=str(tmp_path / "explanation_file.pdf")),
        patch.object(paired, "cleanup_tmp_for_path"),
    ):
        primary = paired.run_pdf_question_pipeline(local_path=str(tmp_path / "file.pdf"), **ctx)
        result = paired.attach_paired_source_results(primary_result=primary, **ctx).result
    assert "_workbook_prompts" not in result
    return job, result


@pytest.mark.parametrize("options", [{}, {"jsw_workbook": True, "answer_source_requested": True}])
def test_no_opt_in_or_separate_key_never_fills_gaps(tmp_path, options):
    files = workbook_files(Path("apps/domains/assets/omr/renderer/fonts/NotoSansKR-Regular.ttf"))
    _, result = paired_result(tmp_path, 7, 10, files, **options)
    assert len(result["explanations"]) == 3 and not result["answers"]


@pytest.mark.django_db(transaction=True)
def test_review_to_online_and_teacher_grades(live_server, tmp_path, settings, monkeypatch):
    from django.utils import timezone
    from apps.core.management.commands.verify_development_wrong_notes import setup
    from apps.core.models import OpsAuditLog
    from apps.core.services import wrong_note_development_scenario as scenario
    from apps.core.services.workbook_development_scenario import verify_workbook
    from apps.domains.ai.callbacks import _handle_exam_ai_result
    from apps.domains.ai.models import AIJobModel
    from apps.domains.enrollment.models import Enrollment
    from apps.domains.exams.models import Exam

    settings.TENANT_HEADER_CODE_ALLOWED_HOSTS = ("127.0.0.1", "localhost")
    monkeypatch.setenv("ACADEMY_RUNTIME_ENV", "development")
    monkeypatch.setenv("ACADEMY_DEVELOPMENT_RELEASE_ID", "sha-" + "1" * 40 + "-run-57-1")
    password = "qa-synthetic-answers"
    tenant = setup("qa-ymath-realuse-wn-57-1-123456789abc", "a" * 64, password)
    seal = OpsAuditLog.objects.get(action="development.wrong-note.setup", target_tenant=tenant)
    scenario.enable_jsw_scenario(tenant, seal)
    from apps.domains.lectures.models import Lecture
    lecture = Lecture.objects.filter(tenant=tenant).order_by("pk").first()
    enrollments = list(Enrollment.objects.filter(tenant=tenant, lecture=lecture).order_by("pk"))
    lesson = enrollments[0].lecture.sessions.order_by("regular_order").first()
    request = requests.Session.request
    original_api = scenario.api

    def loopback(http, method, url, **kwargs):
        assert url.startswith("http://127.0.0.1:8000/api/v1/")
        return request(http, method, url.replace("http://127.0.0.1:8000", live_server.url, 1), **kwargs)

    def api(http, method, path, *args, **kwargs):
        if path == "exams/pdf-extract/":
            exam = Exam.objects.get(id=kwargs["data"]["exam_id"])
            view = "apps.domains.exams.views.pdf_question_extract_view."
            with (
                patch(view + "upload_fileobj_to_r2_storage"),
                patch(view + "generate_presigned_download_url", return_value="https://example.test/doc.pdf"),
                patch(view + "dispatch_ai_job", return_value={"job_id": "qa-workbook"}) as dispatch,
            ):
                original_api(http, method, path, *args, **kwargs)
            payload = dispatch.call_args.kwargs["payload"]
            assert payload["jsw_workbook"] is True and payload["explanation_download_url"]
            job, result = paired_result(tmp_path, tenant.pk, exam.pk, kwargs["files"], jsw_workbook=payload["jsw_workbook"])
            assert [r["answer"] for r in result["answers"]] == list(KEYS)
            AIJobModel.objects.create(job_id=job.id, job_type=job.type, tenant_id=str(tenant.pk),
                                      source_domain="exams", source_id=str(exam.pk), status="DONE",
                                      completed_at=timezone.now())
            _handle_exam_ai_result(job_id=job.id, status="DONE", result_payload=result,
                                   error=None, source_id=str(exam.pk))
            return {"job_id": job.id}
        return original_api(http, method, path, *args, **kwargs)

    with (
        patch.object(requests.Session, "request", loopback),
        patch.object(scenario, "api", api),
        patch.object(scenario, "require_acks") as ack,
        patch("apps.domains.ai.gateway.dispatch_job"),
        patch("apps.domains.ai.contracts.dispatch_job"),
        patch("apps.infrastructure.storage.r2.generate_presigned_get_url_storage", return_value="https://example.test/file"),
        requests.Session() as http,
    ):
        scenario.login(http, tenant, "ymath-qa-teacher", password)
        result = verify_workbook(http, tenant, seal, password, lesson, enrollments)
    assert result["online"] == 30 and result["offline"] == 20
    ack.assert_called_once()
