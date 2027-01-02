"""Staff attestation is per attempt. It must not change grading or infer history."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import TenantMembership
from apps.domains.results.models import ExamAttempt, Result, ScoreEditDraft
from apps.domains.results.serializers.exam_attempt import ExamAttemptSerializer
from tests.clinic_fixtures import ClinicTestMixin


class SittingFixture(ClinicTestMixin):
    def setUp(self):
        self.factory = APIRequestFactory()
        data = self.setup_full_tenant("sitting", student_count=1)
        self.tenant = data["tenant"]
        self.enrollment = data["enrollments"][0]
        self.staff = get_user_model().objects.create_user(username="sitting-teacher", tenant=self.tenant, is_staff=True)
        TenantMembership.ensure_active(tenant=self.tenant, user=self.staff, role="teacher")
        self.regular = data["lec_session"]
        self.extra = type(self.regular).objects.create(
            lecture=self.regular.lecture, order=2, title="Extra", session_type="SUPPLEMENT",
        )
        self.exam = self.regular.exams.model.objects.create(
            tenant=self.tenant, title="Shared", exam_type="regular", is_active=True, pass_score=60, max_score=100,
        )
        self.exam.sessions.add(self.regular, self.extra)
        for session in (self.regular, self.extra):
            apps.get_model("enrollment", "SessionEnrollment").objects.get_or_create(
                tenant=self.tenant, session=session, enrollment=self.enrollment,
            )
        apps.get_model("exams", "ExamEnrollment").objects.create(exam=self.exam, enrollment=self.enrollment)
        self.first = self.attempt(1)
        self.result = Result.objects.create(
            target_type="exam", target_id=self.exam.pk, enrollment=self.enrollment,
            attempt_id=self.first.pk, total_score=88, max_score=100,
        )

    def attempt(self, index):
        return ExamAttempt.objects.create(
            exam=self.exam, enrollment=self.enrollment, attempt_index=index, is_retake=index > 1,
            is_representative=index == 1, submission_id=0, status="done", meta={"total_score": 88},
        )

    def request(self, method, url, payload, *, user=None, tenant=None, **headers):
        path = url if url.startswith("/api/v1/") else "/api/v1/results/admin/" + url
        match = resolve(path)
        req = getattr(self.factory, method)(path, payload, format="json", **headers)
        req.tenant = tenant or self.tenant
        force_authenticate(req, user=user or self.staff)
        return match.func(req, **match.kwargs)

    def history(self):
        response = self.request("get", "attempt-history/", {
            "exam_id": self.exam.pk, "enrollment_id": self.enrollment.pk,
        })
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["attempts"]

    def confirm(self, attempt, ids, revision, **kwargs):
        path = f"exams/{self.exam.pk}/enrollments/{self.enrollment.pk}/attempts/{attempt.pk}/sitting/"
        return self.request("post", path, {"session_ids": ids, "revision": revision, "confirmed": True}, **kwargs)


class ExamSittingTests(SittingFixture, TestCase):
    def test_shared_exam_two_sittings_survive_relink_regrade_and_representative_change(self):
        retake = self.attempt(2)
        with CaptureQueriesContext(connection) as queries:
            first, second = self.history()
        self.assertFalse(any(q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for q in queries))
        self.assertEqual(first["sitting"]["kind"], "unconfirmed")
        self.assertEqual(first["sitting"]["sessions"], [])
        self.assertEqual(first["attempt_id"], self.first.pk)
        self.assertEqual(second["attempt_id"], retake.pk)
        self.assertEqual([first["source"], second["source"]], ["grade", "grade"])
        original_result = Result.objects.values().get(pk=self.result.pk)
        before = list(ExamAttempt.objects.order_by("pk").values("pk", "meta", "updated_at", "is_representative"))
        one = self.confirm(self.first, [self.regular.pk], first["sitting"]["revision"])
        self.assertEqual(one.status_code, 200, one.data)
        self.assertEqual(one.data["sitting"]["kind"], "single")
        both = self.confirm(retake, [self.extra.pk, self.regular.pk], second["sitting"]["revision"])
        self.assertEqual(both.status_code, 200, both.data)
        self.assertEqual(both.data["sitting"]["kind"], "joint")
        self.assertEqual(Result.objects.values().get(pk=self.result.pk), original_result)
        self.assertEqual(before, list(ExamAttempt.objects.order_by("pk").values("pk", "meta", "updated_at", "is_representative")))
        self.exam.sessions.set([self.extra])
        self.extra.title = "Changed"
        self.extra.save(update_fields=["title"])
        ExamAttempt.objects.filter(pk=self.first.pk).update(is_representative=False, meta={"total_score": 60})
        ExamAttempt.objects.filter(pk=retake.pk).update(is_representative=True)
        Result.objects.filter(pk=self.result.pk).update(attempt_id=retake.pk)
        latest = self.history()
        self.assertEqual([row["sitting"] for row in latest], [one.data["sitting"], both.data["sitting"]])
        self.assertEqual(latest[1]["sitting"]["sessions"][1]["title"], "Extra")
        self.assertEqual(ExamAttempt.objects.filter(is_representative=True).get().pk, retake.pk)

    def test_retry_conflict_and_private_audit(self):
        version = self.history()[0]["sitting"]["revision"]
        ids = [self.extra.pk, self.regular.pk]
        saved = self.confirm(self.first, ids, version)
        self.assertEqual(saved.status_code, 200)
        self.first.refresh_from_db()
        record = self.first.sitting_record
        self.assertEqual(record["confirmed_by"], self.staff.pk)
        self.assertTrue(record["confirmed_at"])
        self.assertNotIn("sitting_record", ExamAttemptSerializer(self.first).data)
        self.assertNotIn("confirmed_by", str(self.history()))
        self.assertNotIn("confirmed_at", str(saved.data))
        self.assertEqual(self.confirm(self.first, ids[::-1], version).data, saved.data)
        self.assertEqual(self.confirm(self.first, ids[:1], version).status_code, 409)
        self.first.refresh_from_db()
        self.assertEqual(self.first.sitting_record, record)

    def test_legacy_and_incomplete_attempts_never_get_marked(self):
        version = self.history()[0]["sitting"]["revision"]
        for changes in (
            {"status": "grading"}, {"status": "pending"}, {"status": "failed"},
            {"meta": {}}, {"meta": {"status": "NOT_SUBMITTED", "total_score": 0}},
            {"meta": {"awaiting_omr_objective": {}, "total_score": 50}},
            {"sitting_record": None},
        ):
            with self.subTest(changes=changes):
                fields = {"status": "done", "meta": {"total_score": 88}, **changes}
                ExamAttempt.objects.filter(pk=self.first.pk).update(**fields)
                self.assertNotIn("sitting", self.history()[0])
                self.assertEqual(self.confirm(self.first, [self.regular.pk], version).status_code, 409)
        self.assertTrue(ExamAttempt.objects.filter(sitting_record__isnull=True).exists())
        Result.objects.filter(pk=self.result.pk).update(attempt_id=None)
        self.first.delete()
        legacy = self.history()[0]
        self.assertNotIn("attempt_id", legacy)
        self.assertNotIn("sitting", legacy)
        self.assertEqual(legacy["score"], 88)

    def test_dirty_editor_changed_roster_and_wrong_attempt_reject_stale_confirmation(self):
        version = self.history()[0]["sitting"]["revision"]
        ids = [self.regular.pk]
        retake = self.attempt(2)
        self.assertEqual(self.confirm(retake, ids, version).status_code, 409)
        draft = ScoreEditDraft.objects.create(
            session=self.extra, tenant=self.tenant, editor_user=self.staff,
            payload={"client_id": "editing", "changes": [{"score": 10}]},
        )
        response = self.confirm(self.first, ids, version)
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["code"], "SCORE_EDIT_LOCKED")
        draft.delete()
        self.regular.title = "Renamed"
        self.regular.save(update_fields=["title"])
        self.assertEqual(self.confirm(self.first, ids, version).status_code, 409)
        version = self.history()[0]["sitting"]["revision"]
        apps.get_model("attendance", "Attendance").objects.update_or_create(
            session=self.regular, tenant=self.tenant, enrollment=self.enrollment, defaults={"status": "ABSENT"},
        )
        self.assertEqual(self.confirm(self.first, ids, version).status_code, 409)
        remaining = self.history()[0]["sitting"]
        self.assertEqual([s["id"] for s in remaining["choices"]], [self.extra.pk])
        self.assertEqual(remaining["kind"], "unconfirmed")
        self.assertEqual(self.confirm(self.first, ids, remaining["revision"]).status_code, 409)
        self.enrollment.status = "INACTIVE"
        self.enrollment.save(update_fields=["status"])
        self.assertIsNone(self.history()[0]["sitting"]["revision"])
        self.assertEqual(self.confirm(self.first, [self.extra.pk], remaining["revision"]).status_code, 409)
        self.assertFalse(ExamAttempt.objects.exclude(sitting_record={}).exists())

    def test_later_roster_and_exam_assignment_never_qualify_an_earlier_sitting(self):
        new = type(self.regular).objects.create(lecture=self.regular.lecture, order=3, title="Later")
        self.exam.sessions.add(new)
        roster = apps.get_model("enrollment", "SessionEnrollment")
        addition = roster.objects.create(
            session=new, tenant=self.tenant, enrollment=self.enrollment,
        )
        tomorrow = self.first.created_at + timedelta(days=1)
        roster.objects.filter(pk=addition.pk).update(created_at=tomorrow)
        self.assertNotIn(new.pk, [s["id"] for s in self.history()[0]["sitting"]["choices"]])
        target = apps.get_model("exams", "ExamEnrollment")
        target.objects.filter(exam=self.exam).update(created_at=tomorrow)
        retake = self.attempt(2)
        ExamAttempt.objects.filter(pk=retake.pk).update(created_at=tomorrow + timedelta(days=1))
        earlier, later = self.history()
        self.assertEqual(earlier["sitting"]["choices"], [])
        self.assertIn(new.pk, [s["id"] for s in later["sitting"]["choices"]])

    def test_only_verified_staff_exact_scope_and_explicit_selection(self):
        version = self.history()[0]["sitting"]["revision"]
        other = self.setup_full_tenant("elsewhere", student_count=1)
        ids = [self.regular.pk]
        student = self.enrollment.student.user
        self.assertEqual(self.confirm(self.first, ids, version, user=student).status_code, 403)
        self.assertEqual(self.confirm(self.first, ids, version, tenant=other["tenant"]).status_code, 403)
        self.assertEqual(self.confirm(self.first, [other["lec_session"].pk], version).status_code, 409)
        path = f"exams/{self.exam.pk}/enrollments/{self.enrollment.pk}/attempts/{self.first.pk}/sitting/"
        valid = {"confirmed": True, "revision": version, "session_ids": ids}
        wrong = path.replace(f"enrollments/{self.enrollment.pk}", f"enrollments/{other['enrollments'][0].pk}")
        self.assertEqual(self.request("post", wrong, valid).status_code, 404)
        for invalid in (None, [], ["1"], [True], ids * 2, [0], [-1], [2**63]):
            self.assertEqual(self.confirm(self.first, invalid, version).status_code, 400)
        for invalid in ({"confirmed": False}, {"confirmed": 1}, {"revision": "x"}, {"confirmed_by": 5}):
            self.assertEqual(self.request("post", path, {**valid, **invalid}).status_code, 400)
        self.first.refresh_from_db()
        self.assertEqual(self.first.sitting_record, {})

    def test_omr_attribution_boundary_prevents_stale_claim_and_disclosure(self):
        version = self.history()[0]["sitting"]["revision"]
        ids = [self.regular.pk]
        rows = ExamAttempt.objects.filter(pk=self.first.pk)
        rows.update(current_fact_after_id=12)
        self.assertEqual(self.confirm(self.first, ids, version).status_code, 409)
        current = self.history()[0]["sitting"]["revision"]
        self.assertEqual(self.confirm(self.first, ids, current).status_code, 200)
        rows.update(current_fact_after_id=14)
        self.assertNotIn("sitting", self.history()[0])
        self.assertEqual(self.confirm(self.first, ids, current).status_code, 409)
        self.assertEqual(rows.get().sitting_record["identity"]["fact_boundary"], 12)

    def test_history_cost_does_not_grow_per_retake(self):
        self.history()
        with CaptureQueriesContext(connection) as before:
            self.history()
        for index in range(2, 12):
            self.attempt(index)
        with CaptureQueriesContext(connection) as after:
            self.assertEqual(len(self.history()), 11)
        self.assertEqual(len(after), len(before))

    def test_mixed_88_stays_unclassified_before_and_after_joint_confirmation(self):
        def counts():
            response = self.request("get", "student-performance/", {"days": "all", "source": "academy"})
            self.assertEqual(response.status_code, 200, response.data)
            return response.data["summary"]["session_type_result_count"]

        expected = {"all": 1, "REGULAR": 0, "SUPPLEMENT": 0, "UNCLASSIFIED": 1}
        self.assertEqual(counts(), expected)
        v = self.history()[0]["sitting"]["revision"]
        self.assertEqual(self.confirm(self.first, [self.regular.pk, self.extra.pk], v).status_code, 200)
        self.assertEqual(counts(), expected)
        self.assertEqual(self.history()[0]["score"], 88)

    def test_manual_zero_and_clinic_retake_have_independent_real_writers(self):
        self.result.delete()
        self.first.delete()
        ScoreEditDraft.objects.create(
            session=self.regular, tenant=self.tenant, editor_user=self.staff,
            payload={"client_id": "score-tab", "changes": []},
        )
        response = self.request(
            "patch", f"exams/{self.exam.pk}/enrollments/{self.enrollment.pk}/score/",
            {"score": 0, "max_score": 100}, HTTP_X_SCORE_EDITOR_CLIENT="score-tab",
            HTTP_X_SCORE_SESSION_ID=str(self.regular.pk),
        )
        self.assertEqual(response.status_code, 200, response.data)
        first = ExamAttempt.objects.get()
        row = self.history()[0]
        self.assertEqual(row["score"], 0)
        initial = self.confirm(first, [self.regular.pk], row["sitting"]["revision"])
        self.assertEqual(initial.status_code, 200, initial.data)
        link = apps.get_model("progress", "ClinicLink").objects.get(
            enrollment=self.enrollment, session=self.regular, source_type="exam", source_id=self.exam.pk,
        )
        submitted = self.request(
            "post", f"/api/v1/progress/clinic-links/{link.pk}/submit-retake/", {"score": 45, "pass_score": 60},
        )
        self.assertIn(submitted.status_code, (200, 201), submitted.data)
        retake = ExamAttempt.objects.get(clinic_link=link)
        second = self.history()[1]
        self.assertEqual(second["source"], "clinic")
        self.assertEqual(second["sitting"]["kind"], "unconfirmed")
        saved = self.confirm(retake, [self.extra.pk], second["sitting"]["revision"])
        self.assertEqual(saved.status_code, 200)
        self.assertEqual([r["sitting"] for r in self.history()], [initial.data["sitting"], saved.data["sitting"]])
        self.assertEqual(Result.objects.get().attempt_id, first.pk)
        link.refresh_from_db()
        self.assertIsNone(link.resolved_at)

        # ClinicLink is nullable. Its removal must not rewrite how this score was earned.
        grade_before = Result.objects.values().get()
        rows_before = self.history()
        self.assertEqual([(a["source"], a["score"]) for a in rows_before], [("grade", 0), ("clinic", 45)])
        link.delete()
        retake.refresh_from_db()
        self.assertIsNone(retake.clinic_link_id)
        self.assertEqual(retake.meta["source"], "clinic_remediation")
        self.assertEqual(self.history(), rows_before)
        self.assertEqual(Result.objects.values().get(), grade_before)


@skipUnless(connection.vendor == "postgresql", "Row locks require PostgreSQL")
class ConcurrentExamSittingTests(SittingFixture, TransactionTestCase):
    def test_sitting_race_only_one_of_two_conflicting_choices_is_saved(self):
        version = self.history()[0]["sitting"]["revision"]
        start = Barrier(2)

        def save(session_id):
            try:
                start.wait(timeout=15)
                response = self.confirm(self.first, [session_id], version)
                return response.status_code, session_id
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = dict(pool.map(save, [self.regular.pk, self.extra.pk]))
        self.assertEqual(set(outcomes), {200, 409})
        self.assertEqual(self.history()[0]["sitting"]["sessions"][0]["id"], outcomes[200])
