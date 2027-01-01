import os
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from openpyxl import Workbook
from rest_framework.test import APIRequestFactory, force_authenticate

from academy.application.services.excel_parsing_service import ExcelParsingService, ExcelValidationError
from apps.core.models import Program, Tenant, TenantMembership
from apps.domains.ai.models import AIJobModel
from apps.domains.enrollment.models import Enrollment, EnrollmentNoticeRegistration, SessionEnrollment
from apps.domains.fees.models import FeeTemplate
from apps.domains.lectures.test_support import create_lecture_fixture
from apps.domains.students.models import Student
from apps.domains.students.services import import_students_from_rows
from apps.domains.students.views import StudentViewSet
from apps.support.students.view_dependencies import get_excel_parsing_job_status_response


def workbook(rows):
    book = Workbook()
    book.active.title = "현재"
    book.active.append(["이름", "학부모전화번호", "학생전화번호"])
    for item in rows:
        book.active.append(item)
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class CourseImportTests(TestCase):
    def setUp(self):
        self.school = Tenant.objects.create(name="Course QA", code="qa-course",
                                            account_password_policy={"parent_mode": "phone_last4"})
        self.actor = self.staff("course-staff")
        self.lecture = create_lecture_fixture(tenant=self.school, title="겨울 화요일", name="시험", subject="MATH")
        self.file = workbook([["신규", "01070001111", "01090001111"]])
        self.put = self.enterContext(patch("apps.support.students.course_upload.upload_fileobj_to_r2_excel"))
        self.remove = self.enterContext(patch("apps.support.students.course_upload.delete_object_r2_excel"))

    def staff(self, name):
        user = get_user_model().objects.create_user(username=name, password="qa-pass", tenant=self.school, is_staff=True)
        TenantMembership.ensure_active(tenant=self.school, user=user, role="owner")
        return user

    def send(self, preview=None, *, expected=202, actor=None, **extra):
        action = "course_import_confirm" if preview else "course_import_preview"
        data = {"lecture": self.lecture.id, "worksheet_name": "현재", "file": SimpleUploadedFile(
            "명단.xlsx", self.file, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        if preview:
            data.update(preview_job_id=preview, student_notice="skip", parent_notice="skip",
                        password_mode="random", parent_initial_password_mode="phone_last4")
        request = APIRequestFactory().post("/", {**data, **extra}, format="multipart")
        request.tenant = self.school
        force_authenticate(request, user=actor or self.actor)
        reply = StudentViewSet.as_view({"post": action})(request)
        self.assertEqual(reply.status_code, expected, reply.data)
        return reply.data.get("job_id")

    def process(self, key):
        job = AIJobModel.objects.get(job_id=key)
        job.status, job.locked_at = "RUNNING", timezone.now()
        job.save()
        storage = Mock()
        storage.download_to_path.side_effect = lambda _, __, path: Path(path).write_bytes(self.file)
        return ExcelParsingService(storage).run(key, job.payload, expected_locked_at=job.locked_at)

    def seed(self, name="기존", phone="01090002222", parent="01070002222"):
        result = import_students_from_rows(tenant_id=self.school.pk, students_data=[
            {"name": name, "phone": phone, "parent_phone": parent}], password_mode="random")
        self.assertEqual(result["failed"], [])
        return Student.objects.get(pk=result["created_rows"][0]["student_id"])

    def test_mixed_sheet_receipt_repeat_status_and_no_account_replacement(self):
        existing = self.seed()
        old_password = existing.user.password
        already = self.seed("수강중", "01090003333", "01070003333")
        Enrollment.objects.create(tenant=self.school, lecture=self.lecture, student=already)
        self.file = workbook([["신규", "01070001111", "01090001111"], ["기존", "01070002222", ""],
                              ["수강중", "01070003333", ""], ["신규", "01070001111", "01090001111"],
                              ["번호오류", "12", None]])
        preview = self.send()
        plan = self.process(preview)["course_preview"]
        self.assertEqual([r["status"] for r in plan["rows"]], ["new", "existing", "already", "excluded", "excluded"])
        self.assertEqual(plan["first_count"], 2)
        self.assertEqual(plan["worksheet_name"], "현재")
        self.assertEqual(Student.objects.count(), 2)
        self.assertEqual(Enrollment.objects.count(), 1)
        self.assertFalse(EnrollmentNoticeRegistration.objects.exists())
        key = self.send(preview, student_notice="auto")
        self.assertEqual(key, self.send(preview, student_notice="auto"))
        self.send(preview, expected=400)
        self.assertEqual(self.put.call_count, 2)
        response = get_excel_parsing_job_status_response(
            job_id=preview, tenant_id=str(self.school.pk), user=self.actor,
        )
        self.assertEqual(response["result"]["course_preview"]["confirmed_job_id"], key)
        final = self.process(key)
        self.assertEqual(final["course_registration"]["enrolled_count"], 2)
        self.assertEqual((final["created"], len(final["duplicates"]), len(final["failed"])), (1, 1, 2))
        self.assertEqual(Enrollment.objects.count(), 3)
        self.assertFalse(SessionEnrollment.objects.exists())
        receipt = EnrollmentNoticeRegistration.objects.get(tenant=self.school, request_id=preview)
        self.assertEqual(receipt.recipients.filter(status="queued", role="student").count(), 2)
        self.assertEqual(receipt.recipients.filter(status="skipped", role="parent").count(), 2)
        self.assertNotIn(already.pk, receipt.student_ids)
        self.assertEqual(self.send(preview, student_notice="auto"), key)
        self.assertEqual(Student.objects.get(pk=existing.pk).user.password, old_password)
        self.assertNotIn("credentials", AIJobModel.objects.get(job_id=key).result.payload)
        self.assertEqual(len(final["credentials"]), 1)

    def test_changed_recipe_owner_and_file_rejected_before_upload(self):
        key = self.send()
        self.process(key)
        self.send(key, actor=self.staff("second-staff"), expected=404)
        self.send(key, worksheet_name="보관", expected=400)
        self.send(key, student_notice="send", expected=400)
        other = Tenant.objects.create(name="other", code="other-course")
        foreign = create_lecture_fixture(tenant=other, name="foreign", title="foreign", subject="MATH")
        self.send(key, lecture=foreign.pk, expected=404)
        self.file = workbook([["다른학생", "01070005555", ""]])
        self.send(key, expected=400)
        self.assertEqual(self.put.call_count, 1)

    def test_lost_claim_and_registration_failure_rollback_accounts_and_fees(self):
        key = self.send()
        self.process(key)
        commit = self.send(key, password_mode="fixed", initial_password="qa-credential")
        self.assertNotIn("qa-credential", str(AIJobModel.objects.get(job_id=commit).payload))
        with patch("academy.adapters.db.django.repositories_ai.DjangoAIJobRepository.mark_done", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "atomic_completion_failed"):
                self.process(commit)
        self.assertEqual(Student.objects.count(), 0)
        self.assertEqual(Enrollment.objects.count(), 0)
        self.assertFalse(EnrollmentNoticeRegistration.objects.exists())
        self.process(commit)
        self.assertEqual(EnrollmentNoticeRegistration.objects.get().recipients.filter(status="skipped").count(), 2)
        self.assertFalse(Student.objects.get().pending_account_notice_since)
        self.assertNotIn("initial_password_secret", AIJobModel.objects.get(job_id=commit).payload)

    def test_drift_in_membership_or_fee_rolls_back_reviewed_import(self):
        key = self.send()
        self.process(key)
        commit = self.send(key)
        fee = FeeTemplate.objects.create(tenant=self.school, lecture=self.lecture, amount=200, name="test")
        with self.assertRaises(ExcelValidationError):
            self.process(commit)
        fee.delete()
        self.seed("신규", "01090001111", "01070001111")
        with self.assertRaises(ExcelValidationError):
            self.process(commit)
        self.assertFalse(Enrollment.objects.exists())

    def test_deleted_unrelated_phone_and_inactive_enrollment_protected(self):
        old = self.seed()
        Student.objects.filter(pk=old.pk).update(deleted_at=timezone.now())
        another = self.seed("대기", "01090003333", "01070003333")
        Enrollment.objects.create(tenant=self.school, lecture=self.lecture, student=another, status="PENDING")
        self.file = workbook([["기존", "01070002222", ""], ["대기", "01070003333", ""],
                              ["오입력", "01070004444", "01090003333"]])
        key = self.send()
        self.assertEqual(self.process(key)["course_preview"]["excluded_count"], 3)
        self.send(key, expected=400)
        self.assertEqual(Enrollment.objects.get().status, "PENDING")
        old.refresh_from_db()
        self.assertTrue(old.deleted_at)

    def test_revoked_actor_cannot_commit(self):
        key = self.send()
        self.process(key)
        accepted = self.send(key)
        TenantMembership.objects.filter(tenant=self.school, user=self.actor).update(is_active=False)
        with self.assertRaises(ExcelValidationError):
            self.process(accepted)
        self.assertFalse(Student.objects.exists())

    def test_dispatch_rejection_leaves_no_confirmed_job_or_orphan_upload(self):
        key = self.send()
        self.process(key)
        with patch("apps.support.students.course_upload.dispatch_job", return_value={"ok": False}):
            self.send(key, expected=400)
        self.remove.assert_called_once_with(key=self.put.call_args.kwargs["key"])
        self.assertNotIn("confirmed_job_id", AIJobModel.objects.get(job_id=key).payload)

    def test_other_lecture_same_first_review_no_second_greeting_and_unchanged_fees(self):
        from apps.domains.fees.models import StudentFee

        FeeTemplate.objects.create(tenant=self.school, lecture=self.lecture, amount=500, name="교재")
        key = self.send()
        self.assertEqual(self.process(key)["course_preview"]["fee_count"], 1)
        accepted = self.send(key, student_notice="auto", parent_notice="auto")
        self.process(accepted)
        self.assertEqual(StudentFee.objects.count(), 1)
        self.assertEqual(EnrollmentNoticeRegistration.objects.get().recipients.filter(status="queued").count(), 2)
        self.lecture = create_lecture_fixture(tenant=self.school, title="목", name="목", subject="MATH")
        second = self.send()
        preview = self.process(second)["course_preview"]
        self.assertEqual((preview["existing_count"], preview["first_count"]), (1, 0))
        self.process(self.send(second, student_notice="auto", parent_notice="auto"))
        receipt = EnrollmentNoticeRegistration.objects.get(request_id=second)
        self.assertEqual(receipt.recipients.filter(status="not_first").count(), 2)
        self.assertEqual(Student.objects.count(), 1)
        self.assertEqual(StudentFee.objects.count(), 1)

    def test_shared_guardian_and_conflicting_identifiers_are_not_silent_duplicates(self):
        self.seed()
        self.file = workbook([["형제1", "01070001111", ""], ["형제2", "01070001111", ""],
                              ["중복1", "01070001112", "01090000042"], ["중복2", "01070001113", "01090000042"]])
        key = self.send()
        plan = self.process(key)["course_preview"]
        self.assertFalse(plan["student_phone_available"])
        self.assertEqual((plan["new_count"], plan["excluded_count"]), (2, 2))
        self.send(key, password_mode="phone_last4", expected=400)
        result = self.process(self.send(key))
        self.assertEqual(result["course_registration"]["enrolled_count"], 2)
        self.assertEqual(Student.objects.filter(parent_phone="01070001111").values("parent_id").distinct().count(), 1)

    def test_expired_preview_and_missing_scope(self):
        from datetime import timedelta

        key = self.send()
        self.process(key)
        AIJobModel.objects.filter(job_id=key).update(created_at=timezone.now() - timedelta(minutes=31))
        self.send(key, expected=400)
        self.assertEqual(self.put.call_count, 1)

    def test_large_existing_roster_has_one_receipt_and_replay_has_no_effect(self):
        # More than the interactive picker's limit. Do not stop after the first 200 rows.
        users = get_user_model().objects.bulk_create([
            get_user_model()(tenant=self.school, username=f"qa-learner-{n}") for n in range(201)
        ])
        people = [Student(tenant=self.school, user=u, ps_number=f"A{i}", omr_code=f"{i:08d}",
                          school_type="HIGH", name=f"학생{i}", parent_phone=f"01088{i:06d}", uses_identifier=True)
                  for i, u in enumerate(users)]
        Student.objects.bulk_create(people)
        self.file = workbook([[s.name, s.parent_phone, ""] for s in people])
        key = self.send()
        self.assertEqual(self.process(key)["course_preview"]["existing_count"], 201)
        result = self.process(self.send(key))
        self.assertEqual(result["course_registration"]["enrolled_count"], 201)
        self.assertEqual(EnrollmentNoticeRegistration.objects.get().recipients.count(), 402)
        second = self.send()
        self.assertEqual(self.process(second)["course_preview"]["already_count"], 201)
        self.send(second, expected=400)
        self.assertEqual(Enrollment.objects.count(), 201)

    def test_explicit_identifier_does_not_fall_back_to_someone_else(self):
        self.seed()
        book = Workbook()
        book.active.title = "현재"
        book.active.append(["이름", "학부모전화번호", "학생전화번호", "학생아이디"])
        book.active.append(["기존", "01070002222", "01090002222", "OTHER"])
        data = BytesIO()
        book.save(data)
        self.file = data.getvalue()
        preview = self.process(self.send())["course_preview"]
        self.assertEqual(preview["excluded_count"], 1)
        self.assertIn("학생번호", preview["rows"][0]["reason"])

    @patch.dict(os.environ, ACADEMY_RUNTIME_ENV="development")
    def test_student_first_mixed_guardians_and_role_policy(self):
        Program.objects.update_or_create(tenant=self.school,
                                         defaults={"is_active": True, "feature_flags": {"jsw_academy": True}})
        self.file = workbook([["본인", "", "01090001111"], ["보호자", "01070002222", "01090002222"]])
        key = self.send()
        plan = self.process(key)["course_preview"]
        self.assertTrue(plan["student_first"])
        self.assertEqual(plan["parent_account_row_count"], 1)
        self.assertTrue(plan["parent_phone_available"])
        final = self.process(self.send(key, student_notice="auto", parent_notice="auto"))
        self.assertTrue(final["course_registration"]["student_first"])
        self.assertEqual(final["course_registration"]["enrolled_count"], 2)
        self.assertIsNone(Student.objects.get(name="본인").parent_id)
        self.assertTrue(Student.objects.get(name="보호자").parent.user.check_password("2222"))
        receipt = EnrollmentNoticeRegistration.objects.get(request_id=key)
        self.assertEqual(receipt.recipients.filter(status="queued", role="student").count(), 2)
        self.assertEqual(receipt.recipients.filter(status="skipped", role="parent").count(), 2)

        self.file = workbook([["학생만", "", "01090003333"]])
        key = self.send()
        plan = self.process(key)["course_preview"]
        self.assertFalse(plan["parent_required"])
        self.assertFalse(plan["parent_phone_available"])
        self.assertEqual(plan["parent_account_row_count"], 0)
        final = self.process(self.send(key, parent_initial_password_mode=""))
        self.assertEqual(final["course_registration"]["enrolled_count"], 1)
        self.assertIsNone(Student.objects.get(name="학생만").parent_id)

    def test_sibling_parent_locked_before_existing_student_for_profile_edit_compatibility(self):
        sibling = self.seed()
        self.file = workbook([["기존", sibling.parent_phone, sibling.phone], ["동생", sibling.parent_phone, ""]])
        key = self.send()
        self.process(key)
        commit = self.send(key)
        with CaptureQueriesContext(connection) as queries:
            result = self.process(commit)
        self.assertEqual(result["course_registration"]["enrolled_count"], 2)
        self.assertEqual(Student.objects.get(name="동생").parent_id, sibling.parent_id)
        if connection.vendor == "postgresql":
            locks = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]
            user_lock = next(i for i, sql in enumerate(locks) if f'FROM "{get_user_model()._meta.db_table}"' in sql)
            student_lock = next(i for i, sql in enumerate(locks) if f'FROM "{Student._meta.db_table}"' in sql)
            self.assertLess(user_lock, student_lock)

    def test_review_and_private_result_are_owner_only_on_all_job_routes(self):
        from apps.core.views.job_progress import JobProgressView as CoreProgress
        from apps.domains.ai.views.job_progress_view import JobProgressView
        from apps.domains.ai.views.job_status_view import JobStatusView
        from apps.domains.enrollment.views import EnrollmentViewSet

        other = self.staff("other-operator")
        preview = self.send()
        self.process(preview)
        confirm = self.send(preview)
        self.process(confirm)
        views = [StudentViewSet.as_view({"get": "excel_job_status"}),
                 EnrollmentViewSet.as_view({"get": "excel_job_status"}),
                 JobProgressView.as_view(), JobStatusView.as_view(), CoreProgress.as_view()]
        for key in (preview, confirm):
            cached = {"job_type": "excel_parsing", "status": "DONE"}
            for cache in (None, cached):
                with patch("apps.domains.ai.views.job_progress_view.get_job_status_from_redis", return_value=cache):
                    for view in views:
                        with self.subTest(job=key, cached=bool(cache), view=view.cls.__name__):
                            request = APIRequestFactory().get("/")
                            request.tenant = self.school
                            force_authenticate(request, user=other)
                            self.assertEqual(view(request, job_id=key).status_code, 404)
            request = APIRequestFactory().get("/")
            request.tenant = self.school
            force_authenticate(request, user=self.actor)
            self.assertEqual(views[0](request, job_id=key).status_code, 200)
