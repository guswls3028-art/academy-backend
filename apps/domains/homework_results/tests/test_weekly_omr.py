import uuid
from datetime import datetime, timezone
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.homework_results.models import Homework, WeeklyOmrResponse
from apps.domains.homework_results.views.weekly_omr import StaffWeeklyOmr, StudentWeeklyOmrDays, StudentWeeklyOmrSubmit
from apps.support.submissions.dependencies import homework_submission_revisions


@patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
class WeeklyOmrTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(code="jeongseongwon-lab", name="QA", is_active=True)
        user_model = get_user_model()
        cls.staff = user_model.objects.create_user(username="qa-omr-staff", tenant=cls.tenant, is_staff=True)
        cls.user = user_model.objects.create_user(username="qa-omr-student", tenant=cls.tenant)
        TenantMembership.ensure_active(tenant=cls.tenant, user=cls.staff, role="admin")
        TenantMembership.ensure_active(tenant=cls.tenant, user=cls.user, role="student")
        cls.student = apps.get_model("students", "Student").objects.create(
            tenant=cls.tenant, user=cls.user, name="QA", ps_number="QA01", omr_code="00000001",
        )
        lecture = apps.get_model("lectures", "Lecture").objects.create(tenant=cls.tenant, title="QA", name="QA", subject="ENG")
        cls.session = apps.get_model("lectures", "Session").objects.create(lecture=lecture, order=1, title="QA Week")
        cls.enrollment = apps.get_model("enrollment", "Enrollment").objects.create(tenant=cls.tenant, student=cls.student, lecture=lecture)
        cls.homework = Homework.objects.create(tenant=cls.tenant, session=cls.session, title="QA DAY 2")
        apps.get_model("homework", "HomeworkAssignment").objects.create(
            tenant=cls.tenant, homework=cls.homework, session=cls.session, enrollment=cls.enrollment,
        )

    def call(self, view, method, *, user=None, data=None, tenant=None, **kwargs):
        request = getattr(APIRequestFactory(), method)("/", data=data, format="json")
        request.tenant = tenant or self.tenant
        force_authenticate(request, user=user or self.staff)
        return view.as_view()(request, **kwargs)

    def config(self, **changes):
        values = dict(week=1, day=2, first_number=6, answer_key="123", threshold=80, online=True, revision=None)
        values.update(changes)
        return self.call(StaffWeeklyOmr, "put", data=values, homework_id=self.homework.pk)

    def submit(self, revision, **changes):
        values = dict(revision=revision, enrollment_id=self.enrollment.id)
        values.update(changes)
        return self.call(StudentWeeklyOmrSubmit, "post", data=values, user=self.user, homework_id=self.homework.pk)

    def test_manual_submit_reload_regrade_and_collision(self):
        state = self.config()
        self.assertEqual(state.status_code, 200, state.data)
        rev = state.data["day"]["revision"]
        self.assertEqual(self.submit(rev, choices="12").status_code, 400)
        self.assertEqual(self.submit(rev, choices="128").status_code, 400)
        self.assertFalse(WeeklyOmrResponse.objects.exists())
        result = self.submit(rev, choices="125")
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data["correct"], 2)
        self.assertFalse(result.data["achieved"])
        revisions = homework_submission_revisions(tenant=self.tenant, homework_ids=[self.homework.pk], enrollment_ids=[self.enrollment.pk])
        self.assertIn((self.enrollment.pk, self.homework.pk), revisions)
        self.assertEqual(self.submit(rev, choices="125").status_code, 200)
        self.assertEqual(self.submit(rev, choices="123").status_code, 409)
        self.assertEqual(self.config(revision=rev, answer_key="12").status_code, 409)
        changed = self.config(revision=rev, answer_key="125")
        self.assertEqual(changed.data["distribution"], [[1,0,0,0,0],[0,1,0,0,0],[0,0,0,0,1]])
        self.assertEqual(self.config(revision=rev, answer_key="111").status_code, 409)
        student_row = self.call(StudentWeeklyOmrDays, "get", user=self.user).data[0]
        self.assertTrue(student_row["response"]["achieved"])
        self.assertEqual(student_row["response"]["correct"], 3)
        self.assertNotIn("answer_key", student_row)
        self.assertEqual((student_row["class_submitted"], student_row["class_assigned"]), (1, 1))
        second = self.submit(changed.data["day"]["revision"], choices="111", previous_revision=result.data["revision"])
        self.assertEqual(second.status_code, 201, second.data)
        self.assertEqual(second.data["attempt"], 2)
        self.assertEqual(WeeklyOmrResponse.objects.filter(attempt=1).get().choices, "125")
        stats = self.call(StaffWeeklyOmr, "get", homework_id=self.homework.pk).data
        self.assertEqual(stats["distribution"], [[1,0,0,0,0]] * 3)
        self.assertEqual(len(stats["rows"]), 1)

    def test_photo_review_ownership_and_regrade(self):
        rev = self.config().data["day"]["revision"]
        self.assertEqual(self.submit(rev, photo_id=999).status_code, 400)
        media_url = f"/api/v1/submissions/submissions/homework/{self.homework.pk}/media/"
        upload = APIRequestFactory().post(media_url, {
            "file": SimpleUploadedFile("qa-omr.jpg", bytes.fromhex("ffd8ffe0") + b"QA", content_type="image/jpeg"),
            "enrollment_id": self.enrollment.pk, "position": 0, "client_file_id": uuid.uuid4(), "upload_batch_id": uuid.uuid4(),
        }, format="multipart")
        upload.tenant = self.tenant
        force_authenticate(upload, user=self.user)
        with patch("apps.domains.submissions.services.homework_media.upload_fileobj_to_r2") as storage:
            route = resolve(media_url)
            saved = route.func(upload, **route.kwargs)
            self.assertEqual(saved.status_code, 201, saved.data)
            storage.assert_called_once()
        photo_id = int(saved.data["id"])
        response = self.submit(rev, photo_id=photo_id)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(response.data["correct"])
        remove_url = f"{media_url}{photo_id}/"
        remove = APIRequestFactory().delete(remove_url, {"enrollment_id": self.enrollment.pk}, format="json")
        remove.tenant = self.tenant
        force_authenticate(remove, user=self.user)
        route = resolve(remove_url)
        deleted = route.func(remove, **route.kwargs)
        self.assertEqual(deleted.status_code, 409, deleted.data)
        update = dict(enrollment_id=self.enrollment.id, choices="123", revision=response.data["revision"], day_revision=rev)
        confirmed = self.call(StaffWeeklyOmr, "patch", data=update, homework_id=self.homework.id)
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(confirmed.data["rows"][0]["response"]["correct"], 3)
        self.assertEqual(self.call(StaffWeeklyOmr, "patch", data=update, homework_id=self.homework.id).status_code, 409)
        self.assertEqual(self.submit(rev, photo_id=photo_id).status_code, 200)

    def test_closed_day_and_access_boundaries(self):
        data = self.config(online=False).data["day"]
        self.assertEqual(self.submit(data["revision"], choices="123").status_code, 409)
        self.assertEqual(self.submit(data["revision"], enrollment_id=999, choices="123").status_code, 404)
        self.assertEqual(self.call(StaffWeeklyOmr, "get", user=self.user, homework_id=self.homework.pk).status_code, 403)
        self.assertEqual(self.call(StudentWeeklyOmrDays, "get", user=self.staff).status_code, 403)
        with patch.dict("os.environ", ACADEMY_RUNTIME_ENV="production"):
            self.assertEqual(self.call(StaffWeeklyOmr, "get", homework_id=self.homework.id).status_code, 404)
        self.tenant.code = "different-tenant"
        self.assertEqual(self.call(StaffWeeklyOmr, "get", homework_id=self.homework.id).status_code, 404)

    def test_local_deadline_and_first_submission_survive_resubmission(self):
        self.homework.meta = {"due_date": "2026-11-15"}
        self.homework.save()
        revision = self.config().data["day"]["revision"]
        before = datetime(2026, 11, 15, 14, 59, tzinfo=timezone.utc)
        after = datetime(2026, 11, 15, 15, 1, tzinfo=timezone.utc)
        with patch("django.utils.timezone.now", return_value=before):
            first = self.submit(revision, choices="111")
        with patch("django.utils.timezone.now", return_value=after):
            changed = self.submit(revision, choices="123", previous_revision=first.data["revision"])
            self.assertFalse(changed.data["late"])
            row = self.call(StudentWeeklyOmrDays, "get", user=self.user).data[0]
            self.assertTrue(row["past_due"])
            self.assertEqual(row["class_late"], 0)
        WeeklyOmrResponse.objects.filter(attempt=1).update(created_at=after)
        row = self.call(StudentWeeklyOmrDays, "get", user=self.user).data[0]
        self.assertTrue(row["response"]["late"])
        self.assertEqual((row["class_submitted"], row["class_late"]), (1,1))
