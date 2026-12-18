"""Shared database fixtures for clinic, progress and results integration tests."""

import datetime

from django.contrib.auth import get_user_model

from apps.core.models import Tenant, TenantMembership
from apps.domains.clinic.test_support import create_clinic_participant_fixture, create_clinic_session_fixture
from apps.domains.enrollment.test_support import create_enrollment_fixture
from apps.domains.lectures.test_support import create_lecture_fixture, create_session_fixture
from apps.domains.progress.models import ClinicLink
from apps.domains.students.test_support import create_student_fixture

User = get_user_model()


class ClinicTestMixin:
    """테스트 데이터 생성 helper. 각 테스트 클래스에서 mixin으로 사용."""

    def make_tenant(self, code="t_test", name="Test Academy"):
        return Tenant.objects.create(code=code, name=name)

    def make_user(self, username):
        return User.objects.create_user(username=username, password="test1234")

    def make_student(self, tenant, username_suffix, name="학생"):
        user = self.make_user(f"student_{username_suffix}_{tenant.code}")
        return create_student_fixture(
            tenant=tenant, user=user,
            ps_number=f"PS{username_suffix}",
            omr_code=f"OMR{username_suffix:0>4}"[:8],
            name=f"{name}_{username_suffix}",
            parent_phone=f"010-0000-{username_suffix:0>4}"[:13],
        )

    def make_lecture(self, tenant, title="수학", name="수학반", subject="math"):
        return create_lecture_fixture(
            tenant=tenant, title=f"{title}_{tenant.code}",
            name=name, subject=subject,
        )

    def make_lecture_session(self, lecture, order=1, title="1차시"):
        return create_session_fixture(
            lecture=lecture, order=order, title=title,
        )

    def make_enrollment(self, tenant, student, lecture, status="ACTIVE"):
        return create_enrollment_fixture(
            tenant=tenant, student=student, lecture=lecture, status=status,
        )

    def make_clinic_session(self, tenant, date=None, start_time=None,
                            location="101호", max_participants=10):
        return create_clinic_session_fixture(
            tenant=tenant,
            date=date or datetime.date.today(),
            start_time=start_time or datetime.time(14, 0),
            location=location,
            max_participants=max_participants,
        )

    def make_clinic_link(self, enrollment, lecture_session, tenant=None,
                         reason="AUTO_FAILED", source_type="exam", source_id=1,
                         is_auto=True, cycle_no=1):
        return ClinicLink.objects.create(
            tenant=tenant or enrollment.tenant,
            enrollment=enrollment,
            session=lecture_session,
            reason=reason,
            source_type=source_type,
            source_id=source_id,
            is_auto=is_auto,
            cycle_no=cycle_no,
        )

    def make_participant(self, tenant, clinic_session, student,
                         enrollment=None, status="booked", source="manual"):
        return create_clinic_participant_fixture(
            tenant=tenant,
            session=clinic_session,
            student=student,
            enrollment=enrollment,
            status=status,
            source=source,
        )

    def setup_full_tenant(self, code, student_count=1):
        """tenant + lecture + session + students + enrollments 한 번에 생성"""
        tenant = self.make_tenant(code=code, name=f"Academy {code}")
        lecture = self.make_lecture(tenant, title=f"수학_{code}")
        lec_session = self.make_lecture_session(lecture, order=1)
        clinic_session = self.make_clinic_session(tenant)

        students = []
        enrollments = []
        for i in range(1, student_count + 1):
            s = self.make_student(tenant, f"{code}_{i}")
            e = self.make_enrollment(tenant, s, lecture)
            students.append(s)
            enrollments.append(e)

        return {
            "tenant": tenant,
            "lecture": lecture,
            "lec_session": lec_session,
            "clinic_session": clinic_session,
            "students": students,
            "enrollments": enrollments,
        }


class ClinicAPITestMixin(ClinicTestMixin):
    """API 테스트용 helper — 인증+tenant 설정."""

    def setup_api_tenant(self, code, student_count=1):
        """tenant + admin user + TenantMembership + force_authenticate."""
        data = self.setup_full_tenant(code, student_count=student_count)
        for student in data["students"]:
            student.user.tenant = data["tenant"]
            student.user.save(update_fields=["tenant"])
            TenantMembership.ensure_active(
                tenant=data["tenant"],
                user=student.user,
                role="student",
            )
        admin_user = self.make_user(f"admin_{code}")
        admin_user.is_staff = True
        admin_user.tenant = data["tenant"]
        admin_user.save()
        TenantMembership.objects.create(
            user=admin_user, tenant=data["tenant"],
            role="admin", is_active=True,
        )
        data["admin_user"] = admin_user
        return data

    def _headers(self, tenant):
        return {"HTTP_HOST": "localhost", "HTTP_X_TENANT_CODE": tenant.code}
