from django.apps import apps
from django.test import TestCase
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.results.models import ExamAttempt, ExamChoicePublication, Result, ResultFact, ResultItem
from apps.domains.results.tests import test_online_assessment_totals as fixtures


BOUNDARIES = [{"min_score": 85.25, "label": "A+"}, {"min_score": 0, "label": "보완"}]
HIDDEN = {"grade_boundaries": [], "items": []}


class ChoiceAnalysisTests(TestCase):
    _submit_online = fixtures.OnlineAssessmentTotalsTests._submit_online

    def setUp(self):
        fixtures.OnlineAssessmentTotalsTests.setUp(self)
        self.exam.answer_visibility = "always"
        self.exam.save(update_fields=["answer_visibility"])
        self._submit_online(answers=["1", "2", "3", "4", "5"], expected_score=100)
        self.lecture_id = self.enrollment.lecture_id
        self.url = f"/api/v1/results/admin/exams/{self.exam.pk}/choice-analysis/"

    def _api(self, *, user=None, body=None, lecture_id=None, expected=200):
        path = self.url
        url = path + f"?lecture_id={lecture_id or self.lecture_id}"
        request = self.factory.get(url) if body is None else self.factory.put(url, body, format="json")
        force_authenticate(request, user=user or self.staff)
        request.tenant = self.tenant
        match = resolve(path)
        response = match.func(request, **match.kwargs)
        self.assertEqual(response.status_code, expected, response.data)
        return response.data

    def _save(self, *, published=True, boundaries=BOUNDARIES, current=None, expected=200, lecture_id=None):
        current = current or self._api(lecture_id=lecture_id)
        body = {"published": published, "expected_version": current["version"]}
        if boundaries is not None:
            body["grade_boundaries"] = boundaries
        return self._api(body=body, expected=expected, lecture_id=lecture_id)

    def _student(self, user=None):
        url = f"/api/v1/student/results/me/exams/{self.exam.pk}/"
        request = self.factory.get(url, HTTP_X_STUDENT_ID=str(self.student.pk))
        request.tenant = self.tenant
        force_authenticate(request, user=user or self.user)
        match = resolve(url)
        response = match.func(request, **match.kwargs)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["choice_analysis"]

    def _peer(self, answers, *, lecture=None, source="omr_scan", status="done", meta=None, legacy=False):
        lecture = lecture or self.session.lecture
        number = type(self.student).objects.count() + 1
        student = type(self.student).objects.create(
            tenant=self.tenant, name=f"학생{number}", ps_number=f"ANL{number}", omr_code=f"{number:08}",
            user=type(self.user).objects.create_user(username=f"analysis-{number}", tenant=self.tenant),
        )
        enrollment = type(self.enrollment).objects.create(
            tenant=self.tenant, lecture=lecture, student=student, status="ACTIVE",
        )
        apps.get_model("exams", "ExamEnrollment").objects.create(exam=self.exam, enrollment=enrollment)
        attempt = None if legacy else ExamAttempt.objects.create(
            exam=self.exam, enrollment=enrollment, attempt_index=1, submission_id=0, status=status, meta=meta,
        )
        result = Result.objects.create(
            target_type="exam", target_id=self.exam.pk, enrollment=enrollment, attempt=attempt,
            total_score=60, max_score=100, submitted_at=timezone.now(),
        )
        for answer, question in zip(answers, self.questions):
            if legacy:
                ResultItem.objects.create(result=result, question=question, answer=answer, source=source, max_score=20)
            else:
                ResultFact.objects.create(
                    target_type="exam", target_id=self.exam.pk, submission_id=0, enrollment=enrollment,
                    attempt=attempt, question_id=question.pk, answer=answer, source=source, max_score=20,
                )
        return result

    def test_staff_raw_denominators_multiple_blank_unknown_and_latest_first_sitting_only(self):
        peer = self._peer(["1,2", "2", ""])
        self._peer([""], legacy=True)
        self._peer(["6"])
        self._peer(["4"], status="grading")
        self._peer(["4"], meta={"status": "NOT_SUBMITTED"})
        self._peer([""], source="excel_import")
        self._peer([""], source="manual_grid")
        self._peer(["5"], source="online_pending")
        ResultFact.objects.create(
            target_type="exam", target_id=self.exam.pk, submission_id=0, enrollment=peer.enrollment,
            attempt=peer.attempt, question_id=self.questions[0].pk, answer="②,3,3", source="omr_scan",
        )
        second = ExamAttempt.objects.create(
            exam=self.exam, enrollment=peer.enrollment, submission_id=0, attempt_index=2, status="done",
            is_representative=False, is_retake=True,
        )
        ResultFact.objects.create(
            target_type="exam", target_id=self.exam.pk, submission_id=0, enrollment=peer.enrollment,
            attempt=second, question_id=self.questions[0].pk, answer="5", source="omr_scan",
        )
        state = self._api()
        self.assertFalse(state["published"])
        self.assertEqual(state["lecture_id"], self.lecture_id)
        self.assertEqual(state["max_score"], 100)
        self.assertEqual(len(state["items"]), 5)
        self.assertEqual(state["items"][0], {
            "question_id": self.questions[0].pk, "question_number": 1, "respondents": 4,
            "marks": [1, 1, 1, 0, 0], "blank": 1, "multiple": 1, "other": 1,
        })
        self.assertEqual(state["items"][1]["marks"], [0, 2, 0, 0, 0])
        self.assertEqual(state["items"][2]["blank"], 1)
        self.assertEqual(state["items"][3]["respondents"], 1)
        self.assertEqual(self._student(), HIDDEN)

    def test_publication_parent_and_revocation_obey_all_visibility_flags_without_writing_scores(self):
        for answer in ("1", "1", "2", "2"):
            self._peer([answer])
        parent = type(self.user).objects.create_user(username="parent", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=parent, role="parent")
        self.student.parent = apps.get_model("parents", "Parent").objects.create(
            tenant=self.tenant, user=parent, name="Parent", phone="01044445555",
        )
        self.student.save(update_fields=["parent"])
        scores = list(Result.objects.order_by("pk").values())
        self._api(user=self.user, expected=403)
        self._api(user=parent, expected=403)
        before = self._api()
        self.assertEqual(self._student(), HIDDEN)
        saved = self._save(current=before)
        self.assertEqual(self._api(), saved)
        self.assertTrue(saved["published"])
        self._save(current=before, published=False, expected=409)
        visible = {"grade_boundaries": BOUNDARIES, "items": [saved["items"][0]]}
        self.assertEqual(self._student(), visible)
        self.assertEqual(self._student(parent), visible)
        for field, hidden, shown in [
            ("student_results_published", False, True), ("answer_visibility", "hidden", "always"),
            ("student_rank_published", False, True), ("student_cohort_size_published", False, True),
        ]:
            with self.subTest(flag=field):
                type(self.exam).objects.filter(pk=self.exam.pk).update(**{field: hidden})
                self.assertEqual(self._student(), HIDDEN)
                self.assertEqual(self._student(parent), HIDDEN)
                type(self.exam).objects.filter(pk=self.exam.pk).update(**{field: shown})
                self.assertEqual(self._student(), visible)
        self._save(published=False, boundaries=None)
        self.assertEqual(self._student(), HIDDEN)
        self.assertEqual(self._api()["grade_boundaries"], BOUNDARIES)
        self.assertEqual(list(Result.objects.order_by("pk").values()), scores)

    def test_minimum_cohort_singleton_and_complement_suppress_entire_question(self):
        self._save(boundaries=[])
        for answer in ("1", "2", "2"):
            self._peer([answer, "2"])
        self.assertEqual(self._student(), HIDDEN)
        self._peer(["3", ""])
        self.assertEqual(self._student(), HIDDEN)
        self._peer(["3", ""])
        visible = self._student()["items"]
        self.assertEqual([item["question_number"] for item in visible], [1, 2])
        self.assertEqual(visible[0]["marks"], [2, 2, 2, 0, 0])
        self.assertEqual(visible[1]["blank"], 2)

    def test_shared_lecture_settings_and_answers_do_not_cross_boundaries(self):
        lecture = type(self.session.lecture).objects.create(
            tenant=self.tenant, title="Second", name="Second", subject="MATH",
        )
        self._api(lecture_id=lecture.pk, expected=404)
        self.exam.sessions.add(type(self.session).objects.create(lecture=lecture, order=1))
        for _ in range(5):
            self._peer(["5"], lecture=lecture)
        shared = self._save(lecture_id=lecture.pk)
        self.assertEqual(shared["items"][0]["marks"], [0, 0, 0, 0, 5])
        self.assertEqual(self._api()["items"][0]["marks"], [1, 0, 0, 0, 0])
        self.assertFalse(self._api()["published"])
        self.assertEqual(self._student(), HIDDEN)
        self._save(current=shared, expected=409)
        other = Tenant.objects.create(code="other-analysis", name="Other")
        foreign = type(lecture).objects.create(tenant=other, title="Other", name="Other", subject="MATH")
        self.exam.sessions.add(type(self.session).objects.create(lecture=foreign, order=1))
        self._api(lecture_id=foreign.pk, expected=404)

    def test_one_unmarked_student_is_not_revealed_by_overlapping_multiple_responses(self):
        for answer in ("1", "1,2", "1,2", "2"):
            self._peer([answer])
        row = self._save(boundaries=[])["items"][0]
        self.assertEqual((row["respondents"], row["marks"], row["multiple"]), (5, [4, 3, 0, 0, 0], 2))
        self.assertEqual(self._student(), HIDDEN)

    def test_lecture_pass_threshold_controls_answer_visibility_and_publication_together(self):
        peer = self._peer(["1"], legacy=True)
        self.student = peer.enrollment.student
        self.user = self.student.user
        TenantMembership.ensure_active(tenant=self.tenant, user=self.user, role="student")
        apps.get_model("enrollment", "SessionEnrollment").objects.create(
            tenant=self.tenant, session=self.session, enrollment=peer.enrollment,
        )
        self._save()
        self.assertEqual(self._student()["grade_boundaries"], BOUNDARIES)
        policy = apps.get_model("exams", "ExamLecturePolicy").objects.create(
            exam=self.exam, lecture_id=self.lecture_id, pass_score=70,
        )
        self.assertEqual(self._student(), HIDDEN)
        policy.pass_score = 50
        policy.save(update_fields=["pass_score"])
        self.assertEqual(self._student()["grade_boundaries"], BOUNDARIES)

    def test_shrinking_maximum_auto_hides_and_withdrawal_preserves_old_boundaries(self):
        saved = self._save()
        self.assertEqual(self._student()["grade_boundaries"], BOUNDARIES)
        self.exam.max_score = 80
        self.exam.save(update_fields=["max_score"])
        self.assertEqual(self._student(), HIDDEN)
        self.assertTrue(self._api()["needs_review"])
        self._save(current=saved, expected=409)
        self._save(expected=400)
        withdrawn = self._save(published=False)
        self.assertFalse(withdrawn["published"])
        self.assertEqual(withdrawn["grade_boundaries"], BOUNDARIES)
        self.assertFalse(self._save(boundaries=[])["needs_review"])

    def test_validation_rejects_invalid_inputs_before_writing(self):
        state = self._api()
        for score, label in [
            ("83", "A"), (True, "A"), (105, "A"), (-1, "A"), (80.123, "A"),
            (0, "A"), (80, "보완"), (80, "<script>"), (80, "★" * 11), (80, ""),
        ]:
            with self.subTest(score=score, label=label):
                self._save(current=state, boundaries=[{"min_score": score, "label": label}, BOUNDARIES[-1]], expected=400)
        self._save(current=state, boundaries=[BOUNDARIES[0]], expected=400)
        self._save(current=state, boundaries=None, expected=400)
        self._save(current=state, published="false", expected=400)
        self.assertFalse(ExamChoicePublication.objects.exists())
