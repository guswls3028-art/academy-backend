from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from openpyxl import Workbook
from rest_framework.test import APIRequestFactory, force_authenticate

from academy.application.services.excel_parsing_service import parse_student_excel_file
from apps.core.models import Program, Tenant
from apps.core.services.jsw_academy import TENANT_CODE, TENANT_ID, jsw_enabled
from apps.domains.clinic.views.participant_views import _send_clinic_notification
from apps.domains.enrollment.models import EnrollmentNoticeRecipient
from apps.domains.enrollment.services import lecture_enroll_from_excel_rows
from apps.domains.enrollment.test_support import create_enrollment_fixture
from apps.domains.lectures.test_support import create_lecture_fixture
from apps.domains.messaging.serializers import SendMessageRequestSerializer
from apps.domains.messaging.services.notification_service import send_event_notification
from apps.domains.messaging.services.recipients import resolve_student_message_recipients
from apps.domains.messaging.tests.test_messaging_service import _make_config
from apps.domains.students.models import Student, StudentRegistrationRequest
from apps.domains.students.services.lifecycle import soft_delete_student
from apps.domains.students.services.registration_approval import resolve_deleted_registration_request
from apps.domains.students.services.account_notice import dispatch_pending_account_notice
from apps.domains.students.services.import_students import import_students_from_rows
from apps.domains.students.services.profile import StudentProfileUpdateError, update_student_profile
from apps.domains.students.tests.test_student_identity_convergence import make_admin
from apps.domains.students.views.registration_views import RegistrationRequestViewSet
from apps.domains.students.views.student_views import StudentViewSet
from apps.support.enrollment.registration_notices import register_with_notices
from apps.support.messaging.student_dependencies import assert_current_delivery_contact


