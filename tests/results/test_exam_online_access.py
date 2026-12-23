from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.exams.models import Exam, ExamEnrollment, ExamOnlineAccess
from apps.domains.results.models import ExamAttempt, Result
from apps.domains.results.tests import test_online_submission_idempotency as fixtures
from apps.domains.submissions.models import Submission
from apps.domains.submissions.services.ai_omr_result_mapper import apply_omr_ai_result


class ExamOnlineAccessTests(TestCase):
    setUp = fixtures.OnlineSubmissionIdempotencyTests.setUp
    answers = fixtures.OnlineSubmissionIdempotencyTests.answers
    submit = fixtures.OnlineSubmissionIdempotencyTests.submit
    add_other_course = fixtures.OnlineSubmissionIdempotencyTests.add_other_course

    def call(self, method="get", path=None, *, user=None, data=None, expected=200, **headers):
        url = path or f"/api/v1/exams/{self.exam.pk}/online-access/"
        request = getattr(self.factory, method)(url, data or {}, format="json", **headers)
        request.tenant = self.tenant
        force_authenticate(request, user=user or self.staff)
        match = resolve(url)
        response = match.func(request, **match.kwargs)
        self.assertEqual(response.status_code, expected, response.data)
        return response.data

    def change(self, rows, allowed, *, expected=200):
        return self.call("put", data={"items": [
            {"enrollment_id": row["enrollment_id"], "online_allowed": allowed, "expected_version": row["version"]}
            for row in rows
        ]}, expected=expected)

    def extra_student(self, number):
        user = type(self.user).objects.create_user(username=f"peer{number}", tenant=self.tenant)
        student = type(self.student).objects.create(
            tenant=self.tenant, user=user, name=f"학생{number}", ps_number=f"extra{number}",
            omr_code=f"{number:08}", school_type="HIGH", high_school="가상고", grade=2,
        )
        enrollment = type(self.enrollment).objects.create(
            tenant=self.tenant, lecture=self.session.lecture, student=student, status="ACTIVE",
        )
        apps.get_model("enrollment", "SessionEnrollment").objects.create(
            tenant=self.tenant, session=self.session, enrollment=enrollment,
        )
        ExamEnrollment.objects.create(exam=self.exam, enrollment=enrollment)
        return enrollment

    def test_bulk_partial_changes_keep_unmodified_students_and_reject_whole_stale_batch(self):
        for number in range(1, 30):
            self.extra_student(number)
        with CaptureQueriesContext(connection) as queries:
            roster = self.call()["items"]
        self.assertLess(len(queries), 15)
        self.assertEqual(len(roster), 30)
        self.assertTrue(all(row["online_allowed"] and row["can_change"] for row in roster))
        self.assertEqual((roster[-1]["school"], roster[-1]["grade"]), ("가상고", 2))
        saved = self.change(roster[1:], False)["items"]
        self.assertEqual(sum(row["online_allowed"] for row in saved), 1)
        self.assertEqual(saved, self.call()["items"])
        self.assertEqual(ExamOnlineAccess.objects.count(), 29)
        self.change([roster[0], roster[-1]], False, expected=409)
        self.assertEqual(saved, self.call()["items"])
        after = self.change([saved[1]], True)["items"]
        self.assertEqual(sum(row["online_allowed"] for row in after), 2)
        self.assertEqual(self.change([roster[0]], False)["items"][1:], after[1:])
        self.change([after[1], after[1]], False, expected=400)

    def test_student_parent_and_both_submission_paths_respect_in_person_restriction(self):
        key = uuid4()
        parent = type(self.user).objects.create_user(username="parent", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=parent, role="parent")
        self.student.parent = apps.get_model("parents", "Parent").objects.create(
            tenant=self.tenant, user=parent, name="Parent", phone="01022223333",
        )
        self.student.save(update_fields=["parent"])
        self.change(self.call()["items"], False)
        path = f"/api/v1/student/exams/{self.exam.pk}/"
        for user in (self.user, parent):
            scope = {"user": user, "HTTP_X_STUDENT_ID": str(self.student.pk)}
            self.call(expected=403, **scope)
            detail = self.call(path=path, **scope)
            self.assertFalse(detail["online_allowed"])
            self.assertNotIn("school", detail)
            self.assertNotIn("student_name", detail)
            self.assertFalse(self.call(path="/api/v1/student/exams/", **scope)["items"][0]["online_allowed"])
            self.assertEqual(self.call(path=path + "questions/", expected=403, **scope)["code"], "exam_in_person_only")
            self.call("post", path + "submit/", data={"answers": self.answers()}, expected=403, **scope)
        for legacy in (False, True):
            response = self.submit(key, legacy=legacy)
            self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(Submission.objects.exists())
        self.assertFalse(ExamAttempt.objects.exists())
        self.change(self.call()["items"], True)
        self.assertTrue(self.call(path=path, user=self.user)["online_allowed"])
        self.assertEqual(self.submit(key).status_code, 201)
        self.assertEqual(ExamAttempt.objects.count(), 1)

    def test_retake_restriction_replays_existing_receipt_and_does_not_consume_an_attempt(self):
        self.exam.allow_retake, self.exam.max_attempts = True, 2
        self.exam.save(update_fields=["allow_retake", "max_attempts"])
        stale = self.call()["items"]
        key = uuid4()
        first = self.submit(key)
        self.assertEqual(first.status_code, 201, first.data)
        self.change(stale, False, expected=409)
        row = self.call()["items"][0]
        self.assertEqual(row["next_attempt"], 2)
        restricted = self.change([row], False)["items"]
        self.assertEqual(first.data, self.submit(key).data)
        self.assertEqual(self.submit(uuid4()).status_code, 403)
        self.assertEqual(ExamAttempt.objects.count(), 1)
        grade = self.call(path="/api/v1/student/grades/", user=self.user)["exams"][0]
        self.assertFalse(grade["online_allowed"])
        self.assertEqual(grade["total_score"], 100)
        self.change(restricted, True)
        self.assertEqual(self.submit(uuid4()).status_code, 201)
        exhausted = self.call()["items"]
        self.assertFalse(exhausted[0]["can_change"])
        self.change(exhausted, False, expected=409)
        self.assertEqual(self.submit(uuid4()).status_code, 409)
        self.assertEqual(ExamAttempt.objects.count(), 2)

    def test_shared_student_reassigned_to_another_lecture_still_restricted_until_ordinary_sitting(self):
        self.exam.allow_retake, self.exam.max_attempts = True, 2
        self.exam.save(update_fields=["allow_retake", "max_attempts"])
        self.add_other_course()
        rows = self.call()["items"]
        self.assertEqual(len(rows), 1)
        self.change(rows, False)
        ExamEnrollment.objects.filter(exam=self.exam, enrollment=self.enrollment).delete()
        self.assertFalse(self.call()["items"][0]["online_allowed"])
        self.assertEqual(self.submit(uuid4()).status_code, 403)
        ExamEnrollment.objects.filter(exam=self.exam).delete()
        self.assertEqual(self.call()["items"], [])
        self.assertEqual(self.change([], False)["items"], [])
        ExamEnrollment.objects.create(exam=self.exam, enrollment=self.enrollment)
        self.assertFalse(self.call()["items"][0]["online_allowed"])
        attempt = ExamAttempt.objects.create(
            exam=self.exam, enrollment=self.enrollment, submission_id=0, attempt_index=1,
            status="done", meta={"status": "NOT_SUBMITTED"},
        )
        self.assertFalse(self.call()["items"][0]["online_allowed"])
        attempt.meta = {"source": "clinic_remediation"}
        attempt.save(update_fields=["meta"])
        self.assertFalse(self.call()["items"][0]["online_allowed"])
        attempt.meta = {"source": "manual_grid"}
        attempt.save(update_fields=["meta"])
        next_row = self.call()["items"][0]
        self.assertEqual(next_row["next_attempt"], 2)
        self.assertTrue(next_row["online_allowed"])
        self.assertEqual(self.submit(uuid4()).status_code, 201)

    def test_other_tenant_template_inactive_invalid_and_unassigned_targets_are_rejected(self):
        other = Tenant.objects.create(code="other-access", name="Other")
        for tenant, kind, active in [(other, "regular", True), (self.tenant, "template", True),
                                     (self.tenant, "regular", False)]:
            exam = Exam.objects.create(tenant=tenant, title="Other", exam_type=kind, is_active=active)
            self.call(path=f"/api/v1/exams/{exam.pk}/online-access/", expected=404)
        row = self.call()["items"][0]
        extra = self.extra_student(1)
        self.change([{**row, "enrollment_id": extra.pk}], False, expected=409)
        self.change([row], "false", expected=400)
        ExamEnrollment.objects.filter(exam=self.exam, enrollment=self.enrollment).delete()
        self.change([row], False, expected=409)
        self.assertFalse(ExamOnlineAccess.objects.exists())

    def test_restore_cannot_override_open_time_or_deadline_or_active_admission(self):
        self.exam.open_at = timezone.now() + timedelta(hours=1)
        self.exam.save(update_fields=["open_at"])
        self.change(self.call()["items"], False)
        self.change(self.call()["items"], True)
        self.assertIn(self.submit(uuid4()).status_code, (404, 409))
        self.exam.open_at = None
        self.exam.close_at = timezone.now() - timedelta(hours=1)
        self.exam.save(update_fields=["open_at", "close_at"])
        self.change(self.call()["items"], False, expected=409)
        self.assertEqual(self.submit(uuid4()).status_code, 409)
        self.exam.close_at = None
        self.exam.save(update_fields=["close_at"])
        stale = self.call()["items"]
        key = uuid4()
        admission = fixtures.create_online_exam_submission(
            request_user=self.user, request_student=self.student, tenant=self.tenant, exam=self.exam,
            enrollment=self.enrollment, answers=self.answers(), client_request_id=key,
        )
        self.change(stale, False, expected=409)
        self.assertFalse(self.call()["items"][0]["can_change"])
        self.assertEqual(self.submit(key).data["submission_id"], admission.pk)
        self.assertEqual(ExamAttempt.objects.count(), 1)

    def test_late_scan_after_online_answer_is_held_for_staff_without_regrading(self):
        self.assert_late_scan_held(change_enrollment=False)

    def test_late_scan_after_reassignment_to_shared_course_still_requires_staff_confirmation(self):
        self.assert_late_scan_held(change_enrollment=True)

    @patch("apps.domains.submissions.serializers.submission.upload_fileobj_to_r2")
    def test_confirmed_overwrite_cannot_replace_online_submission_from_a_different_enrollment(self, upload):
        self.assertEqual(self.submit(uuid4()).status_code, 201)
        self.add_other_course()
        other = ExamEnrollment.objects.filter(exam=self.exam).exclude(enrollment=self.enrollment).get()
        # A more recent local scan cannot hide the cross-enrollment conflict.
        scan = Submission.objects.create(
            tenant=self.tenant, user=self.staff, target_type="exam", target_id=self.exam.pk,
            enrollment_id=other.enrollment_id, source=Submission.Source.OMR_SCAN,
            status=Submission.Status.NEEDS_IDENTIFICATION,
        )
        originals = list(Submission.objects.values())
        root = "/api/v1/submissions/submissions/"
        target = {"enrollment_id": other.enrollment_id}
        for path, body in [
            ("admin/omr-upload/", {
                **target, "target_id": self.exam.pk,
                "file": SimpleUploadedFile("scan.png", b"\x89PNG\r\n\x1a\nmark", content_type="image/png"),
            }),
            (f"exams/{self.exam.pk}/omr/", {**target, "file_key": f"tenants/{self.tenant.pk}/late.png"}),
            (f"{scan.pk}/manual-edit/", {"identifier": target}),
            (f"{scan.pk}/manual-edit/", {"answers": []}),
            (f"{scan.pk}/accept-from-duplicates/", {}),
        ]:
            with self.subTest(path=path):
                request = self.factory.post(
                    root + path + "?allow_duplicate=1", body, format="multipart" if "file" in body else "json",
                )
                request.tenant = self.tenant
                force_authenticate(request, user=self.staff)
                match = resolve(root + path)
                response = match.func(request, **match.kwargs)
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data["code"], "ONLINE_OTHER_ENROLLMENT")
                self.assertIn("다른 수강", response.data["detail"])
                self.assertNotIn("conflict_file_key", response.data)
        upload.assert_not_called()
        self.assertEqual(list(Submission.objects.values()), originals)
        self.assertEqual(ExamAttempt.objects.count(), 1)

    def assert_late_scan_held(self, *, change_enrollment):
        self.student.omr_code = "12345678"
        self.student.save(update_fields=["omr_code"])
        first = self.submit(uuid4())
        self.assertEqual(first.status_code, 201, first.data)
        original = Result.objects.values().get()
        if change_enrollment:
            self.add_other_course()
            ExamEnrollment.objects.filter(exam=self.exam, enrollment=self.enrollment).delete()
        scan = Submission.objects.create(
            tenant=self.tenant, user=self.staff, target_type="exam", target_id=self.exam.pk,
            source=Submission.Source.OMR_SCAN, status=Submission.Status.DISPATCHED,
        )
        apply_omr_ai_result({
            "submission_id": scan.id, "tenant_id": self.tenant.id,
            "status": "DONE", "version": "v15", "aligned": True,
            "identifier": {"status": "ok", "identifier": "12345678"},
            "answers": [{"question_id": number, "detected": ["1"], "status": "ok",
                         "marking": "single", "confidence": 0.99} for number in range(1, 6)],
        })
        scan.refresh_from_db()
        self.assertEqual(scan.status, Submission.Status.NEEDS_IDENTIFICATION)
        self.assertTrue(scan.meta["manual_review"]["required"])
        self.assertIn("DUPLICATE_ENROLLMENT", scan.meta["manual_review"]["reasons"])
        self.assertEqual(scan.meta["duplicate_conflict"]["conflict_submission_id"], first.data["submission_id"])
        self.assertEqual(Result.objects.values().get(), original)
        self.assertEqual(ExamAttempt.objects.count(), 1)
