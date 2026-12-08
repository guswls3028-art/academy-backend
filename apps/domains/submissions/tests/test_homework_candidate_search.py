from unittest.mock import patch

from django.db.models.query import QuerySet
from django.test import TestCase
from django.urls import resolve
from rest_framework.test import force_authenticate

from apps.domains.enrollment.test_support import create_enrollment_fixture, create_session_enrollment_fixture
from apps.domains.lectures.test_support import create_lecture_fixture
from apps.domains.submissions.models import Submission
from apps.domains.submissions.tests.test_homework_media_submission import HomeworkMediaFixtureMixin


class HomeworkCandidateSearchTests(HomeworkMediaFixtureMixin, TestCase):
    def search(self, query):
        path = f"/api/v1/submissions/submissions/homework/{self.homework.id}/candidates/"
        request = self.factory.get(path, {"q": query})
        request.tenant = self.tenant
        force_authenticate(request, user=self.teacher)
        match = resolve(path)
        return match.func(request, **match.kwargs)

    def test_search_uses_only_the_session_lecture_enrollment(self):
        other = create_lecture_fixture(tenant=self.tenant, title="Physics", name="Physics")
        enrollment = create_enrollment_fixture(tenant=self.tenant, student=self.student, lecture=other)
        create_session_enrollment_fixture(tenant=self.tenant, session=self.session, enrollment=enrollment)
        response = self.search(self.student.name)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["enrollment_id"] for row in response.data], [self.enrollment.id])
        self.assertFalse(response.data[0]["already_matched"])

    def test_search_reads_only_displayed_matches(self):
        Submission.objects.bulk_create([
            Submission(
                tenant=self.tenant, user=self.student_user, enrollment=self.enrollment,
                target_type=Submission.TargetType.HOMEWORK, target_id=self.homework.id,
                source=Submission.Source.HOMEWORK_IMAGE, status=Submission.Status.DONE,
            )
            for _ in range(180)
        ])
        fetch = QuerySet._fetch_all
        session_enrollment_model = self.session.session_enrollments.model
        for query, expected in [(self.student.name, [self.enrollment.id]), ("unknown", [])]:
            materialized = {Submission: 0, session_enrollment_model: 0}

            def record_rows(qs):
                fresh = qs._result_cache is None
                fetch(qs)
                if fresh and qs.model in materialized:
                    materialized[qs.model] += len(qs._result_cache)

            with self.subTest(query=query), patch.object(QuerySet, "_fetch_all", record_rows):
                response = self.search(query)
                self.assertEqual(response.status_code, 200)
                self.assertEqual([row["enrollment_id"] for row in response.data], expected)
                self.assertTrue(all(row["already_matched"] for row in response.data))
                self.assertEqual(materialized, {Submission: len(expected), session_enrollment_model: 0})