@override_settings(CACHES={"default": {
    "BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "jsw-contact-tests",
}})
class StudentFirstContactTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.tenant = Tenant.objects.create(
            pk=TENANT_ID, name="검증", code=TENANT_CODE, is_active=True,
            student_registration_auto_approve=True, account_password_policy={"parent_mode": "phone_last4"},
        )
        Program.objects.get_or_create(tenant=self.tenant)
        self.admin = make_admin(self.tenant)
        self.factory = APIRequestFactory()

    def create(self, **contacts):
        request = self.factory.post("/students/", {
            "name": "동명이인", "initial_password": "test1234", "school_type": "HIGH", "grade": 1, **contacts,
        }, format="json")
        force_authenticate(request, user=self.admin)
        request.tenant = self.tenant
        return StudentViewSet.as_view({"post": "create"})(request)

    def signup(self, **contacts):
        request = self.factory.post("/students/registration_requests/", {
            "name": "동명이인", "initial_password": "test1234", "password_confirmation": "test1234",
            "school_type": "HIGH", "grade": 1, "high_school": "검증고", "origin_middle_school": "검증중",
            "address": "서울", "gender": "M", **contacts,
        }, format="json")
        request.tenant = self.tenant
        return RegistrationRequestViewSet.as_view({"post": "create"})(request)

    def edit(self, student, **data):
        request = self.factory.patch("/students/", data, format="json")
        force_authenticate(request, user=self.admin)
        request.tenant = self.tenant
        return StudentViewSet.as_view({"patch": "partial_update"})(request, pk=student.pk)

    def test_admin_requires_device_or_explicit_no_phone_and_preserves_distinct_identities(self):
        for bad in ({}, {"parent_phone": "01011112222"}, {"phone": "01000000000"},
                    {"phone": "01011112222", "parent_phone": "01011112222"},
                    {"phone": "01011112222", "no_phone": True}, {"no_phone": True}):
            self.assertEqual(self.create(**bad).status_code, 400, bad)
        response = self.create(phone="010-1111-2222")
        self.assertEqual(response.status_code, 201, response.data)
        student = Student.objects.get(tenant=self.tenant)
        self.assertEqual((student.phone, student.user.phone, student.ps_number), ("01011112222",) * 3)
        self.assertEqual((student.parent_phone, student.parent_id, student.uses_identifier), ("", None, False))
        self.assertTrue(student.user.check_password("test1234"))
        response = self.create(parent_phone="01055556666", no_phone=True)
        self.assertEqual(response.status_code, 201, response.data)
        student = Student.objects.get(pk=response.data["id"])
        self.assertTrue(student.uses_identifier)
        self.assertIsNone(student.phone)
        self.assertFalse(student.user.phone)
        self.assertEqual((student.omr_code, student.parent.phone), ("55556666", "01055556666"))

    def test_signup_approval_and_homonyms(self):
        self.assertEqual(self.signup(parent_phone="01055556666").status_code, 400)
        for contacts in ({"phone": "01011112222"}, {"phone": "01033334444"},
                         {"no_phone": True, "parent_phone": "01055556666"}):
            response = self.signup(**contacts)
            self.assertEqual(response.status_code, 200, response.data)
            student = Student.objects.get(pk=response.data["id"])
            self.assertTrue(student.user.check_password("test1234"))
            self.assertEqual(student.parent_phone, contacts.get("parent_phone", ""))
        self.assertEqual(self.signup(phone="01011112222").status_code, 409)

    @patch("apps.domains.messaging.policy.send_alimtalk_via_owner", return_value=True)
    def test_staff_unlink_does_not_mutate_sibling_and_self_service_cannot_unlink(self, notify):
        for phone in ("01011112222", "01033334444"):
            self.assertEqual(self.create(name=phone, phone=phone, parent_phone="01055556666").status_code, 201)
        first, second = Student.objects.filter(tenant=self.tenant).order_by("pk")
        with self.assertRaises(StudentProfileUpdateError):
            update_student_profile(student=first, tenant=self.tenant, data={"parent_phone": ""},
                                   allow_parent_phone_change=False)
        self.assertEqual(self.edit(first, phone="").status_code, 400)
        response = self.edit(first, parent_phone="")
        self.assertEqual(response.status_code, 200, response.data)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.parent_id, first.parent_phone), (None, ""))
        self.assertEqual(second.parent.phone, "01055556666")
        self.assertEqual(self.edit(first, phone="", no_phone=True).status_code, 400)
        self.assertEqual(self.edit(first, phone="", no_phone=True, parent_phone="01077778888").status_code, 200)
        first.refresh_from_db()
        self.assertTrue(first.uses_identifier)
        self.assertFalse(first.user.phone)
        notify.assert_not_called()

    def test_excel_and_json_import_no_name_only_match(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["학생명", "학생 전화번호", "학부모 전화번호"])
        sheet.append(["동명이인", "01011112222", ""])
        sheet.append(["동명이인", "01033334444", ""])
        sheet.append(["예외", "", "01055556666"])
        sheet.append(["오류", "", ""])
        sheet.append(["오류", "123", "01055556666"])
        with TemporaryDirectory() as folder:
            path = Path(folder) / "test.xlsx"
            workbook.save(path)
            errors = []
            rows, _ = parse_student_excel_file(str(path), student_first=True, validation_errors_out=errors)
        self.assertEqual(len(errors), 2, errors)
        result = import_students_from_rows(
            tenant_id=self.tenant.pk, students_data=rows, initial_password="test1234",
            parent_initial_password_mode="phone_last4",
        )
        self.assertEqual(result["created"], 3, result)
        self.assertEqual(Student.objects.filter(tenant=self.tenant, parent_phone="", parent=None).count(), 2)
        with_guardian = Student.objects.get(tenant=self.tenant, parent_phone="01055556666")
        self.assertTrue(with_guardian.parent.user.check_password("6666"))
        request = self.factory.post("/students/bulk_create/", {
            "students": [{"name": "신규", "phone": "01077778888"},
                         {"name": "미소지", "no_phone": True, "parent_phone": "01099991111"}],
            "initial_password": "test1234",
        }, format="json")
        force_authenticate(request, user=self.admin)
        request.tenant = self.tenant
        response = StudentViewSet.as_view({"post": "bulk_create"})(request)
        self.assertEqual(response.data.get("created"), 2, response.data)

    def test_lecture_excel_with_only_student_numbers_enrolls_exact_name_and_phone(self):
        self.create(phone="01011112222")
        self.create(phone="01033334444")
        lecture = create_lecture_fixture(tenant=self.tenant, title="수강", name="수강", subject="MATH")
        workbook = Workbook()
        workbook.active.append(["학생명", "학생 전화번호"])
        workbook.active.append(["동명이인", "01011112222"])
        workbook.active.append(["동명이인", "01033334444"])
        workbook.active.append(["타인", "01033334444"])
        with TemporaryDirectory() as folder:
            path = Path(folder) / "enroll.xlsx"
            workbook.save(path)
            rows, _ = parse_student_excel_file(str(path), student_first=True, validate_profile=False)
        result = lecture_enroll_from_excel_rows(tenant_id=self.tenant.pk, lecture_id=lecture.pk, students_data=rows)
        self.assertEqual(result["enrolled_count"], 2, result)
        self.assertEqual(result["not_found_students_count"], 1, result)

    def test_deleted_signup_match_requires_exact_student_phone_and_staff_resolution(self):
        self.create(phone="01011112222")
        student = Student.objects.get(tenant=self.tenant)
        soft_delete_student(student, tenant=self.tenant)
        self.assertEqual(self.signup(phone="01011112222").status_code, 409)
        pending = StudentRegistrationRequest.objects.get(tenant=self.tenant)
        result = resolve_deleted_registration_request(
            tenant=self.tenant, registration_id=pending.pk, student_id=student.pk,
        )
        self.assertEqual(result.student.pk, student.pk)
        student.refresh_from_db()
        self.assertIsNone(student.deleted_at)
        self.assertEqual(student.user.phone, "01011112222")
        self.assertIsNone(student.parent_id)

    @patch("apps.domains.clinic.views.participant_views.send_clinic_event_notification", return_value=True)
    def test_automatic_clinic_notification_keeps_teacher_and_explicit_parent(self, send):
        self.create(phone="01011112222", parent_phone="01033334444")
        student = Student.objects.get(tenant=self.tenant)
        _send_clinic_notification(self.tenant, student, "clinic_reservation_created", {"_booking_teacher_id": 5})
        self.assertEqual([call.kwargs["send_to"] for call in send.call_args_list], ["student", "clinic_teacher"])
        _send_clinic_notification(self.tenant, student, "clinic_cancelled", send_to="parent")
        self.assertEqual(send.call_args.kwargs["send_to"], "parent")
        send.reset_mock()
        student.phone = None
        student.uses_identifier = True
        _send_clinic_notification(self.tenant, student, "clinic_cancelled", send_to="both")
        self.assertEqual([call.kwargs["send_to"] for call in send.call_args_list], ["student"])

    def test_manual_default_explicit_parent_worker_recheck_and_other_tenants(self):
        self.create(phone="01011112222", parent_phone="01033334444")
        self.create(no_phone=True, parent_phone="01055556666")
        self.create(phone="01077778888")
        ids = list(Student.objects.filter(tenant=self.tenant).order_by("pk").values_list("pk", flat=True))
        other = Tenant.objects.create(name="기타", code="other")
        Program.objects.get_or_create(tenant=other, defaults={"feature_flags": {"jsw_academy": True}})
        self.assertFalse(jsw_enabled(other))
        for tenant, expected in ((self.tenant, "student"), (other, "parent")):
            ser = SendMessageRequestSerializer(data={"student_ids": ids, "raw_body": "안내", "block_category": "notice"}, context={"tenant": tenant})
            self.assertTrue(ser.is_valid(), ser.errors)
            self.assertEqual(ser.validated_data["send_to"], expected)
        for target, expected in (("student", ["01011112222", "01055556666", "01077778888"]),
                                 ("parent", ["01033334444", "01055556666", ""])):
            rows = resolve_student_message_recipients(self.tenant, ids, send_to=target)
            self.assertEqual([row.phone for row in rows], expected)
        payload = {"target_type": "student", "target_id": ids[1], "to": "01055556666"}
        assert_current_delivery_contact(payload, business_tenant_id=self.tenant.pk)
        Student.objects.filter(tenant=self.tenant, pk=ids[1]).update(phone="01000001111", uses_identifier=False)
        for tenant in (self.tenant, other):
            with self.assertRaisesRegex(ValueError, "recipient_contact_changed"):
                assert_current_delivery_contact(payload, business_tenant_id=tenant.pk)
        self.tenant = other
        self.admin = make_admin(other)
        self.assertEqual(self.create(phone="01012345555").status_code, 400)

    def test_enrollment_skips_auto_parent_but_accepts_staff_choice(self):
        self.create(phone="01011112222", parent_phone="01033334444")
        self.create(no_phone=True, parent_phone="01055556666")
        students = list(Student.objects.filter(tenant=self.tenant))
        lecture = create_lecture_fixture(tenant=self.tenant, title="수강", name="수강", subject="MATH")
        for student_mode, parent_mode, queued in (("auto", "auto", "student"), ("skip", "send", "parent")):
            batch = register_with_notices(
                tenant=self.tenant, actor_id=self.admin.pk, lecture=lecture.pk, students=[s.pk for s in students],
                request_id=uuid4(), student_notice=student_mode, parent_notice=parent_mode,
            )
            receipts = EnrollmentNoticeRecipient.objects.filter(registration=batch)
            self.assertEqual(list(receipts.filter(status="queued").values_list("role", flat=True)), [queued] * 2)

    @patch("apps.domains.messaging.policy.get_owner_tenant_id", return_value=1)
    @patch("apps.domains.messaging.selectors.get_auto_send_config", return_value=_make_config("registration_approved_student"))
    @patch("apps.domains.messaging.services.registration_service._dispatch_registration_durably", return_value=True)
    @patch("apps.support.students.account_notice_dependencies.active_student_enrollment_exists", return_value=True)
    def test_pending_first_notice_only_sends_student_template(self, active, dispatch, config, owner):
        self.create(phone="01011112222", parent_phone="01033334444")
        self.create(no_phone=True, parent_phone="01055556666")
        for student in Student.objects.filter(tenant=self.tenant).order_by("pk"):
            result = dispatch_pending_account_notice(student_id=student.pk)
            self.assertEqual(result["enqueued"], 1)
            self.assertEqual(dispatch.call_args.kwargs["to"], student.phone or student.parent_phone)
            self.assertEqual(dispatch.call_args.kwargs["event_type"], "registration_approved_student")
            self.assertEqual(dispatch_pending_account_notice(student_id=student.pk)["status"], "skip")
        self.assertEqual(dispatch.call_count, 2)

    @patch("apps.domains.messaging.policy.get_owner_tenant_id", return_value=1)
    @patch("apps.domains.messaging.selectors.get_auto_send_config", return_value=_make_config("registration_approved_student"))
    @patch("apps.domains.messaging.services.registration_service._dispatch_registration_durably", return_value=True)
    def test_legacy_first_enrollment_rechecks_guardian_student_and_enrollment(self, dispatch, config, owner):
        self.create(no_phone=True, parent_phone="01055556666")
        student = Student.objects.get(tenant=self.tenant)
        lecture = create_lecture_fixture(tenant=self.tenant, title="기본 수강", name="기본 수강", subject="MATH")
        enrollment = create_enrollment_fixture(tenant=self.tenant, lecture=lecture, student=student, status="ACTIVE")
        result = dispatch_pending_account_notice(student_id=student.pk)
        self.assertEqual(result["enqueued"], 1)
        payload = dispatch.call_args.kwargs
        self.assertEqual(payload["to"], "01055556666")
        self.assertFalse(payload["domain_object_id"])

        def check(**changes):
            assert_current_delivery_contact({**payload, **changes}, business_tenant_id=self.tenant.pk)

        check()
        for target in ("parent:1", "student:", "student:9223372036854775808", "student:999999"):
            with self.assertRaisesRegex(ValueError, "recipient_contact_changed"):
                check(target_id=target)
        # An ordinary account change may legitimately precede the first enrollment.
        check(source_use_case="students.registration_approved.student", target_id="student:999999")
        for updates in (dict(parent_phone="01033334444"), dict(phone="01011112222", uses_identifier=False)):
            Student.objects.filter(tenant=self.tenant, pk=student.pk).update(**updates)
            with self.assertRaisesRegex(ValueError, "recipient_contact_changed"):
                check()
        check(to="01011112222")
        enrollment.status = "INACTIVE"
        enrollment.save(update_fields=["status"])
        with self.assertRaisesRegex(ValueError, "recipient_contact_changed"):
            check(to="01011112222")
        self.assertEqual(dispatch.call_count, 1)

    @patch("apps.domains.messaging.policy.get_owner_tenant_id", return_value=1)
    @patch("apps.domains.messaging.policy.is_messaging_disabled", return_value=False)
    @patch("apps.domains.messaging.selectors.get_auto_send_config")
    @patch("apps.domains.messaging.scheduled.dispatch_notification_now", return_value=SimpleNamespace(status="pending"))
    def test_automatic_event_and_deliberate_parent(self, dispatch, config, disabled, owner):
        config.side_effect = lambda tid, trigger: _make_config(trigger, template_tenant_id=tid)
        self.create(phone="01011112222", parent_phone="01033334444")
        student = Student.objects.get(tenant=self.tenant)
        for kwargs, expected in (({}, "01011112222"), ({"send_to": "parent"}, "01033334444")):
            send_event_notification(tenant=self.tenant, trigger="check_in_complete", student=student, **kwargs)
            self.assertEqual(dispatch.call_args.kwargs["payload"]["to"], expected)
