import uuid
from datetime import datetime, timezone
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import resolve
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership, Program
from apps.core.services.jsw_academy import TENANT_CODE, TENANT_ID, jsw_enabled
from apps.core.services.learning_features import learning_features_enabled
from apps.domains.homework_results.models import Homework, WeeklyOmrResponse
from apps.domains.homework_results.views.weekly_omr import (
    StaffWeeklyOmr, StudentWeeklyOmrDays, StudentWeeklyOmrSubmit, WeeklyOmrReportView,
)
from apps.support.submissions.dependencies import homework_submission_revisions


class WeeklyOmrTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(id=TENANT_ID, code=TENANT_CODE, name="QA", is_active=True)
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

    def test_identical_clock_ticks_do_not_allow_stale_key_or_attempt_writes(self):
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 21, tzinfo=timezone.utc)):
            original = self.config().data["day"]["revision"]
            updated = self.config(revision=original, answer_key="321").data["day"]["revision"]
            self.assertNotEqual(original, updated)
            self.assertEqual(self.config(revision=original, answer_key="111").status_code, 409)
            first = self.submit(updated, choices="123").data
            second = self.submit(updated, previous_revision=first["revision"], choices="321").data
            self.assertNotEqual(first["revision"], second["revision"])
            self.assertEqual(self.submit(updated, previous_revision=first["revision"], choices="111").status_code, 409)
            self.assertEqual(WeeklyOmrResponse.objects.get(attempt=2).choices, "321")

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

    def grade_row(self):
        response = self.client_for(self.user).get("/api/v1/student/grades/", {"scope": "rows"})
        self.assertEqual(response.status_code, 200, response.data)
        return next(row for row in response.data["homeworks"] if row["homework_id"] == self.homework.pk)

    def upload_photo(self, position=0, *, client_file_id=None, fail=False, kind=None, conflict=False, legacy_day=True):
        client_file_id = client_file_id or uuid.uuid4()
        media_url = f"/api/v1/submissions/submissions/homework/{self.homework.pk}/media/"
        upload = APIRequestFactory().post(media_url, {
            "file": SimpleUploadedFile("qa-omr.jpg", bytes.fromhex("ffd8ffe0") + bytes([position]), content_type="image/jpeg"),
            "enrollment_id": self.enrollment.pk, "position": position,
            "client_file_id": client_file_id,
            "upload_batch_id": client_file_id if kind is None and legacy_day else uuid.uuid4(),
            **({"submission_kind": kind} if kind is not None else {}),
        }, format="multipart")
        upload.tenant = self.tenant
        force_authenticate(upload, user=self.user)
        with patch("apps.domains.submissions.services.homework_media.upload_fileobj_to_r2") as storage:
            if fail:
                storage.side_effect = RuntimeError("Storage unavailable")
            route = resolve(media_url)
            saved = route.func(upload, **route.kwargs)
            if conflict:
                storage.assert_not_called()
                self.assertEqual(saved.status_code, 409, saved.data)
                self.assertEqual(saved.data["code"], "HOMEWORK_MEDIA_KIND_CHANGED")
                return
            storage.assert_called_once()
            if fail:
                self.assertEqual(saved.status_code, 503, saved.data)
                return
            self.assertEqual(saved.status_code, 201, saved.data)
        return int(saved.data["id"])

    @patch("apps.domains.submissions.views.homework_submission_media_view.generate_presigned_get_url",
           return_value="https://preview.invalid/weekly")
    def test_weekly_photo_staff_visibility_and_acceptance(self, presign):
        from apps.support.results.assessment_correction_dependencies import homework_media_set_fingerprint

        staff, student = self.client_for(self.staff), self.client_for(self.user)
        base = "/api/v1/submissions/submissions/"
        root = f"{base}homework/{self.homework.pk}/"
        target = {"enrollment_id": self.enrollment.pk}

        def staff_files(expected):
            pages = (
                staff.get(f"{base}students/{self.student.pk}/homework/"),
                staff.get(root, {**target, "page": 1}),
            )
            fingerprints = []
            for page in pages:
                self.assertEqual(page.status_code, 200, page.data)
                self.assertEqual(page.data["count"], int(bool(expected)))
                rows = page.data["results"]
                self.assertEqual([int(item["id"]) for row in rows for item in row["files"]], expected)
                if rows:
                    fingerprints.append(rows[0]["media_set_fingerprint"])
            if expected:
                self.assertEqual(fingerprints[0], fingerprints[1])
                return fingerprints[0]

        def accept(fingerprint):
            return staff.patch(root + "acceptance/", {
                **target, "accepted": True, "expected_updated_at": None,
                "expected_media_set_fingerprint": fingerprint,
            }, format="json")

        rev = self.config().data["day"]["revision"]
        empty = homework_media_set_fingerprint(tenant=self.tenant, homework_id=self.homework.pk, **target)
        photo_id = self.upload_photo()
        preview = f"{root}media/{photo_id}/preview/"
        self.assertEqual(self.submit("stale", photo_id=photo_id).status_code, 409)
        staff_files([])
        self.assertEqual(staff.get(preview).status_code, 404)
        self.assertEqual(staff.get(preview + "compatible/").status_code, 404)
        presign.assert_not_called()
        self.assertIn(accept(empty).status_code, (400, 409))
        self.assertFalse(self.grade_row()["submission_media_locked"])
        files = student.get(root + "media/", target).data["files"]
        self.assertEqual([int(item["id"]) for item in files], [photo_id])
        self.assertEqual(student.get(preview).status_code, 200)
        self.assertEqual(self.submit(rev, photo_id=int(files[0]["id"])).status_code, 201)
        self.assertEqual(staff.get(preview).data["url"], presign.return_value)
        fingerprint = staff_files([photo_id])
        self.assertNotEqual(fingerprint, empty)
        self.assertEqual(accept(empty).status_code, 409)
        draft = self.upload_photo(position=1)
        self.assertEqual(staff_files([photo_id]), fingerprint)
        self.assertEqual(staff.get(f"{root}media/{draft}/preview/").status_code, 404)
        accepted = accept(fingerprint)
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertTrue(accepted.data["teacher_accepted"])
        self.assertTrue(self.grade_row()["submission_media_locked"])

    def test_changed_day_rejects_stale_upload_before_storage(self):
        self.upload_photo(kind="weekly_omr", conflict=True)
        self.config()
        self.upload_photo(kind="ordinary", conflict=True)
        self.assertFalse(apps.get_model("submissions", "SubmissionMedia").objects.exists())
        self.upload_photo(kind="weekly_omr")
        self.assertEqual(self.grade_row()["submission_state"], "needs_submission")

    def test_previous_client_ordinary_picker_cannot_submit_to_new_day(self):
        ordinary = self.upload_photo(legacy_day=False)
        self.config()
        self.upload_photo(position=1, legacy_day=False, conflict=True)
        media = apps.get_model("submissions", "SubmissionMedia")
        self.assertEqual(list(media.objects.values_list("pk", flat=True)), [ordinary])
        self.upload_photo(position=1, legacy_day=True)
        self.assertEqual(media.objects.count(), 2)

    def test_weekly_upload_retry_uses_completion_time(self):
        client_file_id = uuid.uuid4()
        self.upload_photo(client_file_id=client_file_id, fail=True, legacy_day=False)
        media = apps.get_model("submissions", "SubmissionMedia").objects.get(client_upload_id=client_file_id)
        self.assertEqual(media.status, "failed")
        rev = self.config().data["day"]["revision"]
        self.assertEqual(self.upload_photo(client_file_id=uuid.uuid4(), kind="weekly_omr"), media.pk)
        self.assertEqual(self.grade_row()["submission_state"], "needs_submission")
        self.assertEqual(self.submit(rev, photo_id=media.pk).status_code, 201)
        self.assertEqual(self.grade_row()["submission_state"], "awaiting_review")

    def test_weekly_photo_is_not_submitted_until_the_answer_is_saved(self):
        self.assertFalse(self.grade_row()["is_weekly_omr"])
        rev = self.config().data["day"]["revision"]
        photo_id = self.upload_photo()
        self.assertEqual(self.submit("stale", photo_id=photo_id).status_code, 409)
        row = self.grade_row()
        self.assertTrue(row["is_weekly_omr"])
        self.assertEqual(row["submission_state"], "needs_submission")
        self.assertEqual(self.submit(rev, photo_id=photo_id).status_code, 201)
        self.assertEqual(self.grade_row()["submission_state"], "awaiting_review")
        scope = dict(tenant=self.tenant, homework_ids=[self.homework.pk], enrollment_ids=[self.enrollment.pk])
        prior = homework_submission_revisions(**scope)
        self.assertTrue(prior)
        self.upload_photo(position=1)
        self.assertEqual(homework_submission_revisions(**scope), prior)
        self.assertEqual(self.submit(rev, photo_id=photo_id).status_code, 200)

    def test_ordinary_files_saved_before_day_setup_remain_submitted(self):
        self.upload_photo(kind="ordinary")
        scope = dict(tenant=self.tenant, homework_ids=[self.homework.pk], enrollment_ids=[self.enrollment.pk])
        prior = homework_submission_revisions(**scope)
        self.assertTrue(prior)
        self.config()
        self.assertEqual(homework_submission_revisions(**scope), prior)

    def test_photo_review_ownership_and_regrade(self):
        rev = self.config().data["day"]["revision"]
        self.assertEqual(self.submit(rev, photo_id=999).status_code, 400)
        media_url = f"/api/v1/submissions/submissions/homework/{self.homework.pk}/media/"
        photo_id = self.upload_photo()
        response = self.submit(rev, photo_id=photo_id)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(response.data["correct"])
        status = self.client_for(self.user).get(
            f"/api/v1/homeworks/{self.homework.pk}/weekly-omr/report/", {"enrollment_id": self.enrollment.pk},
        )
        self.assertEqual(status.data["rounds"], [{"number": 1, "complete": True}])
        remove_url = f"{media_url}{photo_id}/"
        remove = APIRequestFactory().delete(remove_url, {"enrollment_id": self.enrollment.pk}, format="json")
        remove.tenant = self.tenant
        force_authenticate(remove, user=self.user)
        route = resolve(remove_url)
        deleted = route.func(remove, **route.kwargs)
        self.assertEqual(deleted.status_code, 409, deleted.data)
        update = dict(enrollment_id=self.enrollment.id, choices="123", revision=response.data["revision"], day_revision=rev)
        for invalid in ("1-", "1?3", "1 3", "103", "1*34"):
            rejected = self.call(StaffWeeklyOmr, "patch", data={**update, "choices": invalid}, homework_id=self.homework.id)
            self.assertEqual(rejected.status_code, 400, invalid)
        for special in ("1-3", "1*3"):
            self.assertEqual(self.config(answer_key=special, revision=rev).status_code, 400)
            self.assertEqual(self.submit(rev, choices=special, previous_revision=response.data["revision"]).status_code, 400)
        self.assertEqual(WeeklyOmrResponse.objects.get().choices, "")

        with patch("django.utils.timezone.now", return_value=datetime.fromisoformat(response.data["revision"])):
            reviewed = self.call(StaffWeeklyOmr, "patch", data={**update, "choices": "-*3"}, homework_id=self.homework.id)
        self.assertEqual(reviewed.status_code, 200, reviewed.data)
        self.assertEqual(reviewed.data["distribution"], [[0] * 5, [0] * 5, [0, 0, 1, 0, 0]])
        row = self.call(StudentWeeklyOmrDays, "get", user=self.user).data[0]["response"]
        self.assertEqual((row["choices"], row["correct"], row["achieved"]), ("-*3", 1, False))
        report = self.client_for(self.user).get(
            f"/api/v1/homeworks/{self.homework.pk}/weekly-omr/report/", {"enrollment_id": self.enrollment.pk},
        ).data
        self.assertEqual([q["number"] for q in report["wrong"]], [6, 7])
        self.assertEqual(report["days"][0]["correct"], 1)
        self.assertEqual(self.call(StaffWeeklyOmr, "patch", data=update, homework_id=self.homework.id).status_code, 409)
        update["revision"] = row["revision"]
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
            self.assertEqual(self.call(StaffWeeklyOmr, "get", homework_id=self.homework.id).status_code, 200)
        Program.objects.filter(tenant=self.tenant).update(is_active=False)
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

    def client_for(self, user):
        client = APIClient(HTTP_HOST="localhost", HTTP_X_TENANT_CODE=self.tenant.code)
        client.force_authenticate(user=user)
        return client

    def add_day(self, *, week, day):
        hw = Homework.objects.create(tenant=self.tenant, session=self.session, title=f"QA W{week} D{day}")
        apps.get_model("homework", "HomeworkAssignment").objects.create(
            tenant=self.tenant, homework=hw, session=self.session, enrollment=self.enrollment,
        )
        url = f"/api/v1/homeworks/{hw.pk}/weekly-omr/"
        configured = self.client_for(self.staff).put(url, {
            "week": week, "day": day, "first_number": 21, "answer_key": "12",
            "threshold": 80, "online": True, "revision": None,
        }, format="json")
        self.assertEqual(configured.status_code, 200, configured.data)
        return hw, configured.data["day"]

    def test_question_type_edit_preserves_numbering_and_recovers_from_stale_or_invalid_form(self):
        labels = [" 문장 / 독해 ", "", "문장 / 독해"]
        day = self.config(question_types=labels).data["day"]
        self.assertEqual(day["question_types"], labels)
        self.assertEqual(self.config(revision=day["revision"], question_types=["only one"]).status_code, 400)
        self.assertEqual(self.config(question_types=["x"] * 3).status_code, 409)
        changed = self.config(revision=day["revision"], first_number=7, answer_key="1111").data["day"]
        self.assertEqual(changed["question_types"], ["", "문장 / 독해", "", ""])
        self.assertEqual(self.config(revision=day["revision"], question_types=[]).status_code, 409)
        cleared = self.config(revision=changed["revision"], question_types=[]).data["day"]
        self.assertEqual(cleared["question_types"], ["", "", ""])

    def test_real_urls_report_multiple_days_latest_peer_attempts_pending_photos_and_regrade(self):
        label = " 추론 A/B "
        anchor = self.config(question_types=[label, "문법", label]).data["day"]
        second, day2 = self.add_day(week=1, day=3)
        self.add_day(week=2, day=1)
        self.assertEqual(day2["question_types"], ["", ""])
        student, staff = self.client_for(self.user), self.client_for(self.staff)
        path = f"/api/v1/homeworks/{self.homework.pk}/weekly-omr/report/"
        target = {"enrollment_id": self.enrollment.pk}
        self.assertEqual(student.get(path).status_code, 400)
        self.assertEqual(student.get(path, {"enrollment_id": "invalid"}).status_code, 400)
        initial = student.get(path, target)
        self.assertEqual(initial.status_code, 200, initial.data)
        self.assertEqual([d["homework_id"] for d in initial.data["days"]], [self.homework.pk, second.pk])
        self.assertTrue(all(d["personal_pct"] is None and d["class_average_pct"] is None for d in initial.data["days"]))
        self.assertEqual(initial.data["types"], [])

        peer_user = get_user_model().objects.create_user(username="qa-peer", tenant=self.tenant)
        peer = apps.get_model("students", "Student").objects.create(
            tenant=self.tenant, user=peer_user, name="QA PRIVATE PEER", ps_number="QA02", omr_code="00000002",
        )
        peer_enrollment = apps.get_model("enrollment", "Enrollment").objects.create(
            tenant=self.tenant, student=peer, lecture=self.session.lecture,
        )
        for hw in (self.homework, second):
            apps.get_model("homework", "HomeworkAssignment").objects.create(
                homework=hw, session=self.session, enrollment=peer_enrollment, tenant=self.tenant,
            )
        # The latest submitted photo awaits teacher input, so the earlier score does not enter the average.
        first_day = self.homework.weeklyomrday
        WeeklyOmrResponse.objects.create(day=first_day, enrollment=peer_enrollment, choices="123", attempt=1)
        WeeklyOmrResponse.objects.create(day=first_day, enrollment=peer_enrollment, choices="", via_photo=True, attempt=2)
        WeeklyOmrResponse.objects.create(day=second.weeklyomrday, enrollment=peer_enrollment, choices="12")
        for hw, day, choices in ((self.homework, anchor, "221"), (second, day2, "11")):
            submitted = student.post(f"/api/v1/homeworks/{hw.pk}/weekly-omr/submit/", {
                **target, "revision": day["revision"], "choices": choices,
            }, format="json")
            self.assertEqual(submitted.status_code, 201, submitted.data)

        report = student.get(path, target).data
        teacher = staff.get(path, target).data
        self.assertEqual(teacher["days"][1]["class_average_pct"], 75.0)
        self.assertEqual([q["correct"] for q in report["questions"]], [False, True, False, True, False])
        self.assertTrue(all(q["class_correct_pct"] is None for q in report["questions"]))
        self.assertEqual(teacher["questions"][-1]["class_correct_pct"], 50.0)
        self.assertNotIn("QA PRIVATE PEER", str(report))
        self.assertNotIn("answer_key", str(report))
        self.assertEqual([(d["correct"], d["class_average_pct"], d["class_graded"]) for d in report["days"]],
                         [(1, None, 1), (1, None, 2)])
        self.assertEqual([(q["number"], q["question_type"]) for q in report["wrong"]], [(6, label), (8, label), (22, "")])
        self.assertEqual(report["types"], [
            {"question_type": label, "correct": 0, "attempted": 2, "personal_pct": 0.0, "class_wrong_pct": None},
            {"question_type": "문법", "correct": 1, "attempted": 1, "personal_pct": 100.0, "class_wrong_pct": None},
            {"question_type": "", "correct": 1, "attempted": 2, "personal_pct": 50.0, "class_wrong_pct": None},
        ])
        self.assertEqual(report["weak_types"], [label])
        self.assertFalse(report["days"][0]["achieved"])
        self.assertEqual(report["types"], report["cumulative_types"])
        self.assertEqual(teacher["types"][0]["class_wrong_pct"], 100.0)

        self.assertEqual(self.config(revision=anchor["revision"], answer_key="221").status_code, 200)
        regraded = student.get(path, target).data
        self.assertEqual((regraded["days"][0]["personal_pct"], regraded["days"][0]["class_average_pct"]), (100.0, None))
        self.assertEqual([q["number"] for q in regraded["wrong"]], [22])
        self.assertEqual(regraded["weak_types"], [])
        self.assertEqual(student.get(path, {"enrollment_id": peer_enrollment.pk}).status_code, 404)
        self.assertEqual(staff.get(path, {"enrollment_id": peer_enrollment.pk}).status_code, 200)
        outsider = Tenant.objects.create(code="qa-other-omr", name="QA")
        self.assertEqual(staff.get(path, target, HTTP_X_TENANT_CODE=outsider.code).status_code, 403)
        with patch.dict("os.environ", ACADEMY_RUNTIME_ENV="production"):
            self.assertEqual(staff.get(path, target).status_code, 200)

    def test_question_counts_and_day_average_match_after_photo_and_replacement(self):
        day = self.config(first_number=21, answer_key="123", question_types=["A", "B", "A"]).data["day"]
        self.submit(day["revision"], choices="111")
        for n, marks in enumerate(("1-*", "123"), start=2):
            user = get_user_model().objects.create_user(username=f"qa-count-{n}", tenant=self.tenant)
            student = apps.get_model("students", "Student").objects.create(
                tenant=self.tenant, user=user, name="QA", ps_number=f"QA0{n}", omr_code=f"{n:08}",
            )
            enrollment = apps.get_model("enrollment", "Enrollment").objects.create(
                tenant=self.tenant, student=student, lecture=self.session.lecture,
            )
            apps.get_model("homework", "HomeworkAssignment").objects.create(
                tenant=self.tenant, session=self.session, homework=self.homework, enrollment=enrollment,
            )
            WeeklyOmrResponse.objects.create(day=self.homework.weeklyomrday, enrollment=enrollment,
                                             choices=marks, via_photo=True)
        url = f"/api/v1/homeworks/{self.homework.pk}/weekly-omr/report/"
        target = {"enrollment_id": self.enrollment.pk}
        student_client = self.client_for(self.user)
        visible = student_client.get(url, target).data
        self.assertEqual([q["class_correct_pct"] for q in visible["questions"]], [100.0, 33.3, 33.3])
        self.assertEqual(visible["days"][0]["class_average_pct"], 55.6)
        self.assertEqual([row["class_wrong_pct"] for row in visible["types"]], [33.3, 66.7])
        WeeklyOmrResponse.objects.create(day=self.homework.weeklyomrday, enrollment=enrollment,
                                         choices="", via_photo=True, attempt=2)
        hidden = student_client.get(url, target).data
        self.assertIsNone(hidden["days"][0]["class_average_pct"])
        self.assertTrue(all(q["class_correct_pct"] is None for q in hidden["questions"]))
        self.assertTrue(all(row["class_wrong_pct"] is None for row in hidden["types"]))
        teacher = self.client_for(self.staff).get(url, target).data
        self.assertEqual(teacher["days"][0]["class_average_pct"], 33.3)
        self.assertEqual([q["class_correct_pct"] for q in teacher["questions"]], [100.0, 0.0, 0.0])

    def test_parent_can_only_read_selected_linked_child_week(self):
        self.config()
        user = get_user_model().objects.create_user(username="qa-parent", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=user, role="parent")
        parent = apps.get_model("parents", "Parent").objects.create(
            tenant=self.tenant, user=user, phone="01000009900", name="QA",
        )
        self.student.parent = parent
        self.student.save(update_fields=["parent"])
        client = self.client_for(user)
        url = f"/api/v1/homeworks/{self.homework.pk}/weekly-omr/report/"
        target = {"enrollment_id": self.enrollment.pk}
        self.assertEqual(client.get(url, target).status_code, 403)
        self.assertEqual(client.get(url, target, HTTP_X_STUDENT_ID="9999").status_code, 403)
        self.assertEqual(client.get(url, target, HTTP_X_STUDENT_ID=str(self.student.id)).status_code, 200)
        grades = client.get("/api/v1/student/grades/", HTTP_X_STUDENT_ID=str(self.student.id))
        self.assertTrue(grades.data["homeworks"][0]["is_weekly_omr"])

    def test_same_week_and_student_in_another_lecture_stay_separate(self):
        self.config()
        other_lecture = apps.get_model("lectures", "Lecture").objects.create(
            tenant=self.tenant, title="QA other lecture", name="QA other", subject="ENG",
        )
        session = apps.get_model("lectures", "Session").objects.create(lecture=other_lecture, order=1, title="QA week")
        enrollment = apps.get_model("enrollment", "Enrollment").objects.create(
            tenant=self.tenant, lecture=other_lecture, student=self.student,
        )
        hw = Homework.objects.create(tenant=self.tenant, session=session, title="QA other lecture homework")
        apps.get_model("homework", "HomeworkAssignment").objects.create(tenant=self.tenant, homework=hw, session=session, enrollment=enrollment)
        configured = self.call(StaffWeeklyOmr, "put", data={
            "week": 1, "day": 2, "first_number": 1, "answer_key": "2", "threshold": 80,
            "online": True, "revision": None,
        }, homework_id=hw.pk)
        self.assertEqual(configured.status_code, 200)
        client = self.client_for(self.user)
        url = f"/api/v1/homeworks/{self.homework.pk}/weekly-omr/report/"
        self.assertEqual(client.get(url, {"enrollment_id": enrollment.pk}).status_code, 404)
        expected = client.get(url, {"enrollment_id": self.enrollment.pk})
        self.assertEqual([d["homework_id"] for d in expected.data["days"]], [self.homework.pk])

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="production")
    def test_ordinary_academy_cannot_read_write_or_count_weekly_booklets_even_with_flags(self):
        revision = self.config().data["day"]["revision"]
        self.assertEqual(self.submit(revision, choices="123").status_code, 201)
        self.tenant.code = "qa-ordinary-academy"
        self.tenant.save(update_fields=["code"])
        Program.objects.filter(tenant=self.tenant).update(feature_flags={
            "jsw_academy": True, "learning_features_enabled": True,
        })
        self.assertTrue(learning_features_enabled(self.tenant))
        self.assertFalse(jsw_enabled(self.tenant))
        self.assertEqual(self.config(revision=revision, answer_key="111").status_code, 404)
        self.assertEqual(self.submit(revision, choices="111").status_code, 404)
        self.assertEqual(self.call(StudentWeeklyOmrDays, "get", user=self.user).status_code, 404)
        for view, method in [(StaffWeeklyOmr, "get"), (StaffWeeklyOmr, "patch"),
                             (WeeklyOmrReportView, "get"), (WeeklyOmrReportView, "put")]:
            self.assertEqual(self.call(view, method, homework_id=self.homework.pk).status_code, 404)
        self.assertFalse(homework_submission_revisions(
            tenant=self.tenant, homework_ids=[self.homework.pk], enrollment_ids=[self.enrollment.pk],
        ))
        self.assertEqual(WeeklyOmrResponse.objects.count(), 1)
        self.assertNotIn("is_weekly_omr", self.grade_row())
        same_code = Tenant.objects.create(code=TENANT_CODE, name="Wrong ID")
        self.assertFalse(jsw_enabled(same_code))

    @patch.dict("os.environ", ACADEMY_RUNTIME_ENV="development")
    def test_isolated_qa_opt_in_is_not_a_production_entitlement(self):
        tenant = Tenant.objects.create(code="qa-ymath-realuse-fe-123-1-abcdef123456", name="QA")
        self.assertFalse(jsw_enabled(tenant))
        Program.objects.filter(tenant=tenant).update(feature_flags={"jsw_academy": True})
        self.assertTrue(jsw_enabled(tenant))
        with patch.dict("os.environ", ACADEMY_RUNTIME_ENV="production"):
            self.assertFalse(jsw_enabled(tenant))
        Program.objects.filter(tenant=tenant).update(is_active=False)
        self.assertFalse(jsw_enabled(tenant))
        ordinary = Tenant.objects.create(code="ordinary-school", name="Ordinary")
        Program.objects.filter(tenant=ordinary).update(feature_flags={"jsw_academy": True})
        self.assertFalse(jsw_enabled(ordinary))

    def test_active_programs_work_without_flags_and_fail_closed_when_unavailable(self):
        tenant = Tenant.objects.create(code="another-school", name="QA")
        with patch.dict("os.environ", ACADEMY_RUNTIME_ENV="production"):
            self.assertTrue(learning_features_enabled(tenant))
            self.assertTrue(learning_features_enabled(self.tenant))
        self.assertFalse(learning_features_enabled(None))
        self.assertFalse(learning_features_enabled(Tenant(code="unsaved")))
        Program.objects.filter(tenant=tenant).update(is_active=False)
        self.assertFalse(learning_features_enabled(tenant))
        Program.objects.filter(tenant=tenant).delete()
        self.assertFalse(learning_features_enabled(tenant))
        self.tenant.is_active = False
        self.assertFalse(learning_features_enabled(self.tenant))

    def test_comment_revisions_are_shared_only_by_the_same_session_and_student(self):
        self.config()
        sibling, _ = self.add_day(week=1, day=4)
        url = f"/api/v1/homeworks/{self.homework.pk}/weekly-omr/report/"
        other = f"/api/v1/homeworks/{sibling.pk}/weekly-omr/report/"
        staff, student = self.client_for(self.staff), self.client_for(self.user)
        target = {"enrollment_id": self.enrollment.pk}
        form = {**target, "comment": "QA feedback", "comment_version": 0}
        self.assertEqual(student.put(url, form, format="json").status_code, 403)
        self.assertEqual(staff.put(url, {**form, "enrollment_id": 999}, format="json").status_code, 404)
        saved = staff.put(url, form, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data["comment_version"], 1)
        self.assertEqual(staff.put(other, form, format="json").status_code, 409)
        self.assertEqual(student.get(other, target).data["comment"], "QA feedback")
        cleared = staff.put(other, {**form, "comment_version": 1, "comment": ""}, format="json")
        self.assertEqual(cleared.data["comment_version"], 2)
        self.assertEqual(student.get(url, target).data["comment"], "")
        self.assertEqual(apps.get_model("homework_results", "WeeklyOmrComment").objects.count(), 2)

    def test_cumulative_counts_use_same_lecture_prior_weeks_and_preserve_source(self):
        day = self.config(question_types=["문법 | 5월 11번", "문법 | 6월 3번", "독해"]).data["day"]
        self.submit(day["revision"], choices="111")
        next_day, _ = self.add_day(week=2, day=1)
        target = {"enrollment_id": self.enrollment.pk}
        student = self.client_for(self.user)
        url = f"/api/v1/homeworks/{self.homework.pk}/weekly-omr/report/"
        first = student.get(url, target).data
        self.assertEqual(first["questions"][0]["source"], "5월 11번")
        self.assertEqual(first["types"][0]["question_type"], "문법")
        self.assertEqual([s["question_type"] for s in first["sources"]], ["5월 11번", "6월 3번"])
        self.assertIsNone(first["sources"][0]["class_wrong_pct"])
        self.assertEqual(first["types"][0]["personal_pct"], 50.0)
        latest = student.get(f"/api/v1/homeworks/{next_day.pk}/weekly-omr/report/", target).data
        self.assertEqual(latest["rounds"], [{"number": 1, "complete": True}, {"number": 2, "complete": False}])
        self.assertEqual(latest["types"], [])
        self.assertEqual(latest["cumulative_types"], first["types"])
        self.assertEqual(latest["cumulative_sources"], first["sources"])
        self.assertEqual(latest["sources"], [])
        self.assertEqual(len(latest["days"]), 1)
