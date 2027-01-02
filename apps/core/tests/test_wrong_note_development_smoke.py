from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.test import LiveServerTestCase, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from PIL import Image

from apps.core.services.development_qa_ownership import WRONG_NOTE_SETUP_SCHEMA, verify_setup_owner
from apps.core.services.development_qa_ai_cleanup import OwnedQaAI
from apps.core.services.development_qa_queue_ack import ACTION, QUEUES, record_ack, require_acks
from apps.core.services.wrong_note_development_scenario import verify_pdf
from apps.core.models import OpsAuditLog, Tenant
from apps.domains.ai.models import AIJobModel
from apps.domains.results.services import wrong_note_pdf_service as pdf
from academy.framework.workers.ai_sqs_worker import _delete_with_ack


class WrongNoteDevelopmentScopeTests(SimpleTestCase):
    def test_numbered_paper_adds_a_distinct_worker_fixture(self):
        from academy.application.use_cases.ai.pipelines.numbered_pdf_pipeline import _identify
        from apps.core.services.wrong_note_development_scenario import expected_answer, synthetic_paper

        with TemporaryDirectory() as directory:
            path = Path(directory) / "exam.pdf"
            for count in (5, 25):
                path.write_bytes(synthetic_paper(count))
                self.assertIsNone(_identify(str(path), "problem"))
            path.write_bytes(synthetic_paper(5, numbered_paper=True))
            questions, solutions = _identify(str(path), "problem")
        self.assertEqual([q.number for q in questions], [1, 2, 3, 4, 5])
        self.assertEqual([q.number for q in questions if q.context], [1, 2, 3])
        self.assertEqual([(s["question_number"], s["answer"], s["page_index"]) for s in solutions],
                         [(n, expected_answer(n), 1) for n in range(1, 6)])

    def test_wrong_note_seal_cannot_authorize_frontend_cleanup(self):
        code, tenant_id, token = "qa-ymath-realuse-wn-123-1-abcdef123456", 98, "b" * 64
        record = {
            "schema": WRONG_NOTE_SETUP_SCHEMA, "tenant_code": code, "tenant_id": tenant_id,
            "owner_sha256": sha256(f"{code}:{tenant_id}:{token}".encode()).hexdigest(),
        }
        with self.assertRaises(PermissionError):
            verify_setup_owner(code, tenant_id, token, record)
        with self.assertRaises(PermissionError):
            verify_setup_owner(code, tenant_id, "a" * 64, record, schema=WRONG_NOTE_SETUP_SCHEMA)
        self.assertEqual(verify_setup_owner(code, tenant_id, token, record, schema=WRONG_NOTE_SETUP_SCHEMA), record)

    def test_readback_distinguishes_students_and_answer_numbers_in_actual_pdf(self):
        numbers = [25, 4]
        def question_image(item, **kwargs):
            return Image.new("RGB", (70, 70), (item["question_number"], 0, 0))
        rows = [{"question_number": number, "question_id": number, "correct_answer": str((number - 1) % 5 + 1),
                 "session_order": i + 1, "exam_title": "합성 시험", "exam_id": i + 1} for i, number in enumerate(numbers)]
        with patch.object(pdf, "_load_question_image", side_effect=question_image):
            content = pdf.build_wrong_note_pdf(enrollment=SimpleNamespace(student=SimpleNamespace(name="검증학생"),
                                               lecture=SimpleNamespace(title="합성 강의")), tenant_name="합성",
                                               items=rows, from_session_order=1, to_session_order=2, exam_id=None)
        verify_pdf(content, "검증학생", numbers)
        with self.assertRaises(CommandError):
            verify_pdf(content, "다른학생", numbers)
        with self.assertRaises(CommandError):
            verify_pdf(content, "검증학생", [7, 2])


