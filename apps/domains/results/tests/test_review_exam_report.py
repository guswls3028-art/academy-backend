from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.models import Program, Tenant, TenantDomain, TenantMembership
from apps.core.services.jsw_academy import TENANT_CODE, TENANT_ID
from apps.core.services.learning_features import learning_features_enabled
from apps.domains.results.models import ExamAttempt, Result, ResultFact, ResultItem, ReviewExamReportProfile


HOST = "qa-results-test.example.test"


class ReviewExamReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(id=TENANT_ID, code=TENANT_CODE, name="QA", is_active=True)
        TenantDomain.objects.create(tenant=cls.tenant, host=HOST, is_primary=False)
        cls.other = Tenant.objects.create(code="qa-report-other", name="QA", is_active=True)
        TenantDomain.objects.create(tenant=cls.other, host="qa-report.example.test", is_primary=False)
        cls.staff = cls.user("qa-r-teacher", "teacher")
        cls.lecture = apps.get_model("lectures", "Lecture").objects.create(tenant=cls.tenant, title="QA lecture", name="QA", subject="QA")
        cls.roster = []
        for i in range(6):
            user = cls.user(f"qa-r-{i}", "student")
            student = apps.get_model("students", "Student").objects.create(
                tenant=cls.tenant, user=user, name=f"QA student {i}", school_type="HIGH",
                high_school="QA school" if i < 3 else f"QA other school {i}", ps_number=f"QR{i}", omr_code=f"{i:08}")
            enrollment = apps.get_model("enrollment", "Enrollment").objects.create(tenant=cls.tenant, lecture=cls.lecture, student=student)
            cls.roster.append(enrollment)
        cls.exams = []
        cls.questions = []
        for n in (1, 2, 3):
            session = apps.get_model("lectures", "Session").objects.create(lecture=cls.lecture, order=n, title=f"QA round {n}")
            exam = apps.get_model("exams", "Exam").objects.create(
                tenant=cls.tenant, title=f"QA exam {n}", exam_type="regular", max_score=100,
                student_results_published=True, student_rank_published=True, student_cohort_size_published=True)
            exam.sessions.add(session)
            sheet = apps.get_model("exams", "Sheet").objects.create(exam=exam, total_questions=2)
            questions = [apps.get_model("exams", "ExamQuestion").objects.create(sheet=sheet, number=x, score=50) for x in (1, 2)]
            cls.exams.append(exam)
            cls.questions.append(questions)
            for i, enrollment in enumerate(cls.roster):
                apps.get_model("exams", "ExamEnrollment").objects.create(exam=exam, enrollment=enrollment)
                answers = (True, i != 0)
                result = Result.objects.create(target_type="exam", target_id=exam.pk, enrollment=enrollment,
                                               total_score=50 * sum(answers), max_score=100, submitted_at=timezone.now())
                for q, correct in zip(questions, answers):
                    ResultItem.objects.create(result=result, question=q, score=50 * correct, max_score=50, is_correct=correct,
                                              answer="synthetic submitted answer", source="manual")

    @classmethod
    def user(cls, name, role):
        user = get_user_model().objects.create_user(username=name, tenant=cls.tenant)
        TenantMembership.ensure_active(user=user, tenant=cls.tenant, role=role)
        return user

    def request(self, user, path, method="get", data=None, host=HOST):
        client = APIClient()
        client.force_authenticate(user=user)
        return getattr(client, method)("/api/v1/results/" + path, data or {}, format="json", secure=True, HTTP_HOST=host)

    def enable(self, index):
        exam = self.exams[index]
        url = f"admin/exams/{exam.pk}/review-report/settings/"
        current = self.request(self.staff, url)
        self.assertEqual(current.status_code, 200, current.content)
        self.assertEqual(current.json()["version"], 0)
        self.assertTrue(all(q["label"] == "" for q in current.json()["questions"]))
        payload = {"version": 0, "enabled": True, "questions": [
            {"id": self.questions[index][0].pk, "label": "독해 | 6월 21번"}, {"id": self.questions[index][1].pk, "label": " 유형 B "}]}
        saved = self.request(self.staff, url, "put", payload)
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(self.request(self.staff, url).json(), saved.json())
        self.assertEqual(self.request(self.staff, url, "put", payload).status_code, 409)
        return url

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="production")
    def test_shared_learning_tools_do_not_grant_exam_report_access(self):
        settings = self.enable(0)
        exam, target = self.exams[0], self.roster[0]
        self.tenant.code = "qa-other-academy"
        self.tenant.save(update_fields=["code"])
        Program.objects.filter(tenant=self.tenant).update(feature_flags={"jsw_academy": True})
        self.assertTrue(learning_features_enabled(self.tenant))
        self.assertEqual(self.request(self.staff, settings).status_code, 404)
        self.assertEqual(self.request(self.staff, settings, "put", {}).status_code, 404)
        staff_path = f"admin/exams/{exam.pk}/review-report/{target.pk}/"
        self.assertEqual(self.request(self.staff, staff_path).status_code, 404)
        mine = f"me/exams/{exam.pk}/review-report/"
        self.assertEqual(self.request(target.student.user, mine).status_code, 404)
        self.assertTrue(ReviewExamReportProfile.objects.get(exam=exam).enabled)

    def test_settings_permission_publication_and_exact_environment(self):
        url = self.enable(0)
        mine = f"me/exams/{self.exams[0].pk}/review-report/"
        user = self.roster[0].student.user
        self.assertEqual(self.request(user, url).status_code, 403)
        self.assertEqual(self.request(self.staff, mine).status_code, 403)
        self.assertEqual(self.request(user, mine + "?enrollment_id=23").status_code, 404)
        self.assertIn(self.request(self.staff, url, host="qa-report.example.test").status_code, (403, 404))
        self.exams[0].student_results_published = False
        self.exams[0].save(update_fields=["student_results_published"])
        self.assertEqual(self.request(user, mine).json(), {"status": "unpublished"})
        self.assertFalse(ReviewExamReportProfile.objects.filter(exam=self.exams[1]).exists())

    def test_same_lecture_published_rounds_and_school_regroup_on_read(self):
        for i in range(3):
            self.enable(i)
        e = self.exams[1]
        target = self.roster[0]
        mine = f"me/exams/{e.pk}/review-report/"
        staff = f"admin/exams/{e.pk}/review-report/{target.pk}/"
        response = self.request(target.student.user, mine)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["status"], "ready", data)
        self.assertEqual(self.request(self.staff, staff).json(), data)
        self.assertEqual([r["round"] for r in data["trends"]], [1, 2])
        self.assertEqual(data["trends"][1]["class"], {"count": 6, "rate": 91.7})
        self.assertEqual(data["trends"][1]["question_count"], 2)
        self.assertEqual(data["trends"][1]["correct"], 1)
        self.assertIsNone(data["trends"][1]["top30"])
        self.assertEqual(data["questions"][0]["source"], "6월 21번")
        self.assertEqual(data["sources"][0], {"question_type": "6월 21번", "attempted": 1, "correct": 1,
                                              "personal_pct": 100.0, "class_wrong_pct": 0.0})
        self.assertEqual(data["percentiles"], {"10": None, "20": None, "30": None, "50": 100.0})
        self.assertEqual(data["leaders"], [100, 100, 100])
        self.assertEqual(data["cumulative_leaders"], [200, 200, 200])
        self.assertEqual(data["questions"][0]["label"], "독해")
        self.assertEqual(data["questions"][1]["school"], {"count": 3, "rate": 33.3})
        self.assertEqual(data["questions"][1]["class"], {"count": 6, "rate": 16.7})
        self.assertEqual(data["types"][0], {"label": " 유형 B ", "correct": 0, "attempted": 1, "cumulative_correct": 0, "cumulative_attempted": 2, "class_wrong_pct": 16.7})
        self.assertNotIn("QA student 1", str(data))
        self.assertNotIn("synthetic submitted answer", str(data))
        solo = self.request(self.roster[3].student.user, mine).json()
        self.assertEqual(solo["trends"][1]["school"], {"count": None, "rate": None})
        result = Result.objects.get(target_id=e.pk, enrollment=target)
        result.total_score = 100
        result.save(update_fields=["total_score"])
        result.items.filter(question=self.questions[1][1]).update(is_correct=True, score=50)
        self.exams[0].student_results_published = False
        self.exams[0].save(update_fields=["student_results_published"])
        e.student_rank_published = False
        e.save(update_fields=["student_rank_published"])
        updated = self.request(target.student.user, mine).json()
        self.assertEqual([(r["round"], r["score"]) for r in updated["trends"]], [(2, 100)])
        self.assertTrue(updated["questions"][1]["correct"])
        self.assertEqual(updated["questions"][1]["class"], {"count": None, "rate": None})
        self.assertFalse(updated["leaders"])
        self.assertTrue(all(row["class_wrong_pct"] is None for row in updated["types"]))
        self.assertFalse(updated["cumulative_leaders"])
        self.assertTrue(all(value is None for value in updated["percentiles"].values()))
        self.assertIsNone(updated["sources"][0]["class_wrong_pct"])
        self.assertEqual(self.request(self.staff, staff).json()["questions"][1]["school"], {"count": 3, "rate": 0.0})

    def test_retake_never_replaces_first_answers_and_missing_marks_remain_unknown(self):
        self.enable(0)
        exam = self.exams[0]
        student = self.roster[0]
        first = ExamAttempt.objects.create(exam=exam, enrollment=student, attempt_index=1, status="done",
                                          is_representative=False, meta={"initial_snapshot": {"total_score": 50, "max_score": 100}})
        retake = ExamAttempt.objects.create(exam=exam, enrollment=student, attempt_index=2, is_retake=True, status="done")
        result = Result.objects.get(target_id=exam.id, enrollment=student)
        result.attempt = retake
        result.total_score = 100
        result.save()
        result.items.update(is_correct=True)
        ResultFact.objects.create(target_type="exam", target_id=exam.id, enrollment=student, attempt=first,
                                  submission_id=171, question_id=self.questions[0][1].id, is_correct=False, source="omr")
        path = f"me/exams/{exam.id}/review-report/"
        report = self.request(student.student.user, path).json()
        self.assertEqual(report["trends"][0]["score"], 50)
        self.assertIsNone(report["trends"][0]["correct"])
        self.assertEqual([q["correct"] for q in report["questions"]], [None, False])
        self.assertEqual(report["types"][0]["attempted"], 1)

        # A later correction may withdraw a mark. Never revive the earlier recorded answer.
        question = self.questions[0][0]
        for source, meta, expected in [
            ("omr_scan", {}, True), ("online_pending", {}, None),
            ("manual_grid", {}, True), ("manual_not_submitted", {}, None),
            ("manual", {"status": "NOT_SUBMITTED"}, None), ("manual", {}, False),
        ]:
            with self.subTest(source=source, meta=meta):
                ResultFact.objects.create(
                    target_type="exam", target_id=exam.id, enrollment=student, attempt=first,
                    submission_id=171, question_id=question.id, is_correct=bool(expected), source=source, meta=meta,
                )
                result = self.request(student.student.user, path).json()
                self.assertEqual([q["correct"] for q in result["questions"]], [expected, False])
                self.assertEqual(result["trends"][0]["correct"], None if expected is None else int(expected))
                self.assertEqual(result["questions"][0]["class"]["count"], 5 if expected is None else 6)
                self.assertEqual(len(result["sources"]), int(expected is not None))
                if expected is None:
                    self.assertIsNone(result["questions"][0]["school"]["rate"])
                self.assertEqual(result["trends"][0]["score"], 50)

    def test_ungraded_snapshot_not_counted_as_a_wrong_answer(self):
        self.enable(0)
        exam, student = self.exams[0], self.roster[0]
        item = ResultItem.objects.get(result__enrollment=student, question=self.questions[0][0])
        item.source, item.is_correct = "manual_not_submitted", False
        item.save()
        path = f"admin/exams/{exam.pk}/review-report/{student.pk}/"
        report = self.request(self.staff, path).json()
        self.assertEqual([q["correct"] for q in report["questions"]], [None, False])
        self.assertIsNone(report["trends"][0]["correct"])
        self.assertEqual(report["questions"][0]["class"], {"count": 5, "rate": 0.0})
        self.assertFalse(report["sources"])

    def test_legacy_staff_report_uses_one_valid_session_roster_until_explicit_assignment(self):
        self.enable(0)
        exam, target = self.exams[0], self.roster[0]
        session = exam.sessions.get()
        assigned = apps.get_model("exams", "ExamEnrollment").objects
        assigned.filter(exam=exam).delete()
        memberships = apps.get_model("enrollment", "SessionEnrollment").objects
        attendance = apps.get_model("attendance", "Attendance").objects
        for i in (1, 2, 3):
            memberships.create(tenant=self.tenant, session=session, enrollment=self.roster[i])
        memberships.create(tenant=self.other, session=session, enrollment=self.roster[4])
        for i in (0, 1, 3):
            attendance.create(tenant=self.tenant, session=session, enrollment=self.roster[i],
                              status="SECESSION" if i == 3 else "PRESENT")
        path = f"admin/exams/{exam.pk}/review-report/{target.pk}/"
        report = self.request(self.staff, path).json()
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["trends"][0]["class"], {"count": 3, "rate": 83.3})
        self.assertEqual(report["questions"][1]["class"], {"count": 3, "rate": 33.3})
        # A former student's session history remains part of the historical report.
        self.roster[2].status = "INACTIVE"
        self.roster[2].save(update_fields=["status"])
        self.assertEqual(self.request(self.staff, path).json()["trends"], report["trends"])
        self.assertFalse(assigned.filter(exam=exam).exists())
        mine = f"me/exams/{exam.pk}/review-report/"
        self.assertEqual(self.request(target.student.user, mine).status_code, 404)
        assigned.create(exam=exam, enrollment=self.roster[1])
        self.assertEqual(self.request(self.staff, path).status_code, 400)
        assigned.create(exam=exam, enrollment=target)
        self.assertIsNone(self.request(self.staff, path).json()["trends"][0]["class"]["rate"])

    def test_nonparticipant_foreign_exam_ambiguous_round_and_complement_privacy(self):
        self.enable(0)
        exam = self.exams[0]
        target = self.roster[0]
        path = f"admin/exams/{exam.id}/review-report/{target.id}/"
        another = apps.get_model("exams", "Exam").objects.create(tenant=self.other, title="QA alien", exam_type="regular")
        self.assertEqual(self.request(self.staff, f"admin/exams/{another.id}/review-report/settings/").status_code, 404)
        Result.objects.filter(target_id=exam.id, enrollment__in=self.roster[4:]).delete()
        data = self.request(self.staff, path).json()
        self.assertEqual(data["trends"][0]["class"]["count"], 4)
        self.assertIsNone(data["trends"][0]["school"]["rate"])
        self.assertIsNone(data["questions"][1]["school"]["rate"])
        second = apps.get_model("lectures", "Session").objects.create(lecture=self.lecture, order=99, title="QA additional")
        exam.sessions.add(second)
        self.assertEqual(self.request(self.staff, path).json(), {"status": "ambiguous_session"})
        apps.get_model("exams", "ExamEnrollment").objects.filter(exam=exam, enrollment=target).delete()
        self.assertEqual(self.request(self.staff, path).status_code, 400)
        self.assertEqual(self.request(target.student.user, f"me/exams/{exam.id}/review-report/").status_code, 404)

    def test_parent_only_sees_published_results_for_selected_linked_child(self):
        self.enable(0)
        exam = self.exams[0]
        url = f"/api/v1/results/me/exams/{exam.pk}/review-report/"
        user = self.user("qa-parent", "parent")
        parent = apps.get_model("parents", "Parent").objects.create(
            tenant=self.tenant, user=user, name="QA parent", phone="01000008000")
        child = self.roster[0].student
        child.parent = parent
        child.save(update_fields=["parent"])
        client = APIClient(HTTP_HOST=HOST)
        client.force_authenticate(user)
        header = {"HTTP_X_STUDENT_ID": str(child.id)}
        self.assertEqual(client.get(url, secure=True).status_code, 403)
        self.assertEqual(client.get(url, secure=True, HTTP_X_STUDENT_ID=str(self.roster[1].student_id)).status_code, 403)
        self.assertEqual(client.get(url, secure=True, **header).json()["student_name"], child.name)
        exam.student_results_published = False
        exam.save(update_fields=["student_results_published"])
        self.assertEqual(client.get(url, secure=True, **header).json(), {"status": "unpublished"})

    def test_top_scores_retain_minimum_cohort_and_publication_boundary(self):
        from apps.domains.results.services.review_exam_report import anonymous_leaders, top_thirty_mean

        scores = [20, 40, 100, 30, 60, 70, 80, 90]
        self.assertEqual(top_thirty_mean(scores, True), 90)
        self.assertEqual(anonymous_leaders(scores, True), [])
        self.assertIsNone(top_thirty_mean(scores, False))
        self.assertIsNone(top_thirty_mean(scores[:6], True))

    def test_round_status_skips_unassigned_and_unpublished_exams_and_shows_missing_score(self):
        for i in range(3):
            self.enable(i)
        target = self.roster[0]
        path = f"me/exams/{self.exams[2].pk}/review-report/"
        Result.objects.filter(target_id=self.exams[1].pk, enrollment=target).delete()
        expected = [{"number": 1, "complete": True}, {"number": 2, "complete": False}, {"number": 3, "complete": True}]
        self.assertEqual(self.request(target.student.user, path).json()["rounds"], expected)
        apps.get_model("exams", "ExamEnrollment").objects.filter(exam=self.exams[1], enrollment=target).delete()
        self.exams[0].student_results_published = False
        self.exams[0].save(update_fields=["student_results_published"])
        self.assertEqual(self.request(target.student.user, path).json()["rounds"], expected[2:])
