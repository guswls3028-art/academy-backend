from io import BytesIO
from zipfile import ZipFile

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from rest_framework.test import APIClient

from apps.core.models import Tenant, TenantDomain, TenantMembership
from apps.domains.results.models import (
    ExamAttempt, ExamQuestionTypeAssignment, QuestionTypeDefinition, Result, ResultFact, ResultItem,
)


HOST = "qa-types.example.test"
BASE = "/api/v1/results/admin/"
TYPES = BASE + "question-types/"


def exam_types(exam):
    return BASE + f"exams/{exam.pk}/question-types/"


def workbook(*rows, header=("과목", "단원", "유형"), extra=False):
    book = Workbook()
    book.active.append(header)
    for row in rows:
        book.active.append(row)
    if extra:
        book.create_sheet()
    output = BytesIO()
    book.save(output)
    return output.getvalue()


class QuestionTypesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(code="qa-types", name="QA")
        cls.other = Tenant.objects.create(code="qa-types-alt", name="QA 2")
        TenantDomain.objects.create(tenant=cls.tenant, host=HOST, is_primary=False)
        TenantDomain.objects.create(tenant=cls.other, host="qa-types-alt.example.test", is_primary=False)
        cls.teacher = cls.actor("teacher")
        cls.lecture, cls.second = [
            apps.get_model("lectures", "Lecture").objects.create(tenant=cls.tenant, title=t, name=t, subject="QA")
            for t in ("QA A", "QA B")
        ]
        cls.sessions = [
            apps.get_model("lectures", "Session").objects.create(lecture=lecture, order=1, title="QA")
            for lecture in (cls.lecture, cls.second)
        ]
        exam_model = apps.get_model("exams", "Exam")
        cls.source = exam_model.objects.create(tenant=cls.tenant, title="QA template", exam_type="template")
        cls.exam, cls.another = [
            exam_model.objects.create(tenant=cls.tenant, title=title, exam_type="regular", template_exam=cls.source)
            for title in ("QA test", "QA different")
        ]
        cls.exam.sessions.add(*cls.sessions)
        cls.another.sessions.add(cls.sessions[0])
        sheet = apps.get_model("exams", "Sheet").objects.create(exam=cls.source, total_questions=4)
        cls.questions = [
            apps.get_model("exams", "ExamQuestion").objects.create(sheet=sheet, number=n, score=25)
            for n in (1, 2, 3, 4)
        ]

    @classmethod
    def actor(cls, name, role=None):
        user = get_user_model().objects.create_user(username="qa-type-" + name, tenant=cls.tenant)
        TenantMembership.ensure_active(user=user, tenant=cls.tenant, role=role or name)
        return user

    def setUp(self):
        self.client = APIClient(HTTP_HOST=HOST)
        self.client.force_authenticate(user=self.teacher)
        self.path = exam_types(self.exam)

    def add_type(self, unit="단원 1", name="서술", subject="국어", status=201):
        response = self.client.post(TYPES, {"unit": unit, "name": name, "subject": subject}, format="json", secure=True)
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def get_json(self, path=TYPES):
        response = self.client.get(path, secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def put(self, ids, *, version=None, status=200):
        response = self.client.put(self.path, {
            "expected_version": version or self.get_json(self.path)["version"],
            "questions": [
                {"question_id": q.pk, "type_id": tid} for q, tid in zip(self.questions, ids)
            ],
        }, format="json", secure=True)
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def upload(self, content, *, version=None, status=200):
        payload = {"file": SimpleUploadedFile("qa.xlsx", content)}
        if version:
            payload["version"] = version
        path = TYPES + ("import/" if version else "preview/")
        response = self.client.post(path, payload, format="multipart", secure=True)
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def test_scoped_catalog_names_optimistic_edit_and_unused_only_delete(self):
        self.assertEqual(self.get_json()["items"], [])
        first = self.add_type(name="  QA  유형  ")
        self.assertEqual(first["items"][0]["name"], "QA 유형")
        self.add_type(name="ｑａ 유형", status=409)
        self.add_type(name="=1+1", status=400)
        self.add_type(unit="", status=400)
        self.add_type(unit="단원 2", name="QA 유형")
        current = self.add_type(subject="영어", name="QA 유형")
        self.assertEqual(len(current["items"]), 3)
        type_id = first["items"][0]["id"]
        detail = TYPES + f"{type_id}/"
        for version, status in ((first["version"], 409), (current["version"], 200)):
            response = self.client.patch(
                detail, {"expected_version": version, "name": "수정"}, format="json", secure=True,
            )
            self.assertEqual(response.status_code, status, response.content)
        self.put([type_id, type_id, None, None])
        used = self.get_json()
        self.assertEqual(next(t["usage_count"] for t in used["items"] if t["id"] == type_id), 2)
        path = detail + "?expected_version="
        self.assertEqual(self.client.delete(path + used["version"], secure=True).status_code, 409)
        self.put([None] * 4)
        version = self.get_json()["version"]
        self.assertEqual(self.client.delete(path + version, secure=True).status_code, 200)
        self.assertEqual(len(self.get_json()["items"]), 2)

    def test_template_preview_import_is_atomic_file_and_tenant_bound(self):
        download = self.client.get(TYPES + "template/", secure=True)
        self.assertEqual(download.status_code, 200)
        book = load_workbook(BytesIO(download.content))
        self.assertEqual(list(book.active.values), [("과목", "단원", "유형")])
        self.add_type()
        xlsx = workbook(("국어", "단원 1", "서술"), ("영어", "A", "문장"), ("영어", "a", "문장"))
        preview = self.upload(xlsx)
        self.assertTrue(preview["can_apply"])
        self.assertEqual([r["status"] for r in preview["rows"]], ["existing", "new", "duplicate"])
        self.assertEqual(len(self.get_json()["items"]), 1)
        version = preview["version"]
        self.upload(workbook(("국어", "단원 1", "다른 파일")), version=version, status=409)
        self.add_type(unit="새 단원")
        self.upload(xlsx, version=version, status=409)
        fresh = self.upload(xlsx)["version"]
        saved = self.upload(xlsx, version=fresh)
        self.assertEqual(saved, self.get_json())
        self.assertEqual(len(saved["items"]), 3)
        self.upload(xlsx, version=fresh, status=409)
        self.assertFalse(self.upload(xlsx)["can_apply"])
        valid = workbook(("길이", "측정"), header=("단원", "유형"))
        self.assertEqual(self.upload(valid)["rows"][0]["subject"], "")

    def test_preserve_math_notation_and_disambiguate_same_named_units(self):
        self.add_type(unit="식", name="x²", subject="수학 I")
        self.add_type(unit="식", name="x²", subject="수학 II")
        rows = self.add_type(unit="식", name="x2", subject="수학 I")["items"]
        self.assertEqual(len(rows), 3)
        self.assertEqual({row["name"] for row in rows}, {"x²", "x2"})

    def test_invalid_and_unsafe_sheet_rejected_without_partial_import(self):
        invalid = workbook(("", "단원", "새 유형"), ("", "", "미입력"), ("", "유형", 22))
        preview = self.upload(invalid)
        self.assertFalse(preview["can_apply"])
        self.assertEqual([r["status"] for r in preview["rows"]], ["new", "invalid", "invalid"])
        self.upload(invalid, version=preview["version"], status=400)
        xlsx = BytesIO(workbook(("A", "B", "C")))
        with ZipFile(xlsx, "a") as archive:
            archive.writestr("xl/vbaProject.bin", b"test")
        for content in (
            b"invalid", b"x" * (2 * 1024 * 1024 + 1), xlsx.getvalue(),
            workbook(("A", "B", "=2+3")), workbook(("A", "B", "C"), extra=True),
            workbook(("A", "B", "C", "D")), workbook(("A", "B", "C"), header=("이름", "나이")),
            workbook(*[("A", "B", f"C{i}") for i in range(501)]),
        ):
            self.upload(content, status=400)
        self.assertFalse(QuestionTypeDefinition.objects.exists())

    def test_effective_question_ids_separate_regular_exams_and_reject_stale_structure(self):
        type_id = self.add_type()["items"][0]["id"]
        initial = self.get_json(self.path)
        self.assertEqual([q["question_id"] for q in initial["questions"]], [q.pk for q in self.questions])
        self.put([type_id], status=400)
        saved = self.put([type_id, None, type_id, None])
        self.assertEqual(self.get_json(self.path), saved)
        self.assertTrue(all(q["type_id"] is None for q in self.get_json(exam_types(self.another))["questions"]))
        self.put([None] * 4, version=initial["version"], status=409)
        own = apps.get_model("exams", "Sheet").objects.create(exam=self.exam, total_questions=1)
        new_question = apps.get_model("exams", "ExamQuestion").objects.create(sheet=own, number=1)
        self.put([None] * 4, version=saved["version"], status=409)
        self.assertEqual(self.get_json(self.path)["questions"], [
            {"question_id": new_question.pk, "question_number": 1, "type_id": None},
        ])
        self.questions = [new_question]
        self.put([type_id])
        self.assertEqual(ExamQuestionTypeAssignment.objects.count(), 1)
        new_question.delete()
        self.assertFalse(ExamQuestionTypeAssignment.objects.exists())

    def test_role_tenant_and_foreign_definition_isolation(self):
        other = QuestionTypeDefinition.objects.create(
            tenant=self.other, subject="foreign", unit="hidden", name="private", identity_key="foreign",
        )
        self.assertEqual(self.get_json()["items"], [])
        self.put([other.pk, None, None, None], status=400)
        self.assertFalse(ExamQuestionTypeAssignment.objects.exists())
        self.assertEqual(self.client.get(exam_types(self.source), secure=True).status_code, 404)
        self.assertEqual(self.client.get(TYPES, HTTP_HOST="qa-types-alt.example.test", secure=True).status_code, 403)
        detail = TYPES + f"{other.pk}/?expected_version=wrong"
        self.assertEqual(self.client.delete(detail, secure=True).status_code, 404)
        for role in ("student", "parent"):
            self.client.force_authenticate(user=self.actor(role))
            for path in (TYPES, TYPES + "template/", self.path, self.path + "report/"):
                self.assertEqual(self.client.get(path, secure=True).status_code, 403)
            self.add_type(status=403)
            self.upload(workbook(("A", "B", "C")), status=403)

    def test_catalog_and_exam_links_leave_no_rows_on_disposable_tenant_cleanup(self):
        tid = self.add_type()["items"][0]["id"]
        self.put([tid] * 4)
        self.assertEqual(ExamQuestionTypeAssignment.objects.count(), 4)
        # Existing Exam.template_exam is PROTECT. Delete derived exams first.
        self.exam.delete()
        self.another.delete()
        self.assertFalse(ExamQuestionTypeAssignment.objects.exists())
        self.assertTrue(QuestionTypeDefinition.objects.filter(pk=tid).exists())
        independent = apps.get_model("exams", "Exam").objects.create(
            tenant=self.tenant, title="QA independent", exam_type="regular",
        )
        independent.sessions.add(self.sessions[0])
        own = apps.get_model("exams", "Sheet").objects.create(exam=independent, total_questions=1)
        self.questions = [apps.get_model("exams", "ExamQuestion").objects.create(sheet=own, number=1)]
        self.path = exam_types(independent)
        self.put([tid])
        self.tenant.delete()
        self.assertFalse(QuestionTypeDefinition.objects.filter(pk=tid).exists())
        self.assertFalse(ExamQuestionTypeAssignment.objects.exists())
        self.assertTrue(Tenant.objects.filter(pk=self.other.pk).exists())

    def learner(self, index, *, lecture=None, explicit=True):
        user = self.actor(f"s{index}", "student")
        student = apps.get_model("students", "Student").objects.create(
            tenant=self.tenant, user=user, name=f"QA student {index}", school_type="HIGH",
            ps_number=f"QAT{index}", omr_code=f"{index:08}",
        )
        enrollment = apps.get_model("enrollment", "Enrollment").objects.create(
            tenant=self.tenant, student=student, lecture=lecture or self.lecture,
        )
        if explicit:
            apps.get_model("exams", "ExamEnrollment").objects.create(exam=self.exam, enrollment=enrollment)
        return enrollment

    def record(self, learner, marks, *, attempt=None):
        result = Result.objects.create(
            target_type="exam", target_id=self.exam.pk, enrollment=learner, attempt=attempt,
            total_score=25 * sum(correct for _, correct in marks), max_score=100, submitted_at=timezone.now(),
        )
        for q, (source, correct) in zip(self.questions, marks):
            ResultItem.objects.create(
                result=result, question=q, source=source, is_correct=correct,
                score=25 * correct, max_score=25, answer="sensitive answer",
            )
        return result

    def report_path(self, enrollment=None, lecture=None):
        path = self.path + f"report/?lecture_id={(lecture or self.lecture).pk}"
        return path + (f"&enrollment_id={enrollment.pk}" if enrollment else "")

    def test_feedback_context_scopes_history_and_manual_explanations(self):
        tid = self.add_type(name="시제")["items"][0]["id"]
        self.put([tid, tid, tid, tid])
        me, peer = self.learner(1), self.learner(2)
        self.record(me, [("manual", False), ("manual", False), ("manual", True), ("manual", False)])
        path = BASE + f"exams/{self.exam.pk}/enrollments/{me.pk}/feedback-context/"
        self.sessions[0].order = 2
        self.sessions[0].regular_order = 2
        self.sessions[0].save()
        previous = apps.get_model("lectures", "Session").objects.create(lecture=self.lecture, order=1, title="QA")
        self.another.sessions.set([previous])
        for learner in (me, peer):
            apps.get_model("exams", "ExamEnrollment").objects.create(exam=self.another, enrollment=learner)
            result = Result.objects.create(target_type="exam", target_id=self.another.pk, enrollment=learner,
                                           total_score=35, max_score=100, submitted_at=timezone.now())
            for q, mark in zip(self.questions, [25, 10, 0, 0]):
                ResultItem.objects.create(result=result, question=q, score=mark, max_score=25, is_correct=mark == 25,
                                          source="online_pending" if q.number == 4 else "manual", answer="private")
        for q, text in zip(self.questions, ["yesterday", "010-0000-0000", "correct", "unapproved"]):
            ExamQuestionTypeAssignment.objects.create(exam=self.another, question=q, definition_id=tid)
            apps.get_model("exams", "QuestionExplanation").objects.create(
                question=q, text=text, source="ai_extracted" if q.number == 4 else "manual",
            )
        response = self.client.get(path, secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response.json(), {
            "history": [{"numbers": [1, 2, 3, 4], "exams": 1, "correct": 1, "partial": 1, "wrong": 1}],
            "references": ["1번 · yesterday"],
        })
        self.another.sessions.add(self.sessions[0])
        self.assertEqual(self.get_json(path)["history"], [])
        self.another.sessions.set([previous])
        apps.get_model("exams", "ExamEnrollment").objects.filter(exam=self.another, enrollment=me).delete()
        self.assertEqual(self.get_json(path)["history"], [])
        other = self.learner(3, explicit=False)
        self.assertEqual(self.client.get(path.replace(f"/{me.pk}/feedback", f"/{other.pk}/feedback"),
                                         secure=True).status_code, 404)
        self.client.force_authenticate(user=self.actor("not_staff", "student"))
        self.assertEqual(self.client.get(path, secure=True).status_code, 403)

    def test_report_counts_graded_items_only_for_this_lecture_and_enrollment(self):
        self.add_type(unit="단원 1")
        types = self.add_type(unit="단원 2")["items"]
        self.put([types[0]["id"], types[1]["id"], types[0]["id"], None])
        me, peer, empty = [self.learner(i) for i in range(3)]
        stranger = self.learner(3, lecture=self.second)
        outsider = self.learner(4, explicit=False)
        self.record(me, [("manual", True), ("online_pending", False), ("manual_grid", False), ("manual", False)])
        self.record(peer, [("excel_import", True), ("omr", False)])
        self.record(stranger, [("online", False)] * 4)
        self.record(outsider, [("online", False)] * 4)
        report = self.get_json(self.report_path(me))
        self.assertEqual(report["unclassified_count"], 1)
        self.assertEqual(len(report["items"]), 2)
        a, b = report["items"]
        self.assertEqual(a["question_numbers"], [1, 3])
        self.assertEqual(a["group"], {"correct": 2, "wrong": 1, "graded": 3, "rate": 66.7})
        self.assertEqual(a["student"], {"correct": 1, "wrong": 1, "graded": 2, "rate": 50.0})
        self.assertEqual(b["student"], {"correct": 0, "wrong": 0, "graded": 0, "rate": None})
        self.assertEqual(b["group"], {"correct": 0, "wrong": 1, "graded": 1, "rate": 0.0})
        self.assertNotIn("sensitive", str(report))
        self.assertNotIn("QA student", str(report))
        self.assertIsNone(self.get_json(self.report_path())["items"][0]["student"])
        self.assertIsNone(self.get_json(self.report_path(empty))["items"][0]["student"]["rate"])
        self.assertEqual(self.get_json(self.report_path(stranger, self.second))["items"][0]["group"]["wrong"], 2)
        for path in (self.report_path(outsider), self.report_path(stranger), self.path + "report/?lecture_id=999999"):
            self.assertEqual(self.client.get(path, secure=True).status_code, 404)
        self.assertEqual(self.client.get(self.path + "report/", secure=True).status_code, 400)
        peer.status = "INACTIVE"
        peer.save(update_fields=["status"])
        self.assertIsNone(self.get_json(self.report_path(me))["items"][1]["group"]["rate"])
        self.assertEqual(self.client.get(self.report_path(peer), secure=True).status_code, 404)

    def test_report_uses_current_first_sitting_facts_not_retakes_or_absences(self):
        tid = self.add_type()["items"][0]["id"]
        self.put([tid] * 4)
        me = self.learner(1)
        first = ExamAttempt.objects.create(
            exam=self.exam, enrollment=me, attempt_index=1, status="done", is_representative=False,
            meta={"initial_snapshot": {"total_score": 25, "max_score": 100}},
        )
        retake = ExamAttempt.objects.create(exam=self.exam, enrollment=me, attempt_index=2, status="done", is_retake=True)
        self.record(me, [("omr_scan", True)] * 4, attempt=retake)
        for q, correct, source in [
            (0, False, "omr_scan"), (0, True, "manual_grid"), (1, False, "online_pending"),
            (2, False, "manual_not_submitted"), (3, False, "manual"),
        ]:
            ResultFact.objects.create(
                target_type="exam", target_id=self.exam.pk, attempt=first, enrollment=me,
                submission_id=19, question_id=self.questions[q].pk, source=source, is_correct=correct,
            )
        for i, (status, meta) in enumerate([
            ("done", {"status": "NOT_SUBMITTED"}), ("grading", {}), ("failed", {}),
        ], 2):
            peer = self.learner(i)
            attempt = ExamAttempt.objects.create(exam=self.exam, enrollment=peer, attempt_index=1, status=status, meta=meta)
            self.record(peer, [("manual_grid", False)] * 4, attempt=attempt)
        report = self.get_json(self.report_path(me))["items"][0]
        self.assertEqual(report["group"], {"correct": 1, "wrong": 1, "graded": 2, "rate": 50.0})
        self.assertEqual(report["group"], report["student"])

    def test_legacy_session_roster_fallback_ends_with_explicit_assignment(self):
        learner = self.learner(1, explicit=False)
        apps.get_model("enrollment", "SessionEnrollment").objects.create(
            tenant=self.tenant, enrollment=learner, session=self.sessions[0],
        )
        self.assertEqual(self.get_json(self.report_path(learner))["unclassified_count"], 4)
        withdrawn = apps.get_model("attendance", "Attendance").objects.create(
            tenant=self.tenant, enrollment=learner, session=self.sessions[0], status="SECESSION",
        )
        self.assertEqual(self.client.get(self.report_path(learner), secure=True).status_code, 404)
        withdrawn.delete()
        self.learner(2)
        self.assertEqual(self.client.get(self.report_path(learner), secure=True).status_code, 404)