class WrongNoteSegmentationRetryTests(TestCase):
    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    def test_failed_dispatch_and_replay_leave_no_unacknowledged_jobs(self):
        from apps.core.models import Program
        from apps.core.services.wrong_note_development_scenario import verify_segmentation_retry
        from apps.domains.exams.models import Exam

        tenant = Tenant.objects.create(name="QA", code="qa-ymath-realuse-wn-123-1-abcdef123456")
        Program.objects.get_or_create(tenant=tenant)
        seal = OpsAuditLog.objects.create(
            action="development.wrong-note.setup", target_tenant=tenant, result="success",
            payload={"schema": WRONG_NOTE_SETUP_SCHEMA, "tenant_code": tenant.code, "tenant_id": tenant.pk},
        )
        exam = Exam.objects.create(tenant=tenant, title="합성 시험", exam_type="regular")
        with patch.dict("os.environ", ACADEMY_RUNTIME_ENV="production"), self.assertRaises(CommandError):
            verify_segmentation_retry(exam, seal)
        with self.captureOnCommitCallbacks() as callbacks:
            # A failed check must roll back before the next run can start.
            with patch("apps.domains.ai.callbacks.dispatch_ai_result_to_domain", return_value=False), \
                    self.assertRaisesRegex(CommandError, "Failed publication"):
                verify_segmentation_retry(exam, seal)
            verify_segmentation_retry(exam, seal)
        self.assertEqual(callbacks, [])
        exam.refresh_from_db()
        self.assertEqual((exam.segmentation_status, exam.source_filename), ("none", ""))
        self.assertFalse(exam.assets.exists())
        self.assertFalse(AIJobModel.objects.filter(tenant_id=str(tenant.pk)).exists())


