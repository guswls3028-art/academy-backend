# PATH: apps/domains/attendance/tests/test_bulk_create_tenant_isolation.py
"""
attendance bulk_create 테넌트 검증 증명 테스트

- 다른 테넌트 student_id 전송 → 400 (거부)
- 같은 테넌트 student_id → 201 (정상 생성)
- 다른 테넌트 session_id → 404 (거부)
"""
from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models.tenant import Tenant
from apps.core.models.tenant_membership import TenantMembership
from apps.domains.attendance.models import Attendance
from apps.domains.attendance.serializers import AttendanceSerializer
from apps.domains.enrollment.models import Enrollment
from apps.domains.students.models import Student
from apps.domains.lectures.models import Lecture, Session
from apps.domains.attendance.views import AttendanceViewSet

User = get_user_model()


class TestBulkCreateTenantIsolation(TestCase):

    def setUp(self):
        self.factory = APIRequestFactory()
        self.tenant_a = Tenant.objects.create(name="A", code="testa", is_active=True)
        self.tenant_b = Tenant.objects.create(name="B", code="testb", is_active=True)

        # Tenant A admin
        self.admin_a = User.objects.create_user(
            username="t_a_adm", password="test1234",
            tenant=self.tenant_a, is_staff=True, name="AdminA",
        )
        TenantMembership.ensure_active(tenant=self.tenant_a, user=self.admin_a, role="owner")

        # Tenant A student
        self.user_a = User.objects.create_user(
            username="t_a_stu", password="test1234",
            tenant=self.tenant_a, name="StudentA",
        )
        self.student_a = Student.objects.create(
            tenant=self.tenant_a, user=self.user_a,
            ps_number="A001", name="StudentA",
            phone="01011110000", parent_phone="01022220000", omr_code="11110000",
        )

        # Tenant B student
        self.user_b = User.objects.create_user(
            username="t_b_stu", password="test1234",
            tenant=self.tenant_b, name="StudentB",
        )
        self.student_b = Student.objects.create(
            tenant=self.tenant_b, user=self.user_b,
            ps_number="B001", name="StudentB",
            phone="01033330000", parent_phone="01044440000", omr_code="33330000",
        )

        # Tenant A lecture + session
        self.lecture_a = Lecture.objects.create(tenant=self.tenant_a, name="강의A")
        self.session_a = Session.objects.create(lecture=self.lecture_a, order=1)

        # Tenant B lecture + session
        self.lecture_b = Lecture.objects.create(tenant=self.tenant_b, name="강의B")
        self.session_b = Session.objects.create(lecture=self.lecture_b, order=1)

    def _call(self, tenant, user, data):
        request = self.factory.post("/api/v1/attendance/bulk_create/", data=data, format="json")
        force_authenticate(request, user=user)
        request.tenant = tenant
        view = AttendanceViewSet.as_view({"post": "bulk_create"})
        return view(request)

    def test_lossy_ids_cannot_register_a_different_student_or_session(self):
        for session_id, student_id in (
            (self.session_a.pk + 0.5, self.student_a.pk),
            (self.session_a.pk, self.student_a.pk + 0.5),
            (True, self.student_a.pk), (self.session_a.pk, False),
            (self.session_a.pk, "1_0"), (self.session_a.pk, 2**63),
        ):
            with self.subTest(session=session_id, student=student_id):
                response = self._call(self.tenant_a, self.admin_a, {
                    "session": session_id, "students": [self.student_a.pk, student_id],
                })
                self.assertEqual(response.status_code, 400)
                self.assertFalse(Enrollment.objects.filter(tenant=self.tenant_a).exists())

    def test_roster_targets_are_batched_and_repeat_ids_preserve_response_order(self):
        exam = apps.get_model("exams", "Exam").objects.create(tenant=self.tenant_a, title="Exam")
        exam.sessions.add(self.session_a)
        homework = apps.get_model("homework_results", "Homework").objects.create(
            tenant=self.tenant_a, session=self.session_a, title="Assignment",
        )
        students = [self.student_a.pk]
        for n in range(2, 6):
            user = User.objects.create_user(username=f"additional-{n}", tenant=self.tenant_a)
            students.append(Student.objects.create(
                tenant=self.tenant_a, user=user, name=f"Student {n}",
                ps_number=f"A00{n}", omr_code=f"{n:08d}",
            ).pk)
        payload = {"session": str(self.session_a.pk), "students": [*students, str(students[0])]}
        inserts = []
        for attempt in range(2):
            if attempt:
                payload["students"].reverse()
            with CaptureQueriesContext(connection) as queries:
                response = self._call(self.tenant_a, self.admin_a, payload)
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(len(response.data), 6)
            self.assertEqual([r["student_id"] for r in response.data], list(map(int, payload["students"])))
            self.assertEqual(response.data[0]["id"], response.data[-1]["id"])
            # Rechecking students, locking enrollments with their relations
            # and reading the lecture fee rules must be bounded per batch.
            for model, limit in (
                (Student, 3),
                (apps.get_model("fees", "FeeTemplate"), 1),
            ):
                table = connection.ops.quote_name(model._meta.db_table)
                self.assertLessEqual(sum(f"FROM {table}" in q["sql"] for q in queries), limit, table)
            enrollment_table = connection.ops.quote_name(Enrollment._meta.db_table)
            student_table = connection.ops.quote_name(Student._meta.db_table)
            if attempt:
                reads = [q["sql"] for q in queries if f"FROM {enrollment_table}" in q["sql"]]
                self.assertEqual(len(reads), 2)
                self.assertIn("ORDER BY", reads[0])
                if connection.features.has_select_for_update:
                    self.assertTrue(all("FOR UPDATE" in query for query in reads))
            self.assertEqual(sum(
                f"FROM {enrollment_table}" in q["sql"] and f"JOIN {student_table}" in q["sql"]
                for q in queries
            ), 1)
            inserts.append(sum(
                "INSERT" in query["sql"] and '"homework_assignment"' in query["sql"]
                for query in queries
            ))
        self.assertEqual(exam.exam_enrollments.count(), 5)
        self.assertEqual(homework.assignments.count(), 5)
        self.assertEqual(inserts, [1, 0])  # An unchanged roster must not reassign removed work.

    def test_same_tenant_student_accepted(self):
        """같은 테넌트 학생 → 201 정상 생성."""
        resp = self._call(self.tenant_a, self.admin_a, {
            "session": self.session_a.id,
            "students": [self.student_a.id],
        })
        self.assertEqual(resp.status_code, 201, f"응답: {resp.data}")
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(resp.data[0]["status"], "UNSET")
        self.assertEqual(
            Attendance.objects.get(
                tenant=self.tenant_a,
                session=self.session_a,
                enrollment__student=self.student_a,
            ).status,
            "UNSET",
        )

    def test_same_roster_request_is_idempotent(self):
        """같은 학생을 같은 차시에 반복 등록해도 로스터/출결은 1개만 유지된다."""
        first = self._call(self.tenant_a, self.admin_a, {
            "session": self.session_a.id,
            "students": [self.student_a.id],
        })
        second = self._call(self.tenant_a, self.admin_a, {
            "session": self.session_a.id,
            "students": [self.student_a.id],
        })

        self.assertEqual(first.status_code, 201, f"응답: {first.data}")
        self.assertEqual(second.status_code, 201, f"응답: {second.data}")
        self.assertEqual(
            Enrollment.objects.filter(
                tenant=self.tenant_a,
                student=self.student_a,
                lecture=self.lecture_a,
            ).count(),
            1,
        )
        self.assertEqual(
            Attendance.objects.filter(
                tenant=self.tenant_a,
                session=self.session_a,
                enrollment__student=self.student_a,
            ).count(),
            1,
        )

    def test_malformed_student_id_rejected_without_side_effects(self):
        """숫자가 아닌 student id는 500이 아니라 400으로 거부된다."""
        resp = self._call(self.tenant_a, self.admin_a, {
            "session": self.session_a.id,
            "students": ["bad-id"],
        })

        self.assertEqual(resp.status_code, 400, f"응답: {resp.data}")
        self.assertIn("학생 ID", str(resp.data))
        self.assertFalse(
            Enrollment.objects.filter(
                tenant=self.tenant_a,
                lecture=self.lecture_a,
            ).exists()
        )

    def test_malformed_session_id_rejected_without_side_effects(self):
        """숫자가 아닌 session id는 500이 아니라 400으로 거부된다."""
        resp = self._call(self.tenant_a, self.admin_a, {
            "session": "bad-session",
            "students": [self.student_a.id],
        })

        self.assertEqual(resp.status_code, 400, f"응답: {resp.data}")
        self.assertIn("session", str(resp.data))
        self.assertFalse(
            Enrollment.objects.filter(
                tenant=self.tenant_a,
                lecture=self.lecture_a,
            ).exists()
        )

    def test_other_tenant_student_rejected(self):
        """다른 테넌트 학생 ID → 400 거부."""
        resp = self._call(self.tenant_a, self.admin_a, {
            "session": self.session_a.id,
            "students": [self.student_b.id],  # Tenant B 학생
        })
        self.assertEqual(resp.status_code, 400, f"응답: {resp.data}")
        self.assertIn("속하지 않는", str(resp.data))

    def test_mixed_tenant_students_rejected(self):
        """혼합 (같은 + 다른 테넌트) → 400 거부 (전체 거부)."""
        resp = self._call(self.tenant_a, self.admin_a, {
            "session": self.session_a.id,
            "students": [self.student_a.id, self.student_b.id],
        })
        self.assertEqual(resp.status_code, 400)

    def test_deleted_same_tenant_student_rejected(self):
        """같은 테넌트라도 soft-deleted 학생은 출결 roster 대상이 아니다."""
        self.student_a.deleted_at = timezone.now()
        self.student_a.save(update_fields=["deleted_at", "updated_at"])

        resp = self._call(self.tenant_a, self.admin_a, {
            "session": self.session_a.id,
            "students": [self.student_a.id],
        })

        self.assertEqual(resp.status_code, 400, f"응답: {resp.data}")
        self.assertIn(str(self.student_a.id), str(resp.data))

    def test_other_tenant_session_rejected(self):
        """다른 테넌트 세션 ID → 404."""
        resp = self._call(self.tenant_a, self.admin_a, {
            "session": self.session_b.id,  # Tenant B 세션
            "students": [self.student_a.id],
        })
        self.assertEqual(resp.status_code, 404)

    def test_serializer_fk_querysets_are_tenant_scoped(self):
        active_enrollment = Enrollment.objects.create(
            tenant=self.tenant_a,
            student=self.student_a,
            lecture=self.lecture_a,
            status="ACTIVE",
        )
        deleted_user = User.objects.create_user(
            username="t_a_deleted_stu",
            password="test1234",
            tenant=self.tenant_a,
            name="DeletedStudent",
        )
        deleted_student = Student.objects.create(
            tenant=self.tenant_a,
            user=deleted_user,
            ps_number="A002",
            name="DeletedStudent",
            phone="01055550000",
            parent_phone="01066660000",
            omr_code="55550000",
            deleted_at=timezone.now(),
        )
        deleted_enrollment = Enrollment.objects.create(
            tenant=self.tenant_a,
            student=deleted_student,
            lecture=self.lecture_a,
            status="ACTIVE",
        )
        foreign_enrollment = Enrollment.objects.create(
            tenant=self.tenant_b,
            student=self.student_b,
            lecture=self.lecture_b,
            status="ACTIVE",
        )

        request = self.factory.get("/api/v1/lectures/attendance/")
        request.tenant = self.tenant_a
        serializer = AttendanceSerializer(context={"request": request})

        enrollment_ids = set(serializer.fields["enrollment_id"].queryset.values_list("id", flat=True))
        session_ids = set(serializer.fields["session"].queryset.values_list("id", flat=True))

        self.assertIn(active_enrollment.id, enrollment_ids)
        self.assertNotIn(deleted_enrollment.id, enrollment_ids)
        self.assertNotIn(foreign_enrollment.id, enrollment_ids)
        self.assertIn(self.session_a.id, session_ids)
        self.assertNotIn(self.session_b.id, session_ids)
