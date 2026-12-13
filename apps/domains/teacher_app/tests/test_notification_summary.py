from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models.tenant import Tenant
from apps.core.models.tenant_membership import TenantMembership
from apps.domains.community.models import PostEntity, PostReply
from apps.domains.students.models import Student
from apps.domains.teacher_app.views import NotificationSummaryView


User = get_user_model()


class TestTeacherNotificationSummary(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.tenant = Tenant.objects.create(name="TeacherApp", code="teacher_app_sum", is_active=True)
        self.staff = User.objects.create_user(
            username="teacher_app_staff",
            password="pw1234",
            tenant=self.tenant,
            name="선생님",
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=self.staff, role="teacher")
        self.student_user = User.objects.create_user(
            username="teacher_app_student",
            password="pw1234",
            tenant=self.tenant,
            name="학생",
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=self.student_user, role="student")
        self.student = Student.objects.create(
            tenant=self.tenant,
            user=self.student_user,
            ps_number="TAS001",
            omr_code="11112222",
            name="학생",
            phone="01011112222",
            parent_phone="01033334444",
        )

    def _call(self):
        request = self.factory.get("/api/v1/teacher-app/notifications/summary/")
        request.tenant = self.tenant
        force_authenticate(request, user=self.staff)
        return NotificationSummaryView.as_view()(request)

    def test_summary_ignores_deleted_authors_until_restored_and_skips_staff_questions(self):
        from django.apps import apps
        for kind in ("qna", "counsel"):
            PostEntity.objects.create(tenant=self.tenant, post_type=kind, title="질문", content="c",
                                      created_by=self.student, author_role="student", status="published")
        apps.get_model("clinic", "SessionParticipant").objects.create(
            tenant=self.tenant, student=self.student, status="pending", requested_date=timezone.localdate(),
        )
        Student.objects.filter(pk=self.student.pk).update(deleted_at=timezone.now())
        hidden = self._call()
        self.assertEqual(hidden.status_code, 200)
        self.assertEqual(hidden.data["total"], 0)
        Student.objects.filter(pk=self.student.pk).update(deleted_at=None)
        PostEntity.objects.create(tenant=self.tenant, post_type="qna", title="내부", content="c",
                                  author_role="staff", status="published")
        visible = self._call()
        self.assertEqual(visible.data, {"total": 3, "qna_pending": 1, "counsel_pending": 1,
                                        "clinic_pending": 1, "registration_pending": 0})

    def test_self_registration_policy_hides_only_the_unactionable_count(self):
        from django.apps import apps
        registration = apps.get_model("students", "StudentRegistrationRequest").objects.create(
            tenant=self.tenant, name="신청자", status="pending",
        )
        self.assertEqual(self._call().data["registration_pending"], 1)
        self.tenant.code = "tchul"
        self.assertEqual(self._call().data["registration_pending"], 0)
        registration.refresh_from_db()
        self.assertEqual(registration.status, "pending")

    def test_summary_counts_only_unanswered_student_requests(self):
        PostEntity.objects.create(
            tenant=self.tenant,
            post_type="qna",
            title="학생 질문",
            content="c",
            created_by=self.student,
            author_role="student",
            status="published",
        )
        answered_qna = PostEntity.objects.create(
            tenant=self.tenant,
            post_type="qna",
            title="답변 완료 질문",
            content="c",
            created_by=self.student,
            author_role="student",
            status="published",
        )
        PostReply.objects.create(
            tenant=self.tenant,
            post=answered_qna,
            content="답변",
            author_role="staff",
        )
        PostEntity.objects.create(
            tenant=self.tenant,
            post_type="counsel",
            title="학생 상담",
            content="c",
            created_by=self.student,
            author_role="student",
            status="published",
        )
        PostEntity.objects.create(
            tenant=self.tenant,
            post_type="counsel",
            title="내부 상담 메모",
            content="c",
            author_role="staff",
            category_label="teacher_internal_memo",
            status="published",
        )

        response = self._call()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["qna_pending"], 1)
        self.assertEqual(response.data["counsel_pending"], 1)
        self.assertEqual(response.data["total"], 2)