@override_settings(TENANT_HEADER_CODE_ALLOWED_HOSTS=("127.0.0.1",))
class WrongNoteStudentReadbackTests(LiveServerTestCase):
    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development",
                ACADEMY_DEVELOPMENT_RELEASE_ID=f"sha-{'1' * 40}-run-57-1")
    def test_excel_roster_selected_sheet_and_legacy_retry_require_tools_ack(self):
        from datetime import timedelta
        from django.db import transaction
        from academy.adapters.db.django.repositories_ai import DjangoAIJobRepository
        from academy.application.use_cases.tools.worker_dispatcher import handle_tools_job
        from apps.core.management.commands.verify_development_wrong_notes import setup
        from apps.core.services.excel_roster_development_scenario import verify_excel_roster
        from apps.core.services.wrong_note_development_scenario import enable_jsw_scenario, login
        from apps.domains.enrollment.models import Enrollment
        from apps.shared.contracts.ai_job import AIJob

        password = "qa-excel-test-password"
        tenant = setup("qa-ymath-realuse-wn-57-1-123456789abc", "a" * 64, password)
        seal = OpsAuditLog.objects.get(action="development.wrong-note.setup", target_tenant=tenant)
        enable_jsw_scenario(tenant, seal)
        lecture_id = Enrollment.objects.filter(tenant=tenant).order_by("lecture_id").first().lecture_id
        pair = list(Enrollment.objects.filter(tenant=tenant, lecture_id=lecture_id).order_by("pk"))
        request = requests.Session.request
        storage = {}
        adapter = Mock()
        adapter.download_to_path.side_effect = lambda bucket, key, path: Path(path).write_bytes(storage[key])
        adapter.delete_object.side_effect = lambda bucket, key: storage.pop(key)
        worker = {"DJANGO_SETTINGS_MODULE": "apps.api.config.settings.worker", "WORKER_TYPE": "TOOLS",
                  "DB_NAME": "academy_api_development", "DB_USER": "academy_api_development_app"}

        def upload(*, fileobj, key, **kwargs):
            storage[key] = fileobj.read()

        def loopback(session, method, url, **kwargs):
            self.assertTrue(url.startswith("http://127.0.0.1:8000/api/v1/"))
            response = request(session, method, url.replace("http://127.0.0.1:8000", self.live_server_url, 1), **kwargs)
            if method == "POST" and response.status_code == 202:
                _, job = publish.call_args.args
                self.assertEqual(job.job_type, "excel_parsing")
                now = timezone.now()
                with transaction.atomic():
                    self.assertTrue(DjangoAIJobRepository().mark_running(
                        job.job_id, "qa-tools", now + timedelta(minutes=5), now,
                    ))
                job.refresh_from_db()
                result = handle_tools_job(AIJob(id=job.job_id, type=job.job_type, tenant_id=job.tenant_id,
                                                claim_locked_at=job.locked_at, payload=job.payload))
                self.assertEqual(result.status, "DONE", result.error)
                message = {"job_id": job.job_id, "job_type": job.job_type, "tenant_id": job.tenant_id,
                           "queue_name": QUEUES["TOOLS"], "message_id": str(uuid4()), "receipt_handle": "qa"}
                with patch.dict(os.environ, worker):
                    with self.assertRaises(PermissionError):
                        record_ack({**message, "queue_name": QUEUES["CPU"]})
                    with self.assertRaises(PermissionError):
                        require_acks(seal, [job], wait_seconds=0)
                    queue = Mock()
                    queue.delete.return_value = True
                    self.assertTrue(_delete_with_ack(queue, message, "tools"))
            return response

        excel = "academy.application.use_cases.ai.pipelines.excel_handler."
        with (
            requests.Session() as http,
            patch.object(requests.Session, "request", loopback),
            patch("apps.domains.ai.gateway._publish_after_commit") as publish,
            patch("apps.domains.students.views.student_views.upload_fileobj_to_r2_excel", side_effect=upload),
            patch("apps.support.students.course_upload.upload_fileobj_to_r2_excel", side_effect=upload),
            patch("apps.domains.enrollment.views.upload_fileobj_to_r2_excel", side_effect=upload),
            patch(excel + "R2ObjectStorageAdapter", return_value=adapter),
            patch(excel + "_record_progress"),
        ):
            login(http, tenant, "ymath-qa-teacher", password)
            jobs = verify_excel_roster(http, tenant, seal, *pair)
        self.assertEqual(len(set(jobs)), 6)
        self.assertFalse(storage)

    host = "127.0.0.1"

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development", ACADEMY_OPENAI_API_KEY="synthetic",
                ACADEMY_DEVELOPMENT_RELEASE_ID=f"sha-{'1' * 40}-run-51-1")
    def test_development_pair_requires_both_answers_and_exact_ack(self):
        from apps.core.management.commands.verify_development_wrong_notes import setup
        from apps.core.services.problem_conversion_development_scenario import verify_conversion_review, verify_review_archive
        from apps.domains.ai.models import AIResultModel
        from apps.domains.tools.problem_review.worker import handle_problem_review_analysis_job
        from academy.framework.workers.ai_sqs_worker import _finish_claimed_job
        from apps.core.services.wrong_note_development_scenario import login
        from apps.domains.tools.problem_studio.conversion_worker import handle_conversion_job

        password = "qa-conversion-test-password"
        tenant = setup("qa-ymath-realuse-wn-51-1-123456789abc", "a" * 64, password)
        seal = OpsAuditLog.objects.get(action="development.wrong-note.setup", target_tenant=tenant)
        request = requests.Session.request
        storage = {}
        worker = {"DJANGO_SETTINGS_MODULE": "apps.api.config.settings.worker", "WORKER_TYPE": "CPU",
                  "DB_NAME": "academy_api_development", "DB_USER": "academy_api_development_app"}

        def loopback(session, method, url, **kwargs):
            self.assertTrue(url.startswith("http://127.0.0.1:8000/api/v1/"))
            response = request(session, method, url.replace("http://127.0.0.1:8000", self.live_server_url, 1), **kwargs)
            if method == "POST" and response.status_code == 202:
                delivery, job = publish.call_args.args
                if job.job_type == "problem_review_analysis":
                    result = handle_problem_review_analysis_job(delivery)
                    self.assertEqual(result.status, "DONE", result.error)
                    self.assertIn(job.payload["source_archive_key"], storage)
                    delete.assert_not_called()
                    AIResultModel.objects.create(job=job, payload=result.result)
                else:
                    self.assertEqual(handle_conversion_job(delivery).status, "DONE")
                AIJobModel.objects.filter(pk=job.pk).update(status="DONE", completed_at=timezone.now())
                message = {"job_id": job.job_id, "job_type": job.job_type, "tenant_id": job.tenant_id,
                           "queue_name": QUEUES["CPU"], "message_id": str(uuid4())}
                with patch.dict(os.environ, worker):
                    if job.job_type == "problem_review_analysis":
                        self.assertTrue(_finish_claimed_job(job, message, "basic"))
                        delete.assert_called_once_with(key=job.payload["source_archive_key"])
                    with self.assertRaises(PermissionError):
                        record_ack({**message, "queue_name": QUEUES["TOOLS"]})
                    queue = Mock()
                    message["receipt_handle"] = "test-receipt"
                    queue.delete.return_value = False
                    self.assertFalse(_delete_with_ack(queue, message, "basic"))
                    with self.assertRaises(PermissionError):
                        require_acks(seal, [job], wait_seconds=0)
                    queue.delete.return_value = True
                    self.assertTrue(_delete_with_ack(queue, message, "basic"))
            return response

        def upload(*, fileobj, key, **kwargs):
            storage[key] = fileobj.read()

        def download(*, r2_key, job_id):
            path = Path(directory) / "asset"
            path.write_bytes(storage[r2_key])
            return str(path)

        def proposal(cfg, system, prompt, image, mime, *, thorough):
            number = json.loads(prompt)["question"]["source_number"]
            self.assertTrue(image)
            return {"prompt": "proposal", "choices": [], "answer": str({1: 17, 2: 24}[number]), "explanation": "check"}

        def synthetic_analysis(*, source_draft, source_questions):
            for question in source_draft["questions"]:
                question["key_point"] = "Identify the operation"
            source_draft.update(
                assessment_axes=[{"title": t, "description": "Arithmetic"} for t in ("read", "choose", "compute")],
                key_items=[dict(evidence="sum", question_numbers=["1"], collapse_branches=["a", "b", "c"],
                                recovery_steps=["read", "choose", "compute", "check"])],
                recovery_protocol=dict(within_72_hours=["read"], within_two_weeks=["apply"], next_exam=["check"]),
                parent_guidance=dict(avoid=["blame"], recommended=["encourage"]),
                conclusion=dict(headline="Arithmetic", actions=["review"]),
            )
            return source_draft

        r2 = "apps.infrastructure.storage.r2."
        downloader = "academy.adapters.ai.storage.downloader."
        with (
            TemporaryDirectory() as directory, requests.Session() as http,
            patch.object(requests.Session, "request", loopback),
            patch("apps.domains.ai.gateway._publish_after_commit") as publish,
            patch(r2 + "upload_fileobj_to_r2_storage", side_effect=upload),
            patch(r2 + "delete_object_r2_storage", side_effect=lambda key: storage.pop(key)) as delete,
            patch(r2 + "head_object_r2_storage", side_effect=lambda key: (key in storage, len(storage.get(key, b"")))),
            patch(r2 + "generate_presigned_get_url_storage", return_value="https://storage.example/test"),
            patch(downloader + "download_r2_key_to_tmp", side_effect=download),
            patch(downloader + "cleanup_tmp_for_path", side_effect=lambda path: Path(path).unlink(missing_ok=True)),
            patch("apps.core.services.wrong_note_development_scenario.download_print_file",
                  side_effect=lambda url, key, label: storage[key]),
            patch("apps.domains.tools.problem_studio.conversion_ai._ask", side_effect=proposal) as ask,
            patch("apps.domains.tools.problem_review.worker._record_progress"),
            patch("academy.adapters.ai.problem.transcriber.transcribe_problem_image", return_value="") as ocr,
            patch("academy.adapters.ai.problem.reviewer.generate_problem_review_report",
                  side_effect=synthetic_analysis) as report,
        ):
            with self.assertRaises(CommandError):
                verify_conversion_review(http, tenant, seal)
            publish.assert_not_called()
            login(http, tenant, "ymath-qa-teacher", password)
            receipt = verify_conversion_review(http, tenant, seal)
            self.assertEqual(receipt, {"reviewed_by_model": 2, "acknowledged_job": publish.call_args.args[0].id,
                                       "teacher_edit_reloaded": True})
            ask.side_effect = None
            ask.return_value = {"prompt": "proposal", "choices": [], "answer": "17", "explanation": "check"}
            with self.assertRaisesRegex(CommandError, "incorrect conversion proposal"):
                verify_conversion_review(http, tenant, seal)
            receipt = verify_review_archive(http, tenant, seal)
            self.assertEqual(receipt["report_items"], 2)
            self.assertEqual(receipt["assessment_axes"], 3)
            self.assertEqual(receipt["key_items"], 1)
            self.assertGreaterEqual(receipt["upload_to_review_ms"], 0)
            self.assertTrue(receipt["archive_deleted"])
            report.assert_called_once()
            ocr.assert_not_called()
            self.assertTrue(storage)
            self.assertTrue(all(key.startswith(f"tenants/{tenant.pk}/") for key in storage))

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    def test_staff_progress_follows_student_qr_and_confirmed_withdrawal(self):
        from apps.core.management.commands.verify_development_wrong_notes import setup
        from apps.core.services.weekly_guide_development_scenario import check_attendance_progress
        from apps.core.services.wrong_note_development_scenario import login
        from apps.domains.enrollment.models import Enrollment

        password = "qa-test-student-password"
        tenant = setup("qa-ymath-realuse-wn-1-1-123456789abc", "a" * 64, password)
        enrollment = Enrollment.objects.get(
            tenant=tenant, lecture__title="공통수학2 정규반", student__ps_number="QA-0001",
        )
        enrollment.lecture.sessions.filter(order=1).update(date=timezone.localdate())
        request = requests.Session.request

        def loopback(http, method, url, **kwargs):
            self.assertTrue(url.startswith("http://127.0.0.1:8000/api/v1/"))
            return request(http, method, url.replace("http://127.0.0.1:8000", self.live_server_url), **kwargs)

        with patch.object(requests.Session, "request", loopback), requests.Session() as staff:
            login(staff, tenant, "ymath-qa-teacher", password)
            check_attendance_progress(tenant, password, staff, staff, enrollment)
        call_command("setup_ymath_realuse_scenario", tenant_code=tenant.code, destroy=True, stdout=StringIO())
        self.assertFalse(Tenant.objects.filter(pk=tenant.pk).exists())

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    def test_collect_then_remove_owned_exam_and_homework_reports(self):
        from apps.core.management.commands.verify_development_wrong_notes import setup
        from apps.core.services.wrong_note_development_scenario import api, login, verify_wrong_note_reports
        from apps.domains.enrollment.models import Enrollment
        from apps.domains.exams.models import AnswerKey, Exam, ExamEnrollment, ExamQuestion, Sheet
        from apps.domains.homework.models import HomeworkAssignment
        from apps.domains.homework_results.models import Homework
        from apps.domains.results.models import WrongNoteCollection, WrongNoteReport

        password = "qa-test-student-password"
        tenant = setup("qa-ymath-realuse-wn-1-1-123456789abc", "a" * 64, password)
        enrollment = Enrollment.objects.filter(tenant=tenant).select_related("lecture", "student__user").order_by("pk").first()
        first, second = enrollment.lecture.sessions.order_by("regular_order")

        def material(title):
            exam = Exam.objects.create(tenant=tenant, title=title, segmentation_status="ready")
            sheet = Sheet.objects.create(exam=exam, total_questions=1)
            q = ExamQuestion.objects.create(
                sheet=sheet, number=1, image_key=f"tenants/{tenant.pk}/exams/{exam.pk}/1.png",
            )
            AnswerKey.objects.create(exam=exam, answers={str(q.pk): "1"})
            return exam

        exam = material("Exam")
        exam.sessions.add(first)
        ExamEnrollment.objects.create(exam=exam, enrollment=enrollment)
        homework = Homework.objects.create(tenant=tenant, session=second, title="Exercise", source_exam=material("Book"))
        HomeworkAssignment.objects.create(tenant=tenant, homework=homework, enrollment=enrollment, session=second)
        request = requests.Session.request

        def loopback(http, method, url, **kwargs):
            self.assertTrue(url.startswith("http://127.0.0.1:8000/api/v1/"))
            return request(http, method, url.replace("http://127.0.0.1:8000", self.live_server_url), **kwargs)

        with patch.object(requests.Session, "request", loopback), requests.Session() as staff:
            login(staff, tenant, "ymath-qa-teacher", password)
            scope = {"lecture_id": enrollment.lecture_id, "from_session_order": 1, "to_session_order": 2}
            rows = api(staff, "GET", "results/wrong-notes/range/", params=scope)["sources"]
            materials = {(row["type"], row["id"]): row for row in rows}
            selection = {"sources": [{"type": kind, "id": pk, "numbers": [1]} for kind, pk in materials]}
            verify_wrong_note_reports(staff, tenant, password, scope, materials, enrollment, selection)
            self.assertEqual(len(selection["sources"]), 2)
            self.assertTrue(all(s["report_version"] for s in selection["sources"]))
        self.assertEqual(WrongNoteReport.objects.filter(enrollment=enrollment).count(), 2)
        call_command("setup_ymath_realuse_scenario", tenant_code=tenant.code, destroy=True, stdout=StringIO())
        self.assertFalse(WrongNoteCollection.objects.filter(lecture_id=enrollment.lecture_id).exists())
        self.assertFalse(WrongNoteReport.objects.filter(enrollment_id=enrollment.pk).exists())

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    def test_approved_exam_reads_once_as_student_and_login_is_cleaned(self):
        from apps.core.management.commands.verify_development_wrong_notes import setup
        from apps.core.services.wrong_note_development_scenario import (
            api, expected_answer, login, verify_manual_grades, verify_mixed_review, verify_student_exam,
            verify_roster_and_homework, verify_offline_answers, verify_domain_lists,
            enable_jsw_scenario, require_learning_scenario, verify_learning_reports, verify_custom_hwpx,
        )
        from apps.domains.enrollment.models import Enrollment
        from apps.domains.exams.models import Exam, ExamEnrollment, ExamQuestionProposal

        password = "qa-test-student-password"
        tenant = setup("qa-ymath-realuse-wn-1-1-123456789abc", "a" * 64, password)
        enrollment = Enrollment.objects.filter(tenant=tenant).select_related("lecture", "student__user").order_by("pk").first()
        first, second = enrollment.lecture.sessions.order_by("regular_order")
        exam = Exam.objects.create(tenant=tenant, title="합성 시험", exam_type="regular", grading_mode="choice",
                                   segmentation_status="review_required", choice_question_count=25, max_score=99.99, pass_score=50.5)
        exam.sessions.add(first)
        ExamEnrollment.objects.create(exam=exam, enrollment=enrollment)
        proposals = [ExamQuestionProposal.objects.create(exam=exam, position=n, number=n) for n in range(1, 26)]
        items = [{"id": p.pk, "number": p.number, "answer": expected_answer(p.number)} for p in proposals]
        request = requests.Session.request

        def loopback(http, method, url, **kwargs):
            self.assertTrue(url.startswith("http://127.0.0.1:8000/api/v1/"))
            return request(http, method, url.replace("http://127.0.0.1:8000", self.live_server_url, 1), **kwargs)

        with patch.object(requests.Session, "request", loopback), requests.Session() as staff:
            login(staff, tenant, "ymath-qa-teacher", password)
            with patch("apps.domains.ai.gateway.dispatch_job"):
                api(staff, "POST", f"exams/{exam.pk}/segmentation-review/approve/", json={"items": items})
                verify_mixed_review(staff, exam)
            keys = api(staff, "GET", "exams/answer-keys/", params={"exam": exam.pk})["results"]
            self.assertEqual(len(keys), 1)
            self.assertEqual(len(keys[0]["answers"]), 25)
            with (
                patch("apps.domains.inventory.views.upload_fileobj_to_r2_storage") as upload,
                patch("apps.domains.inventory.services.copy_object_r2_storage") as copy,
                patch("apps.domains.inventory.services.delete_object_r2_storage"),
                patch("apps.domains.inventory.services.compensate_unattached_storage_object") as cleanup,
            ):
                checks = verify_domain_lists(staff, tenant, enrollment)
                upload.assert_called_once()
                copy.assert_called_once()
                cleanup.assert_called_once()
            verify_roster_and_homework(staff, tenant, first, enrollment)
            from apps.domains.homework_results.models import Homework
            from apps.domains.results.models import WrongNotePDF
            from apps.domains.results.services.wrong_note_pdf_worker import handle_wrong_note_pdf_generation_job
            from apps.shared.contracts.ai_job import AIJob

            seal = OpsAuditLog.objects.get(action="development.wrong-note.setup", target_tenant=tenant)
            with patch.dict("os.environ", ACADEMY_RUNTIME_ENV="production"), self.assertRaises(CommandError):
                enable_jsw_scenario(tenant, seal)
            require_learning_scenario(tenant, seal)
            objects = {}

            def consume(model):
                job = AIJob(id=model.job_id, type=model.job_type, tenant_id=model.tenant_id,
                            source_domain=model.source_domain, source_id=model.source_id, payload=model.payload)
                from apps.domains.ai.callbacks import _handle_wrong_note_pdf_result

                result = handle_wrong_note_pdf_generation_job(job)
                _handle_wrong_note_pdf_result(job_id=job.id, source_id=job.source_id,
                                              status=result.status, error=result.error, result_payload=result.result)
                AIJobModel.objects.filter(pk=model.pk).update(status=result.status, completed_at=timezone.now())
                return True

            def save(*, fileobj, key, **kwargs):
                objects[key] = fileobj.read()

            scenario = "apps.core.services.wrong_note_development_scenario."
            views = "apps.domains.results.views."
            with (
                patch(views + "wrong_note_pdf_view.publish_wrong_note_pdf_ai_job", side_effect=consume),
                patch(views + "wrong_note_pdf_status_view.generate_presigned_get_url_storage", return_value="qa-link"),
                patch.object(pdf, "upload_fileobj_to_r2_storage", side_effect=save),
                patch(scenario + "download_custom_hwpx", side_effect=lambda url, key: objects[key]),
                patch(scenario + "require_acks") as confirm,
            ):
                verify_offline_answers(staff, exam, enrollment, on_first_save=lambda: verify_custom_hwpx(
                    staff, tenant, exam, enrollment, seal,
                ))
                confirm.assert_called_once()
                self.assertEqual(WrongNotePDF.objects.get(enrollment=enrollment).status, "DONE")
            peer = Enrollment.objects.filter(tenant=tenant, lecture=enrollment.lecture).exclude(pk=enrollment.pk).get()
            homework = Homework.objects.get(session=first, tenant=tenant, title="합성 배정")
            api(staff, "GET", f"homeworks/{homework.pk}/weekly-omr/", 404)
            api(staff, "GET", f"results/admin/exams/{exam.pk}/review-report/settings/", 404)
            enable_jsw_scenario(tenant, seal)
            with patch("apps.domains.submissions.services.homework_media.upload_fileobj_to_r2") as upload:
                receipt = verify_learning_reports(staff, tenant, password, exam, homework, enrollment, peer)
                upload.assert_called_once()
            self.assertTrue(all(receipt.values()))
            exam.sessions.add(second)
            graded_exam_id = verify_manual_grades(staff, tenant, enrollment, first)
            receipt = verify_student_exam(tenant, password, enrollment.student, exam, first, graded_exam_id, checks)
            self.assertEqual(receipt, {"manual_score": 95, "offline_score": 99.99, "listed": 1,
                                       "pass_score": 50.5, "question_points": "99.99"})

        out = StringIO()
        call_command("setup_ymath_realuse_scenario", tenant_code=tenant.code, destroy=True, stdout=out)
        cleanup = json.loads(out.getvalue().splitlines()[-1])
        # Registration already verified removal of the student's token during the
        # permanent delete. The parent and separate chat owner logins both survive until cleanup.
        self.assertEqual(cleanup["deleted"]["outstanding_tokens"], 5)
        self.assertGreaterEqual(cleanup["deleted"]["activity_audits"], 1)
        self.assertEqual(cleanup["remaining"], {"tenants": 0, "users": 0})
        self.assertEqual(cleanup["residue"], {"outstanding_tokens": 0, "activity_audits": 0})


class WrongNoteQueueAckTests(TestCase):
    def test_retry_transient_evidence_failure_without_acknowledging_a_second_delivery(self):
        module = "apps.core.services.development_qa_queue_ack"
        with patch(f"{module}._record_ack", side_effect=[OperationalError(), None]) as write, \
                patch(f"{module}.close_old_connections"), patch(f"{module}.time.sleep"):
            record_ack({})
        self.assertEqual(write.call_count, 2)
        with patch(f"{module}._record_ack", side_effect=OperationalError()) as write, \
                patch(f"{module}.close_old_connections"), patch(f"{module}.time.sleep"):
            with self.assertRaises(OperationalError):
                record_ack({})
        self.assertEqual(write.call_count, 3)

    def test_only_exact_consumer_success_proves_owned_job_for_cleanup(self):
        release = f"sha-{'1' * 40}-run-123-1"
        tenant = Tenant.objects.create(name="QA", code="qa-ymath-realuse-fe-123-1-abcdef123456")
        seal = OpsAuditLog.objects.create(action="development.qa.setup", target_tenant=tenant, result="success",
                                          payload={"schema": "frontend-development-qa/v1", "owner_sha256": "a" * 64,
                                                   "tenant_code": tenant.code, "tenant_id": tenant.pk})
        job = AIJobModel.objects.create(job_id="wrong-note-pdf-71", tenant_id=str(tenant.pk), status="DONE",
                                        job_type="wrong_note_pdf_generation", completed_at=timezone.now())
        message = {"job_type": job.job_type, "job_id": job.job_id, "tenant_id": str(tenant.pk),
                   "queue_name": QUEUES["TOOLS"], "message_id": str(uuid4()), "receipt_handle": "test-only-handle"}
        env = {"ACADEMY_RUNTIME_ENV": "development", "DJANGO_SETTINGS_MODULE": "apps.api.config.settings.worker",
               "DB_NAME": "academy_api_development", "DB_USER": "academy_api_development_app",
               "ACADEMY_DEVELOPMENT_RELEASE_ID": release, "WORKER_TYPE": "TOOLS"}
        with patch.dict(os.environ, env):
            # The frontend's pre-existing transcription jobs were never subject
            # to the backend paired-review ACK contract, including cleanup-only runs.
            transcription = AIJobModel.objects.create(
                job_id="unrelated-transcription", job_type="problem_studio_transcription",
                tenant_id=str(tenant.pk), status="DONE", completed_at=timezone.now(),
            )
            with patch.dict(os.environ, {"WORKER_TYPE": "CPU"}):
                record_ack({**message, "job_type": transcription.job_type, "job_id": transcription.job_id,
                            "queue_name": QUEUES["CPU"]})
                require_acks(seal, [transcription], wait_seconds=0)
            queue = Mock()
            queue.delete.return_value = False
            self.assertFalse(_delete_with_ack(queue, message, "tools"))
            queue.delete.return_value = True
            for bad in ({"queue_name": QUEUES["CPU"]}, {"message_id": "invalid"}, {"tenant_id": str(tenant.pk + 1)}):
                _delete_with_ack(queue, {**message, **bad}, "tools")
            with patch.dict(os.environ, {"ACADEMY_RUNTIME_ENV": "production"}):
                _delete_with_ack(queue, message, "tools")
            self.assertFalse(OpsAuditLog.objects.filter(action=ACTION).exists())
            with self.assertRaises(PermissionError):
                require_acks(seal, [job], wait_seconds=0)
            for _ in range(2):
                self.assertTrue(_delete_with_ack(queue, message, "tools"))
            require_acks(seal, [job], wait_seconds=0)
            require_acks(seal, [job, transcription], wait_seconds=0)
            scope = Mock(seal=seal)
            running = AIJobModel(job_id=job.job_id, job_type=job.job_type, status="RUNNING")
            with self.assertRaises(PermissionError):
                OwnedQaAI._drain_print_jobs(scope, [running], timeout=0)
            scope._jobs.return_value = [job]
            with patch("apps.core.services.development_qa_ai_cleanup.time.sleep"):
                self.assertEqual(OwnedQaAI._drain_print_jobs(scope, [running]), [job])
            audit = OpsAuditLog.objects.get(action=ACTION)
            self.assertEqual(audit.payload["message_id"], message["message_id"])
            self.assertNotIn("handle", str(audit.payload))
            with patch.dict(os.environ, {"ACADEMY_DEVELOPMENT_RELEASE_ID": f"sha-{'2' * 40}-run-124-1"}):
                with self.assertRaises(PermissionError):
                    require_acks(seal, [job], wait_seconds=0)
