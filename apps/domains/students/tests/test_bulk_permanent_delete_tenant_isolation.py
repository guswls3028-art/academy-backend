import threading
import unittest
import uuid
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

# PATH: apps/domains/students/tests/test_bulk_permanent_delete_tenant_isolation.py
"""
크로스테넌트 보호 증명 테스트 — bulk_permanent_delete

시나리오: User X가 Tenant A(학생), Tenant B(teacher Membership + Submission).
  Tenant A에서 영구삭제 시 Tenant B 데이터 보존 증명.
"""
from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.management import call_command
from django.db import close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from apps.core.models import PendingPasswordReset
from apps.core.models.tenant import Tenant
from apps.core.models.tenant_membership import TenantMembership
from apps.core.services.password import create_pending_password_reset
from apps.domains.enrollment.models import Enrollment
from apps.domains.fees.models import FeePayment, FeeTemplate, InvoiceItem, StudentFee, StudentInvoice
from apps.domains.lectures.models import Lecture
from apps.domains.lectures.models import Section, SectionAssignment
from apps.domains.parents.models import Parent
from apps.domains.clinic.models import SessionParticipant
from apps.domains.submissions.models import (
    OMRDetectedAnswer,
    OMRRecognitionRun,
    OMRStudentMatch,
    OmrUploadBatch,
    OmrUploadBatchItem,
    Submission,
    SubmissionMedia,
)
from apps.domains.students.models import Student, StudentSupportSession
from apps.domains.students.services import (
    StudentLifecycleError,
    permanently_delete_students,
    soft_delete_student,
)
from apps.domains.students.services.lifecycle import (
    PERMANENT_DELETE_ENROLLMENT_TENANT_PATHS,
    PERMANENT_DELETE_STUDENT_RELATIONS,
    PERMANENT_DELETE_SUBMISSION_RELATIONS,
)
from apps.domains.students.services.creation import create_student_account
from apps.domains.students.views import StudentViewSet
from apps.domains.video.models import (
    AccessMode,
    DirectVideoEntitlement,
    InactiveVideoEntitlement,
    Video,
    VideoComment,
)
from apps.support.students.lifecycle_dependencies import (
    delete_submission_storage_for_permanent_delete,
    process_pending_submission_storage_cleanup,
    submission_storage_reference_fields,
)

User = get_user_model()
StudentReportedScore = django_apps.get_model("results", "StudentReportedScore")
Exam = django_apps.get_model("exams", "Exam")
ExamResult = django_apps.get_model("results", "ExamResult")
SubmissionAnswer = django_apps.get_model("submissions", "SubmissionAnswer")
InventoryFile = django_apps.get_model("inventory", "InventoryFile")
InventoryFolder = django_apps.get_model("inventory", "InventoryFolder")
MatchupDocument = django_apps.get_model("matchup", "MatchupDocument")
WrongNotePDF = django_apps.get_model("results", "WrongNotePDF")
SubmissionStorageCleanupIntent = django_apps.get_model(
    "submissions",
    "SubmissionStorageCleanupIntent",
)
STORAGE_OBJECT_REFERENCE_FIELDS = submission_storage_reference_fields()


class TestPermanentDeleteInventoryNamespaceConcurrencyPostgres(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        if connection.vendor != "postgresql":
            raise unittest.SkipTest(
                "PostgreSQL is required for permanent-delete namespace lock verification."
            )
        super().setUpClass()

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_ps_rename_waits_for_delete_tenant_lock_and_preserves_new_owner_storage(
        self,
        delete_object_r2_storage,
    ):
        tenant = Tenant.objects.create(
            name="Permanent Delete Namespace Race",
            code="permanent-delete-namespace-race",
            is_active=True,
        )
        target_user = User.objects.create_user(
            username="delete-namespace-target",
            password="test1234",
            tenant=tenant,
        )
        target = Student.objects.create(
            tenant=tenant,
            user=target_user,
            ps_number="OWNED01",
            name="삭제 대상",
            omr_code="91000001",
        )
        TenantMembership.ensure_active(tenant=tenant, user=target_user, role="student")
        target.deleted_at = timezone.now()
        target.ps_number = f"_del_{target.id}_OWNED01"
        target.save(update_fields=["deleted_at", "ps_number"])

        owner_user = User.objects.create_user(
            username="delete-namespace-new-owner",
            password="test1234",
            tenant=tenant,
        )
        owner = Student.objects.create(
            tenant=tenant,
            user=owner_user,
            ps_number="OWNER02",
            name="신규 소유자",
            omr_code="91000002",
        )
        TenantMembership.ensure_active(tenant=tenant, user=owner_user, role="student")
        folder = InventoryFolder.objects.create(
            tenant=tenant,
            scope="student",
            student_ps=owner.ps_number,
            name="신규 소유자 파일",
        )
        object_key = (
            f"tenants/{tenant.id}/students/{owner.ps_number}/inventory/preserved.pdf"
        )
        inventory_file = InventoryFile.objects.create(
            tenant=tenant,
            scope="student",
            student_ps=owner.ps_number,
            folder=folder,
            display_name="보존.pdf",
            r2_key=object_key,
            original_name="preserved.pdf",
            size_bytes=47,
            content_type="application/pdf",
        )

        rename_started = threading.Event()
        rename_finished = threading.Event()
        rename_errors = []

        def rename_into_released_namespace():
            close_old_connections()
            try:
                thread_owner = Student.objects.get(pk=owner.pk)
                thread_owner.ps_number = "OWNED01"
                rename_started.set()
                thread_owner.save(update_fields=["ps_number"])
                rename_finished.set()
            except BaseException as exc:  # pragma: no cover - asserted below
                rename_errors.append(exc)
            finally:
                close_old_connections()

        rename_thread = threading.Thread(target=rename_into_released_namespace)
        with transaction.atomic():
            result = permanently_delete_students(
                tenant=tenant,
                student_ids=[target.id],
            )
            self.assertEqual(result.deleted_count, 1)
            rename_thread.start()
            self.assertTrue(rename_started.wait(timeout=5))
            self.assertFalse(
                rename_finished.wait(timeout=1),
                "PS rename crossed the tenant namespace lock before delete committed.",
            )

        rename_thread.join(timeout=10)
        self.assertFalse(rename_thread.is_alive())
        self.assertEqual(rename_errors, [])
        self.assertTrue(rename_finished.is_set())
        self.assertFalse(Student.objects.filter(pk=target.pk).exists())
        owner.refresh_from_db()
        folder.refresh_from_db()
        inventory_file.refresh_from_db()
        self.assertEqual(owner.ps_number, "OWNED01")
        self.assertEqual(folder.student_ps, "OWNED01")
        self.assertEqual(inventory_file.student_ps, "OWNED01")
        self.assertEqual(inventory_file.r2_key, object_key)
        self.assertFalse(
            SubmissionStorageCleanupIntent.objects.filter(object_key=object_key).exists()
        )
        delete_object_r2_storage.assert_not_called()

    def test_new_student_claim_waits_for_delete_namespace_decision(self):
        tenant = Tenant.objects.create(
            name="Permanent Delete Create Race",
            code="permanent-delete-create-race",
            is_active=True,
        )
        target_user = User.objects.create_user(
            username="delete-create-target",
            password="test1234",
            tenant=tenant,
        )
        target = Student.objects.create(
            tenant=tenant,
            user=target_user,
            ps_number="CREATE-RACE",
            name="삭제 대상",
            omr_code="92000001",
        )
        TenantMembership.ensure_active(tenant=tenant, user=target_user, role="student")
        target.ps_number = f"_del_{target.id}_CREATE-RACE"
        target.deleted_at = timezone.now()
        target.save(update_fields=["ps_number", "deleted_at"])

        create_started = threading.Event()
        create_finished = threading.Event()
        create_errors = []
        created_ids = []

        def create_replacement():
            close_old_connections()
            try:
                create_started.set()
                created = create_student_account(
                    tenant=tenant,
                    student_data={
                        "ps_number": "CREATE-RACE",
                        "name": "새 학생",
                        "phone": "01092000002",
                        "parent_phone": "",
                        "omr_code": "92000002",
                    },
                    password="test1234",
                ).student
                created_ids.append(created.id)
                create_finished.set()
            except BaseException as exc:  # pragma: no cover - asserted below
                create_errors.append(exc)
            finally:
                close_old_connections()

        create_thread = threading.Thread(target=create_replacement)
        with transaction.atomic():
            result = permanently_delete_students(
                tenant=tenant,
                student_ids=[target.id],
            )
            self.assertEqual(result.deleted_count, 1)
            create_thread.start()
            self.assertTrue(create_started.wait(timeout=5))
            self.assertFalse(
                create_finished.wait(timeout=1),
                "New Student claimed the original PS before delete committed.",
            )

        create_thread.join(timeout=10)
        self.assertFalse(create_thread.is_alive())
        self.assertEqual(create_errors, [])
        self.assertTrue(create_finished.is_set())
        self.assertEqual(len(created_ids), 1)
        self.assertTrue(
            Student.objects.filter(
                pk=created_ids[0],
                tenant=tenant,
                ps_number="CREATE-RACE",
            ).exists()
        )

    def test_existing_parent_user_create_finishes_before_permanent_delete(self):
        tenant = Tenant.objects.create(
            name="Parent User Delete Race",
            code="parent-user-delete-race",
            is_active=True,
        )
        parent_phone = "01095000001"
        shared_user = User.objects.create_user(
            username=f"p_{tenant.id}_{parent_phone}",
            password="test1234",
            tenant=tenant,
        )
        parent = Parent.objects.create(
            tenant=tenant,
            user=shared_user,
            name="공유 학부모",
            phone=parent_phone,
        )
        TenantMembership.ensure_active(
            tenant=tenant,
            user=shared_user,
            role="parent",
        )
        target = Student.objects.create(
            tenant=tenant,
            user=shared_user,
            parent=parent,
            ps_number="PARENT-DELETE",
            name="삭제 대상",
            omr_code="95000001",
        )
        Student.objects.filter(pk=target.pk).update(
            deleted_at=timezone.now(),
            ps_number=f"_del_{target.id}_PARENT-DELETE",
        )
        create_reserved = threading.Event()
        release_create = threading.Event()
        delete_started = threading.Event()
        delete_finished = threading.Event()
        errors: list[BaseException] = []
        created_ids: list[int] = []
        from academy.adapters.db.django import repositories_students

        real_user_create = repositories_students.user_create_user

        def blocking_user_create(*args, **kwargs):
            create_reserved.set()
            if not release_create.wait(timeout=10):
                raise TimeoutError("parent-backed create release timed out")
            return real_user_create(*args, **kwargs)

        def create_worker():
            close_old_connections()
            try:
                created = create_student_account(
                    tenant=tenant,
                    student_data={
                        "ps_number": "PARENT-CREATE",
                        "name": "신규 학생",
                        "phone": "01095000002",
                        "parent_phone": parent_phone,
                        "omr_code": "95000002",
                    },
                    password="test1234",
                ).student
                created_ids.append(created.id)
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)
            finally:
                close_old_connections()

        def delete_worker():
            close_old_connections()
            try:
                delete_started.set()
                permanently_delete_students(tenant=tenant, student_ids=[target.id])
                delete_finished.set()
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)
            finally:
                close_old_connections()

        with patch(
            "apps.domains.students.services.creation.student_repo.user_create_user",
            side_effect=blocking_user_create,
        ):
            create_thread = threading.Thread(target=create_worker)
            create_thread.start()
            self.assertTrue(create_reserved.wait(timeout=5))
            delete_thread = threading.Thread(target=delete_worker)
            delete_thread.start()
            self.assertTrue(delete_started.wait(timeout=5))
            self.assertFalse(delete_finished.wait(timeout=1))
            release_create.set()
            create_thread.join(timeout=15)
            delete_thread.join(timeout=15)

        self.assertFalse(create_thread.is_alive())
        self.assertFalse(delete_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(created_ids), 1)
        self.assertFalse(Student.objects.filter(pk=target.pk).exists())
        self.assertTrue(Student.objects.filter(pk=created_ids[0]).exists())
        self.assertTrue(Parent.objects.filter(pk=parent.pk, user=shared_user).exists())

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_delete_waits_for_inflight_rename_claim_and_preserves_new_owner_storage(
        self,
        delete_object_r2_storage,
    ):
        tenant = Tenant.objects.create(
            name="Rename First Namespace Race",
            code="rename-first-namespace-race",
            is_active=True,
        )
        target_user = User.objects.create_user(
            username="rename-first-target",
            password="test1234",
            tenant=tenant,
        )
        target = Student.objects.create(
            tenant=tenant,
            user=target_user,
            ps_number="RENAME-FIRST",
            name="삭제 대상",
            omr_code="93000001",
        )
        TenantMembership.ensure_active(tenant=tenant, user=target_user, role="student")
        target.deleted_at = timezone.now()
        target.ps_number = f"_del_{target.id}_RENAME-FIRST"
        target.save(update_fields=["deleted_at", "ps_number"])

        owner_user = User.objects.create_user(
            username="rename-first-owner",
            password="test1234",
            tenant=tenant,
        )
        owner = Student.objects.create(
            tenant=tenant,
            user=owner_user,
            ps_number="RENAME-SOURCE",
            name="신규 소유자",
            omr_code="93000002",
        )
        inventory_file = InventoryFile.objects.create(
            tenant=tenant,
            scope="student",
            student_ps=owner.ps_number,
            display_name="preserved.pdf",
            original_name="preserved.pdf",
            r2_key=(
                f"tenants/{tenant.id}/students/{owner.ps_number}/"
                "inventory/preserved.pdf"
            ),
            content_type="application/pdf",
        )
        rename_locked = threading.Event()
        release_rename = threading.Event()
        delete_started = threading.Event()
        delete_finished = threading.Event()
        errors = []
        from apps.support.students.lifecycle_dependencies import (
            update_inventory_student_ps as real_update_inventory_student_ps,
        )

        def blocking_update(*args, **kwargs):
            rename_locked.set()
            if not release_rename.wait(timeout=10):
                raise TimeoutError("rename release timed out")
            return real_update_inventory_student_ps(*args, **kwargs)

        def rename_worker():
            close_old_connections()
            try:
                thread_owner = Student.objects.get(pk=owner.pk)
                thread_owner.ps_number = "RENAME-FIRST"
                thread_owner.save(update_fields=["ps_number"])
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)
            finally:
                close_old_connections()

        def delete_worker():
            close_old_connections()
            try:
                delete_started.set()
                permanently_delete_students(tenant=tenant, student_ids=[target.id])
                delete_finished.set()
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)
            finally:
                close_old_connections()

        with patch(
            "apps.domains.students.models.update_inventory_student_ps",
            side_effect=blocking_update,
        ):
            rename_thread = threading.Thread(target=rename_worker)
            rename_thread.start()
            self.assertTrue(rename_locked.wait(timeout=5))
            delete_thread = threading.Thread(target=delete_worker)
            delete_thread.start()
            self.assertTrue(delete_started.wait(timeout=5))
            self.assertFalse(delete_finished.wait(timeout=1))
            release_rename.set()
            rename_thread.join(timeout=10)
            delete_thread.join(timeout=10)

        self.assertFalse(rename_thread.is_alive())
        self.assertFalse(delete_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(delete_finished.is_set())
        owner.refresh_from_db()
        inventory_file.refresh_from_db()
        self.assertEqual(owner.ps_number, "RENAME-FIRST")
        self.assertEqual(inventory_file.student_ps, "RENAME-FIRST")
        self.assertFalse(Student.objects.filter(pk=target.pk).exists())
        self.assertFalse(
            SubmissionStorageCleanupIntent.objects.filter(
                object_key=inventory_file.r2_key
            ).exists()
        )
        delete_object_r2_storage.assert_not_called()

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_delete_waits_for_inflight_new_claim_and_preserves_replacement_storage(
        self,
        delete_object_r2_storage,
    ):
        tenant = Tenant.objects.create(
            name="Create First Namespace Race",
            code="create-first-namespace-race",
            is_active=True,
        )
        target_user = User.objects.create_user(
            username="create-first-target",
            password="test1234",
            tenant=tenant,
        )
        target = Student.objects.create(
            tenant=tenant,
            user=target_user,
            ps_number="CREATE-FIRST",
            name="삭제 대상",
            omr_code="94000001",
        )
        target.deleted_at = timezone.now()
        target.ps_number = f"_del_{target.id}_CREATE-FIRST"
        target.save(update_fields=["deleted_at", "ps_number"])
        claim_locked = threading.Event()
        release_claim = threading.Event()
        delete_started = threading.Event()
        delete_finished = threading.Event()
        errors = []
        created_ids = []
        from academy.adapters.db.django import repositories_students

        real_student_create = repositories_students.student_create

        def blocking_student_create(*args, **kwargs):
            claim_locked.set()
            if not release_claim.wait(timeout=10):
                raise TimeoutError("claim release timed out")
            return real_student_create(*args, **kwargs)

        def create_worker():
            close_old_connections()
            try:
                replacement = create_student_account(
                    tenant=tenant,
                    student_data={
                        "ps_number": "CREATE-FIRST",
                        "name": "새 학생",
                        "phone": "01094000002",
                        "parent_phone": "",
                        "omr_code": "94000002",
                    },
                    password="test1234",
                ).student
                created_ids.append(replacement.id)
                InventoryFile.objects.create(
                    tenant=tenant,
                    scope="student",
                    student_ps="CREATE-FIRST",
                    display_name="replacement.pdf",
                    original_name="replacement.pdf",
                    r2_key=(
                        f"tenants/{tenant.id}/students/CREATE-FIRST/"
                        "inventory/replacement.pdf"
                    ),
                    content_type="application/pdf",
                )
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)
            finally:
                close_old_connections()

        def delete_worker():
            close_old_connections()
            try:
                delete_started.set()
                permanently_delete_students(tenant=tenant, student_ids=[target.id])
                delete_finished.set()
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)
            finally:
                close_old_connections()

        with patch(
            "apps.domains.students.services.creation.student_repo.student_create",
            side_effect=blocking_student_create,
        ):
            create_thread = threading.Thread(target=create_worker)
            create_thread.start()
            self.assertTrue(claim_locked.wait(timeout=5))
            delete_thread = threading.Thread(target=delete_worker)
            delete_thread.start()
            self.assertTrue(delete_started.wait(timeout=5))
            self.assertFalse(delete_finished.wait(timeout=1))
            release_claim.set()
            create_thread.join(timeout=10)
            delete_thread.join(timeout=10)

        self.assertFalse(create_thread.is_alive())
        self.assertFalse(delete_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(delete_finished.is_set())
        self.assertEqual(len(created_ids), 1)
        self.assertFalse(Student.objects.filter(pk=target.pk).exists())
        replacement_file = InventoryFile.objects.get(
            tenant=tenant,
            student_ps="CREATE-FIRST",
        )
        self.assertTrue(Student.objects.filter(pk=created_ids[0]).exists())
        self.assertFalse(
            SubmissionStorageCleanupIntent.objects.filter(
                object_key=replacement_file.r2_key
            ).exists()
        )
        delete_object_r2_storage.assert_not_called()


class TestBulkPermanentDeleteTenantIsolation(TestCase):

    def setUp(self):
        self.factory = APIRequestFactory()
        self.tenant_a = Tenant.objects.create(name="Academy A", code="testa", is_active=True)
        self.tenant_b = Tenant.objects.create(name="Academy B", code="testb", is_active=True)

        # User X: Tenant A의 학생
        self.user_x = User.objects.create_user(
            username="t_a_student001", password="test1234",
            tenant=self.tenant_a, phone="01012340000", name="학생X",
        )
        self.student_a = Student.objects.create(
            tenant=self.tenant_a, user=self.user_x,
            ps_number="A001", name="학생X",
            phone="01012340000", parent_phone="01099990000",
            omr_code="99990000",
        )
        TenantMembership.ensure_active(tenant=self.tenant_a, user=self.user_x, role="student")
        # User X: Tenant B teacher 멤버십
        TenantMembership.ensure_active(tenant=self.tenant_b, user=self.user_x, role="teacher")

        # Tenant A 데이터
        self.lecture_a = Lecture.objects.create(tenant=self.tenant_a, name="강의A")
        self.enrollment_a = Enrollment.objects.create(
            tenant=self.tenant_a, student=self.student_a,
            lecture=self.lecture_a, status="ACTIVE",
        )
        self.sub_a = Submission.objects.create(
            tenant=self.tenant_a, user=self.user_x,
            enrollment_id=self.enrollment_a.id,
            target_type="exam", target_id=1,
            source="omr_manual", status="done",
        )

        # Tenant B 데이터 (같은 user의 submission)
        self.sub_b = Submission.objects.create(
            tenant=self.tenant_b, user=self.user_x,
            enrollment_id=None,
            target_type="exam", target_id=2,
            source="omr_manual", status="done",
        )

        # 소프트삭제 (영구삭제 전제조건)
        self.student_a.deleted_at = timezone.now()
        self.student_a.save(update_fields=["deleted_at"])

        # Tenant A admin (Staff 권한)
        self.admin_a = User.objects.create_user(
            username="t_a_admin", password="test1234",
            tenant=self.tenant_a, is_staff=True, name="AdminA",
        )
        TenantMembership.ensure_active(tenant=self.tenant_a, user=self.admin_a, role="owner")

    def _call(self, tenant, admin_user, student_ids):
        request = self.factory.post(
            "/api/v1/students/bulk_permanent_delete/",
            data={"ids": student_ids}, format="json",
        )
        force_authenticate(request, user=admin_user)
        request.tenant = tenant
        view = StudentViewSet.as_view({"post": "bulk_permanent_delete"})
        return view(request)

    def test_delete_preserves_other_tenant_data(self):
        """핵심 증명: Tenant A 영구삭제 → Tenant B 데이터 100% 보존."""
        PendingPasswordReset.objects.create(
            tenant=self.tenant_b,
            user=self.user_x,
            password_hash=make_password("87654321"),
            expires_at=timezone.now() + timedelta(minutes=30),
        )

        # PRE
        self.assertEqual(Submission.objects.filter(tenant=self.tenant_a, user=self.user_x).count(), 1)
        self.assertEqual(Submission.objects.filter(tenant=self.tenant_b, user=self.user_x).count(), 1)
        self.assertTrue(TenantMembership.objects.filter(tenant=self.tenant_b, user=self.user_x).exists())

        # ACT
        resp = self._call(self.tenant_a, self.admin_a, [self.student_a.id])
        self.assertEqual(resp.status_code, 200, f"응답: {resp.data}")
        self.assertEqual(resp.data.get("deleted"), 1)

        # Tenant A 삭제 확인
        self.assertFalse(Student.objects.filter(id=self.student_a.id).exists())
        self.assertFalse(Enrollment.objects.filter(id=self.enrollment_a.id).exists())
        self.assertEqual(Submission.objects.filter(tenant=self.tenant_a, user=self.user_x).count(), 0)
        self.assertFalse(TenantMembership.objects.filter(tenant=self.tenant_a, user=self.user_x).exists())

        # ★ Tenant B 보존 증명
        self.assertEqual(
            Submission.objects.filter(tenant=self.tenant_b, user=self.user_x).count(), 1,
            "❌ CRITICAL: Tenant B submission 삭제됨 = 크로스테넌트 데이터 유실!"
        )
        self.assertTrue(
            TenantMembership.objects.filter(tenant=self.tenant_b, user=self.user_x).exists(),
            "❌ CRITICAL: Tenant B membership 삭제됨 = 다른 학원 접속 불가!"
        )
        self.assertTrue(
            User.objects.filter(id=self.user_x.id).exists(),
            "❌ CRITICAL: 다른 테넌트 멤버십이 있는 User가 삭제됨!"
        )
        self.assertTrue(
            PendingPasswordReset.objects.filter(tenant=self.tenant_b, user=self.user_x).exists(),
            "❌ CRITICAL: 다른 테넌트 pending password reset이 삭제됨!"
        )

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_permanent_delete_removes_detached_homework_media_and_preserves_shared_object(
        self,
        delete_object_r2_ai,
    ):
        """수강 연결이 먼저 삭제된 제출도 media FK/R2 잔여 없이 정리한다."""
        target_key = (
            f"tenants/{self.tenant_a.id}/ai/submissions/{self.sub_a.id}/homework.jpg"
        )
        shared_key = (
            f"tenants/{self.tenant_a.id}/ai/submissions/{self.sub_a.id}/shared.jpg"
        )
        target_media = SubmissionMedia.objects.create(
            tenant=self.tenant_a,
            submission=self.sub_a,
            client_upload_id=uuid.uuid4(),
            upload_batch_id=uuid.uuid4(),
            fingerprint="a" * 64,
            object_key=target_key,
            original_filename="풀이.jpg",
            media_kind=SubmissionMedia.Kind.IMAGE,
            mime_type="image/jpeg",
            size=1024,
            position=0,
            status=SubmissionMedia.Status.UPLOADED,
        )
        shared_target_media = SubmissionMedia.objects.create(
            tenant=self.tenant_a,
            submission=self.sub_a,
            client_upload_id=uuid.uuid4(),
            upload_batch_id=uuid.uuid4(),
            fingerprint="b" * 64,
            object_key=shared_key,
            original_filename="공유.jpg",
            media_kind=SubmissionMedia.Kind.IMAGE,
            mime_type="image/jpeg",
            size=2048,
            position=1,
            status=SubmissionMedia.Status.UPLOADED,
        )
        foreign_media = SubmissionMedia.objects.create(
            tenant=self.tenant_b,
            submission=self.sub_b,
            client_upload_id=uuid.uuid4(),
            upload_batch_id=uuid.uuid4(),
            fingerprint="c" * 64,
            object_key=shared_key,
            original_filename="보존.jpg",
            media_kind=SubmissionMedia.Kind.IMAGE,
            mime_type="image/jpeg",
            size=2048,
            position=0,
            status=SubmissionMedia.Status.UPLOADED,
        )
        Enrollment.objects.filter(id=self.enrollment_a.id).delete()
        self.sub_a.refresh_from_db()
        self.assertIsNone(self.sub_a.enrollment_id)

        with self.captureOnCommitCallbacks(execute=True):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(SubmissionMedia.objects.filter(id=target_media.id).exists())
        self.assertFalse(SubmissionMedia.objects.filter(id=shared_target_media.id).exists())
        self.assertTrue(SubmissionMedia.objects.filter(id=foreign_media.id).exists())
        delete_object_r2_ai.assert_called_once_with(key=target_key)

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_submission_cleanup_does_not_confuse_same_key_in_storage_bucket(
        self,
        delete_object_r2_ai,
    ):
        """같은 문자열 key라도 Storage owner는 AI bucket 삭제를 막지 않는다."""
        key = f"tenants/{self.tenant_a.id}/ai/submissions/{self.sub_a.id}/shared.pdf"
        media = SubmissionMedia.objects.create(
            tenant=self.tenant_a,
            submission=self.sub_a,
            client_upload_id=uuid.uuid4(),
            upload_batch_id=uuid.uuid4(),
            fingerprint="9" * 64,
            object_key=key,
            original_filename="shared.pdf",
            media_kind=SubmissionMedia.Kind.IMAGE,
            mime_type="application/pdf",
            size=512,
            position=0,
            status=SubmissionMedia.Status.UPLOADED,
        )
        other_owner = InventoryFile.objects.create(
            tenant=self.tenant_b,
            scope="admin",
            display_name="shared.pdf",
            r2_key=key,
            original_name="shared.pdf",
            size_bytes=512,
            content_type="application/pdf",
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(SubmissionMedia.objects.filter(id=media.id).exists())
        self.assertTrue(InventoryFile.objects.filter(id=other_owner.id).exists())
        intent = SubmissionStorageCleanupIntent.objects.get()
        self.assertEqual(intent.bucket, SubmissionStorageCleanupIntent.Bucket.AI)
        delete_object_r2_ai.assert_called_once_with(key=key)

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_submission_storage_cleanup_waits_for_database_commit(
        self,
        delete_object_r2_ai,
    ):
        """후속 DB 실패로 rollback되면 R2 object는 절대 먼저 지우지 않는다."""
        media = SubmissionMedia.objects.create(
            tenant=self.tenant_a,
            submission=self.sub_a,
            client_upload_id=uuid.uuid4(),
            upload_batch_id=uuid.uuid4(),
            fingerprint="d" * 64,
            object_key=(
                f"tenants/{self.tenant_a.id}/ai/submissions/"
                f"{self.sub_a.id}/rollback.jpg"
            ),
            original_filename="rollback.jpg",
            media_kind=SubmissionMedia.Kind.IMAGE,
            mime_type="image/jpeg",
            size=512,
            position=0,
            status=SubmissionMedia.Status.UPLOADED,
        )

        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                delete_submission_storage_for_permanent_delete(
                    tenant_id=self.tenant_a.id,
                    submission_ids=[self.sub_a.id],
                )
                raise RuntimeError("later database failure")

        self.assertTrue(SubmissionMedia.objects.filter(id=media.id).exists())
        delete_object_r2_ai.assert_not_called()

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_permanent_delete_fails_closed_while_media_upload_is_in_flight(
        self,
        delete_object_r2_ai,
    ):
        """UPLOADING row가 PUT과 DB finalize 사이에 있으면 학생 삭제를 기다린다."""
        media = SubmissionMedia.objects.create(
            tenant=self.tenant_a,
            submission=self.sub_a,
            client_upload_id=uuid.uuid4(),
            upload_batch_id=uuid.uuid4(),
            fingerprint="6" * 64,
            object_key=(
                f"tenants/{self.tenant_a.id}/ai/submissions/"
                f"{self.sub_a.id}/in-flight.jpg"
            ),
            original_filename="in-flight.jpg",
            media_kind=SubmissionMedia.Kind.IMAGE,
            mime_type="image/jpeg",
            size=512,
            position=0,
            status=SubmissionMedia.Status.UPLOADING,
        )

        response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["code"], "storage_cleanup_scope_mismatch")
        self.assertTrue(Student.objects.filter(id=self.student_a.id).exists())
        self.assertTrue(SubmissionMedia.objects.filter(id=media.id).exists())
        self.assertFalse(SubmissionStorageCleanupIntent.objects.exists())
        delete_object_r2_ai.assert_not_called()

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_permanent_delete_recovers_stale_media_upload_after_lease(
        self,
        delete_object_r2_ai,
    ):
        """중단된 오래된 PUT은 durable cleanup으로 회수해 삭제를 끝낸다."""
        frozen_now = timezone.now()
        key = (
            f"tenants/{self.tenant_a.id}/ai/submissions/"
            f"{self.sub_a.id}/stale-upload.jpg"
        )
        media = SubmissionMedia.objects.create(
            tenant=self.tenant_a,
            submission=self.sub_a,
            client_upload_id=uuid.uuid4(),
            upload_batch_id=uuid.uuid4(),
            fingerprint="8" * 64,
            object_key=key,
            original_filename="stale-upload.jpg",
            media_kind=SubmissionMedia.Kind.IMAGE,
            mime_type="image/jpeg",
            size=512,
            position=0,
            status=SubmissionMedia.Status.UPLOADING,
            upload_started_at=frozen_now - timedelta(hours=2),
        )

        with patch(
            "apps.domains.submissions.services.lifecycle.timezone.now",
            return_value=frozen_now,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(SubmissionMedia.objects.filter(id=media.id).exists())
        intent = SubmissionStorageCleanupIntent.objects.get(
            bucket=SubmissionStorageCleanupIntent.Bucket.AI,
            object_key=key,
        )
        self.assertEqual(intent.status, SubmissionStorageCleanupIntent.Status.CLEANED)
        delete_object_r2_ai.assert_called_once_with(key=key)

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_legacy_submission_namespace_is_cleaned_after_commit(
        self,
        delete_object_r2_ai,
    ):
        """숫자 submission 경로 이전의 tenant-scoped legacy key도 안전하게 정리한다."""
        key = f"tenants/{self.tenant_a.id}/ai/submissions/legacy/page.jpg"
        SubmissionMedia.objects.create(
            tenant=self.tenant_a,
            submission=self.sub_a,
            client_upload_id=uuid.uuid4(),
            upload_batch_id=uuid.uuid4(),
            fingerprint="7" * 64,
            object_key=key,
            original_filename="legacy.jpg",
            media_kind=SubmissionMedia.Kind.IMAGE,
            mime_type="image/jpeg",
            size=512,
            position=0,
            status=SubmissionMedia.Status.UPLOADED,
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        delete_object_r2_ai.assert_called_once_with(key=key)

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_historical_global_submission_key_is_cleaned_by_exact_owner(
        self,
        delete_object_r2_ai,
    ):
        """구 serializer의 submissions/{id}/ key도 exact DB owner일 때만 정리한다."""
        key = f"submissions/{self.sub_a.id}/legacy-page.jpg"
        SubmissionMedia.objects.create(
            tenant=self.tenant_a,
            submission=self.sub_a,
            client_upload_id=uuid.uuid4(),
            upload_batch_id=uuid.uuid4(),
            fingerprint="9" * 64,
            object_key=key,
            original_filename="legacy-page.jpg",
            media_kind=SubmissionMedia.Kind.IMAGE,
            mime_type="image/jpeg",
            size=512,
            position=0,
            status=SubmissionMedia.Status.UPLOADED,
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        delete_object_r2_ai.assert_called_once_with(key=key)

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_wrong_note_cleanup_rolls_back_then_retries_durably(
        self,
        delete_object_r2_storage,
    ):
        """오답노트도 DB commit 전 삭제하지 않고 provider 실패를 재시도한다."""
        key = f"tenants/{self.tenant_a.id}/results/wrong-notes/rollback.pdf"
        wrong_note = WrongNotePDF.objects.create(
            enrollment=self.enrollment_a,
            lecture=self.lecture_a,
            status=WrongNotePDF.Status.DONE,
            file_path=key,
        )

        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                delete_submission_storage_for_permanent_delete(
                    tenant_id=self.tenant_a.id,
                    submission_ids=[],
                    wrong_note_pdf_ids=[wrong_note.id],
                )
                raise RuntimeError("later database failure")

        self.assertTrue(WrongNotePDF.objects.filter(id=wrong_note.id).exists())
        self.assertFalse(SubmissionStorageCleanupIntent.objects.exists())
        delete_object_r2_storage.assert_not_called()

        with self.captureOnCommitCallbacks(execute=False):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["storage_cleanup"], {"pending": 1, "failed": 0})
        self.assertFalse(WrongNotePDF.objects.filter(id=wrong_note.id).exists())

        intent = SubmissionStorageCleanupIntent.objects.get(object_key=key)
        delete_object_r2_storage.side_effect = RuntimeError("private provider detail")
        failed = process_pending_submission_storage_cleanup(
            intent_ids=[intent.id]
        )
        self.assertEqual((failed.cleaned, failed.failed, failed.deferred), (0, 1, 0))
        intent.refresh_from_db()
        self.assertEqual(intent.last_error, "storage_delete_failed")

        delete_object_r2_storage.side_effect = None
        recovered = process_pending_submission_storage_cleanup(
            intent_ids=[intent.id]
        )
        self.assertEqual((recovered.cleaned, recovered.failed, recovered.deferred), (1, 0, 0))
        intent.refresh_from_db()
        self.assertEqual(intent.status, SubmissionStorageCleanupIntent.Status.CLEANED)

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_cleanup_processor_skips_active_claim_and_recovers_stale_claim(
        self,
        delete_object_r2_storage,
    ):
        """최근 claim은 중복 실행하지 않고 15분 지난 PROCESSING만 회수한다."""
        recent_key = f"tenants/{self.tenant_a.id}/ai/submissions/recent.jpg"
        stale_key = f"tenants/{self.tenant_a.id}/ai/submissions/stale.jpg"
        recent = SubmissionStorageCleanupIntent.objects.create(
            tenant=self.tenant_a,
            bucket=SubmissionStorageCleanupIntent.Bucket.STORAGE,
            object_key=recent_key,
            status=SubmissionStorageCleanupIntent.Status.PROCESSING,
            attempt_count=1,
            last_attempt_at=timezone.now(),
        )
        stale = SubmissionStorageCleanupIntent.objects.create(
            tenant=self.tenant_a,
            bucket=SubmissionStorageCleanupIntent.Bucket.STORAGE,
            object_key=stale_key,
            status=SubmissionStorageCleanupIntent.Status.PROCESSING,
            attempt_count=1,
            last_attempt_at=timezone.now() - timedelta(minutes=16),
        )

        result = process_pending_submission_storage_cleanup(
            intent_ids=[recent.id, stale.id]
        )

        self.assertEqual((result.cleaned, result.failed, result.deferred), (1, 0, 0))
        recent.refresh_from_db()
        stale.refresh_from_db()
        self.assertEqual(recent.status, SubmissionStorageCleanupIntent.Status.PROCESSING)
        self.assertEqual(recent.attempt_count, 1)
        self.assertEqual(stale.status, SubmissionStorageCleanupIntent.Status.CLEANED)
        self.assertEqual(stale.attempt_count, 2)
        delete_object_r2_storage.assert_called_once_with(key=stale_key)

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_cleanup_intent_bucket_is_part_of_identity(
        self,
        delete_object_r2_ai,
        delete_object_r2_storage,
    ):
        """동일 key 문자열이어도 AI/Storage 버킷은 각각 정확히 정리한다."""
        key = f"tenants/{self.tenant_a.id}/same-text-key.bin"
        intents = [
            SubmissionStorageCleanupIntent.objects.create(
                tenant=self.tenant_a,
                bucket=bucket,
                object_key=key,
            )
            for bucket in (
                SubmissionStorageCleanupIntent.Bucket.AI,
                SubmissionStorageCleanupIntent.Bucket.STORAGE,
            )
        ]

        result = process_pending_submission_storage_cleanup(
            intent_ids=[intent.id for intent in intents]
        )

        self.assertEqual((result.cleaned, result.failed, result.deferred), (2, 0, 0))
        delete_object_r2_ai.assert_called_once_with(key=key)
        delete_object_r2_storage.assert_called_once_with(key=key)

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_cleanup_lost_claim_cannot_overwrite_reclaimed_attempt(
        self,
        delete_object_r2_ai,
    ):
        """느린 worker의 완료가 새 claim 상태를 덮어쓰지 않는다."""
        intent = SubmissionStorageCleanupIntent.objects.create(
            tenant=self.tenant_a,
            bucket=SubmissionStorageCleanupIntent.Bucket.AI,
            object_key=f"tenants/{self.tenant_a.id}/ai/submissions/claim-race.jpg",
        )
        replacement_token = uuid.uuid4()

        def replace_claim(*, key):
            SubmissionStorageCleanupIntent.objects.filter(id=intent.id).update(
                status=SubmissionStorageCleanupIntent.Status.PROCESSING,
                claim_token=replacement_token,
                last_attempt_at=timezone.now(),
            )

        delete_object_r2_ai.side_effect = replace_claim
        lost = process_pending_submission_storage_cleanup(
            intent_ids=[intent.id]
        )

        self.assertEqual((lost.cleaned, lost.failed, lost.deferred), (0, 0, 0))
        intent.refresh_from_db()
        self.assertEqual(intent.status, SubmissionStorageCleanupIntent.Status.PROCESSING)
        self.assertEqual(intent.claim_token, replacement_token)

        SubmissionStorageCleanupIntent.objects.filter(id=intent.id).update(
            last_attempt_at=timezone.now() - timedelta(minutes=16)
        )
        delete_object_r2_ai.side_effect = None
        recovered = process_pending_submission_storage_cleanup(
            intent_ids=[intent.id]
        )
        self.assertEqual((recovered.cleaned, recovered.failed, recovered.deferred), (1, 0, 0))

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_submission_storage_cleanup_retries_only_failed_key(
        self,
        delete_object_r2_ai,
    ):
        """다중 key 중 일부가 실패해도 완료 key를 되풀이하지 않고 재시도한다."""
        keys = [
            f"tenants/{self.tenant_a.id}/ai/submissions/{self.sub_a.id}/a.jpg",
            f"tenants/{self.tenant_a.id}/ai/submissions/{self.sub_a.id}/b.jpg",
        ]
        for position, key in enumerate(keys):
            SubmissionMedia.objects.create(
                tenant=self.tenant_a,
                submission=self.sub_a,
                client_upload_id=uuid.uuid4(),
                upload_batch_id=uuid.uuid4(),
                fingerprint=str(position + 1) * 64,
                object_key=key,
                original_filename=f"{position}.jpg",
                media_kind=SubmissionMedia.Kind.IMAGE,
                mime_type="image/jpeg",
                size=512,
                position=position,
                status=SubmissionMedia.Status.UPLOADED,
            )

        with self.captureOnCommitCallbacks(execute=False):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["storage_cleanup"], {"pending": 2, "failed": 0})
        intents = list(SubmissionStorageCleanupIntent.objects.order_by("object_key"))
        self.assertEqual([intent.object_key for intent in intents], keys)

        delete_object_r2_ai.side_effect = [None, RuntimeError("private provider detail")]
        first = process_pending_submission_storage_cleanup(
            intent_ids=[intent.id for intent in intents],
        )

        self.assertEqual((first.cleaned, first.failed, first.deferred), (1, 1, 0))
        intents[0].refresh_from_db()
        intents[1].refresh_from_db()
        self.assertEqual(intents[0].status, SubmissionStorageCleanupIntent.Status.CLEANED)
        self.assertEqual(intents[1].status, SubmissionStorageCleanupIntent.Status.FAILED)
        self.assertEqual(intents[1].last_error, "storage_delete_failed")
        self.assertNotIn("private provider detail", intents[1].last_error)

        delete_object_r2_ai.reset_mock()
        delete_object_r2_ai.side_effect = None
        second = process_pending_submission_storage_cleanup(
            intent_ids=[intent.id for intent in intents],
        )

        self.assertEqual((second.cleaned, second.failed, second.deferred), (1, 0, 0))
        delete_object_r2_ai.assert_called_once_with(key=keys[1])
        self.assertFalse(
            SubmissionStorageCleanupIntent.objects.exclude(
                status=SubmissionStorageCleanupIntent.Status.CLEANED
            ).exists()
        )

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_daily_student_purge_retries_failed_submission_storage_cleanup(
        self,
        delete_object_r2_storage,
    ):
        """매일 학생 purge 스케줄이 이전 FAILED intent를 실제로 재시도한다."""
        key = f"tenants/{self.tenant_a.id}/results/wrong-notes/retry.pdf"
        intent = SubmissionStorageCleanupIntent.objects.create(
            tenant=self.tenant_a,
            bucket=SubmissionStorageCleanupIntent.Bucket.STORAGE,
            object_key=key,
            status=SubmissionStorageCleanupIntent.Status.FAILED,
            attempt_count=1,
            last_error="storage_delete_failed",
        )

        call_command("purge_deleted_students", "--dry-run", stdout=StringIO())
        delete_object_r2_storage.assert_not_called()
        call_command("purge_deleted_students", "--days", "30", stdout=StringIO())

        intent.refresh_from_db()
        self.assertEqual(intent.status, SubmissionStorageCleanupIntent.Status.CLEANED)
        self.assertEqual(intent.attempt_count, 2)
        delete_object_r2_storage.assert_called_once_with(key=key)

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_multi_role_submission_for_other_student_is_preserved(
        self,
        delete_object_r2_ai,
    ):
        """같은 actor user만으로 다른 학생 제출을 대상 학생 소유로 추측하지 않는다."""
        Parent.objects.create(
            tenant=self.tenant_a,
            user=self.user_x,
            name="공유 학부모",
            phone="01056565656",
        )
        other_user = User.objects.create_user(
            username="same-tenant-other-student",
            password="test1234",
            tenant=self.tenant_a,
            phone="01056560001",
            name="다른 학생",
        )
        other_student = Student.objects.create(
            tenant=self.tenant_a,
            user=other_user,
            ps_number="A002",
            name="다른 학생",
            phone="01056560001",
            parent_phone="01056560002",
            omr_code="56560001",
        )
        other_enrollment = Enrollment.objects.create(
            tenant=self.tenant_a,
            student=other_student,
            lecture=self.lecture_a,
            status="ACTIVE",
        )
        unrelated = Submission.objects.create(
            tenant=self.tenant_a,
            user=self.user_x,
            enrollment=other_enrollment,
            target_type=Submission.TargetType.EXAM,
            target_id=77,
            source=Submission.Source.OMR_SCAN,
            status=Submission.Status.DONE,
        )
        unrelated_media = SubmissionMedia.objects.create(
            tenant=self.tenant_a,
            submission=unrelated,
            client_upload_id=uuid.uuid4(),
            upload_batch_id=uuid.uuid4(),
            fingerprint="e" * 64,
            object_key=(
                f"tenants/{self.tenant_a.id}/ai/submissions/"
                f"{unrelated.id}/other-student.jpg"
            ),
            original_filename="other-student.jpg",
            media_kind=SubmissionMedia.Kind.IMAGE,
            mime_type="image/jpeg",
            size=512,
            position=0,
            status=SubmissionMedia.Status.UPLOADED,
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(Student.objects.filter(id=self.student_a.id).exists())
        self.assertFalse(Submission.objects.filter(id=self.sub_a.id).exists())
        self.assertTrue(Submission.objects.filter(id=unrelated.id).exists())
        self.assertTrue(SubmissionMedia.objects.filter(id=unrelated_media.id).exists())
        self.assertTrue(Student.objects.filter(id=other_student.id).exists())
        self.assertTrue(Parent.objects.filter(tenant=self.tenant_a, user=self.user_x).exists())
        self.assertTrue(User.objects.filter(id=self.user_x.id).exists())
        delete_object_r2_ai.assert_not_called()

    def test_permanent_delete_removes_reported_scores_and_preserves_other_tenant(self):
        """선택 학생의 자발 성적만 정리하고 다른 테넌트 학생 성적은 보존한다."""
        target_score = StudentReportedScore.objects.create(
            tenant=self.tenant_a,
            student=self.student_a,
            source=StudentReportedScore.Source.SCHOOL_EXAM,
            academic_year=2026,
            semester=1,
            exam_round=StudentReportedScore.ExamRound.FIRST,
            subject="영어",
            score=95,
            max_score=100,
            status=StudentReportedScore.Status.REJECTED,
        )
        foreign_user = User.objects.create_user(
            username="reported-score-foreign",
            password="test1234",
            tenant=self.tenant_b,
            name="보존학생",
        )
        foreign_student = Student.objects.create(
            tenant=self.tenant_b,
            user=foreign_user,
            ps_number="B-REPORTED",
            name="보존학생",
            phone="01077778888",
            parent_phone="01099998888",
            omr_code="77778888",
        )
        foreign_score = StudentReportedScore.objects.create(
            tenant=self.tenant_b,
            student=foreign_student,
            source=StudentReportedScore.Source.SCHOOL_EXAM,
            academic_year=2026,
            semester=1,
            exam_round=StudentReportedScore.ExamRound.FIRST,
            subject="영어",
            score=88,
            max_score=100,
            status=StudentReportedScore.Status.REJECTED,
        )

        response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(StudentReportedScore.objects.filter(id=target_score.id).exists())
        self.assertTrue(StudentReportedScore.objects.filter(id=foreign_score.id).exists())

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_report_photo_cleanup_requires_student_inventory_ownership(self, remove):
        model = django_apps.get_model("results", "SchoolReportPhoto")
        key = f"tenants/{self.tenant_a.id}/students/{self.student_a.ps_number}/inventory/report.jpg"
        file = InventoryFile.objects.create(
            tenant=self.tenant_a, scope="student", student_ps="OTHER", display_name="report.jpg",
            r2_key=key, original_name="report.jpg", size_bytes=54, content_type="image/jpeg",
        )
        photo = model.objects.create(
            tenant=self.tenant_a, student=self.student_a, academic_year=2026, semester=2,
            exam_round="second", evidence_file=file, origin="parent", ocr_text="QA",
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])
        self.assertEqual(response.status_code, 409, response.data)
        self.assertTrue(model.objects.filter(tenant=self.tenant_a, id=photo.id).exists())
        remove.assert_not_called()
        file.student_ps = self.student_a.ps_number
        file.save(update_fields=["student_ps"])
        with self.captureOnCommitCallbacks(execute=True):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(model.objects.filter(tenant=self.tenant_a, id=photo.id).exists())
        self.assertFalse(InventoryFile.objects.filter(id=file.id).exists())
        remove.assert_called_once_with(key=key)

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_permanent_delete_cleans_student_inventory_evidence_after_commit(
        self,
        delete_object_r2_storage,
    ):
        """학생 성적 증빙 InventoryFile도 durable intent와 함께 완전히 정리한다."""
        key = (
            f"tenants/{self.tenant_a.id}/students/"
            f"{self.student_a.ps_number}/inventory/score.pdf"
        )
        folder = InventoryFolder.objects.create(
            tenant=self.tenant_a,
            scope="student",
            student_ps=self.student_a.ps_number,
            name="성적표",
        )
        evidence = InventoryFile.objects.create(
            tenant=self.tenant_a,
            scope="student",
            student_ps=self.student_a.ps_number,
            folder=folder,
            display_name="성적표.pdf",
            r2_key=key,
            original_name="score.pdf",
            size_bytes=47,
            content_type="application/pdf",
        )
        score = StudentReportedScore.objects.create(
            tenant=self.tenant_a,
            student=self.student_a,
            evidence_file=evidence,
            source=StudentReportedScore.Source.SCHOOL_EXAM,
            academic_year=2026,
            semester=1,
            exam_round=StudentReportedScore.ExamRound.FIRST,
            subject="영어",
            score=95,
            max_score=100,
            status=StudentReportedScore.Status.VERIFIED,
        )
        preserved = InventoryFile.objects.create(
            tenant=self.tenant_b,
            scope="student",
            student_ps="B001",
            display_name="보존.pdf",
            r2_key=f"tenants/{self.tenant_b.id}/students/B001/inventory/keep.pdf",
            original_name="keep.pdf",
            size_bytes=47,
            content_type="application/pdf",
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["storage_cleanup"], {"pending": 1, "failed": 0})
        self.assertFalse(StudentReportedScore.objects.filter(id=score.id).exists())
        self.assertFalse(InventoryFile.objects.filter(id=evidence.id).exists())
        self.assertFalse(InventoryFolder.objects.filter(id=folder.id).exists())
        self.assertTrue(InventoryFile.objects.filter(id=preserved.id).exists())
        intent = SubmissionStorageCleanupIntent.objects.get(
            bucket=SubmissionStorageCleanupIntent.Bucket.STORAGE,
            object_key=key,
        )
        self.assertEqual(intent.status, SubmissionStorageCleanupIntent.Status.CLEANED)
        delete_object_r2_storage.assert_called_once_with(key=key)

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_permanent_delete_preserves_inventory_with_shared_storage_owner(
        self,
        delete_object_r2_storage,
    ):
        """다른 canonical owner가 같은 key를 보유하면 row와 R2 모두 보존한다."""
        key = (
            f"tenants/{self.tenant_a.id}/students/"
            f"{self.student_a.ps_number}/inventory/shared.pdf"
        )
        folder = InventoryFolder.objects.create(
            tenant=self.tenant_a,
            scope="student",
            student_ps=self.student_a.ps_number,
            name="공유",
        )
        evidence = InventoryFile.objects.create(
            tenant=self.tenant_a,
            scope="student",
            student_ps=self.student_a.ps_number,
            folder=folder,
            display_name="공유.pdf",
            r2_key=key,
            original_name="shared.pdf",
            size_bytes=47,
            content_type="application/pdf",
        )
        shared_owner = MatchupDocument.objects.create(
            tenant=self.tenant_a,
            inventory_file=evidence,
            title="공유 분석 자료",
            r2_key=key,
            original_name="shared.pdf",
            size_bytes=47,
            content_type="application/pdf",
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(InventoryFile.objects.filter(id=evidence.id).exists())
        self.assertTrue(InventoryFolder.objects.filter(id=folder.id).exists())
        self.assertTrue(MatchupDocument.objects.filter(id=shared_owner.id).exists())
        self.assertFalse(SubmissionStorageCleanupIntent.objects.filter(object_key=key).exists())
        delete_object_r2_storage.assert_not_called()

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_permanent_delete_preserves_inventory_when_original_ps_is_reused(
        self,
        delete_object_r2_storage,
    ):
        """복구 가능한 원래 아이디를 새 학생이 쓰면 Inventory 소유자를 추측하지 않는다."""
        original_ps = self.student_a.ps_number
        self.student_a.ps_number = f"_del_{self.student_a.id}_{original_ps}"
        self.student_a.save(update_fields=["ps_number"])
        replacement_user = User.objects.create_user(
            username="replacement-student",
            password="test1234",
            tenant=self.tenant_a,
        )
        replacement = Student.objects.create(
            tenant=self.tenant_a,
            user=replacement_user,
            ps_number=original_ps,
            name="대체학생",
            phone="01077770001",
            parent_phone="01077770002",
            omr_code="77770001",
        )
        evidence = InventoryFile.objects.create(
            tenant=self.tenant_a,
            scope="student",
            student_ps=original_ps,
            display_name="소유자모호.pdf",
            r2_key=(
                f"tenants/{self.tenant_a.id}/students/"
                f"{original_ps}/inventory/ambiguous.pdf"
            ),
            original_name="ambiguous.pdf",
            size_bytes=47,
            content_type="application/pdf",
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(Student.objects.filter(id=self.student_a.id).exists())
        self.assertTrue(Student.objects.filter(id=replacement.id).exists())
        self.assertTrue(InventoryFile.objects.filter(id=evidence.id).exists())
        self.assertFalse(SubmissionStorageCleanupIntent.objects.filter(object_key=evidence.r2_key).exists())
        delete_object_r2_storage.assert_not_called()

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_permanent_delete_rejects_legacy_inventory_with_unselected_predecessor(
        self,
        delete_object_r2_storage,
    ):
        original_ps = self.student_a.ps_number
        selected_tombstone = f"_del_{self.student_a.id}_{original_ps}"
        self.student_a.ps_number = selected_tombstone
        self.student_a.save(update_fields=["ps_number"])
        other_user = User.objects.create_user(
            username="other-deleted-predecessor",
            password="test1234",
            tenant=self.tenant_a,
        )
        other = Student.objects.create(
            tenant=self.tenant_a,
            user=other_user,
            ps_number="OTHER-PREVIOUS",
            name="다른 이전 학생",
            phone="01077770003",
            parent_phone="01077770004",
            omr_code="77770003",
        )
        other_tombstone = f"_del_{other.id}_{original_ps}"
        Student.objects.filter(pk=other.pk).update(
            ps_number=other_tombstone,
            deleted_at=timezone.now(),
        )
        evidence = InventoryFile.objects.create(
            tenant=self.tenant_a,
            scope="student",
            student_ps=original_ps,
            display_name="소유자불명.pdf",
            r2_key=(
                f"tenants/{self.tenant_a.id}/students/"
                f"{original_ps}/inventory/ambiguous-predecessor.pdf"
            ),
            original_name="ambiguous-predecessor.pdf",
            size_bytes=47,
            content_type="application/pdf",
        )

        response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["code"], "student_storage_namespace_conflict")
        self.assertTrue(Student.objects.filter(pk=self.student_a.pk).exists())
        self.assertTrue(Student.objects.filter(pk=other.pk).exists())
        self.assertTrue(InventoryFile.objects.filter(pk=evidence.pk).exists())
        self.assertFalse(
            SubmissionStorageCleanupIntent.objects.filter(
                object_key=evidence.r2_key
            ).exists()
        )
        delete_object_r2_storage.assert_not_called()

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_permanent_delete_cleans_inventory_key_from_previous_ps_namespace(
        self,
        delete_object_r2_storage,
    ):
        """PS rename keeps the historical R2 key, which remains exact tenant-owned storage."""
        previous_ps = self.student_a.ps_number
        key = (
            f"tenants/{self.tenant_a.id}/students/"
            f"{previous_ps}/inventory/historical.pdf"
        )
        folder = InventoryFolder.objects.create(
            tenant=self.tenant_a,
            scope="student",
            student_ps=previous_ps,
            name="이전 학생번호",
        )
        inventory_file = InventoryFile.objects.create(
            tenant=self.tenant_a,
            scope="student",
            student_ps=previous_ps,
            folder=folder,
            display_name="이전경로.pdf",
            r2_key=key,
            original_name="historical.pdf",
            size_bytes=47,
            content_type="application/pdf",
        )
        self.student_a.ps_number = "A001-RENAMED"
        self.student_a.save(update_fields=["ps_number"])
        inventory_file.refresh_from_db()
        self.assertEqual(inventory_file.student_ps, "A001-RENAMED")
        self.assertEqual(inventory_file.r2_key, key)
        with self.captureOnCommitCallbacks(execute=True):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(InventoryFile.objects.filter(id=inventory_file.id).exists())
        intent = SubmissionStorageCleanupIntent.objects.get(object_key=key)
        self.assertEqual(intent.status, SubmissionStorageCleanupIntent.Status.CLEANED)
        delete_object_r2_storage.assert_called_once_with(key=key)

    @patch("apps.infrastructure.storage.r2.delete_object_r2_storage")
    def test_permanent_delete_rejects_inventory_key_outside_exact_student_namespace(
        self,
        delete_object_r2_storage,
    ):
        """DB metadata가 오염돼도 다른 tenant/prefix 객체를 추측 삭제하지 않는다."""
        evidence = InventoryFile.objects.create(
            tenant=self.tenant_a,
            scope="student",
            student_ps=self.student_a.ps_number,
            display_name="잘못된경로.pdf",
            r2_key=f"tenants/{self.tenant_b.id}/students/B001/inventory/foreign.pdf",
            original_name="foreign.pdf",
            size_bytes=47,
            content_type="application/pdf",
        )

        response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["code"], "storage_cleanup_scope_mismatch")
        self.assertTrue(Student.objects.filter(id=self.student_a.id).exists())
        self.assertTrue(InventoryFile.objects.filter(id=evidence.id).exists())
        self.assertFalse(SubmissionStorageCleanupIntent.objects.exists())
        delete_object_r2_storage.assert_not_called()

    def test_permanent_delete_covers_support_and_video_student_relations(self):
        """지원 세션과 영상 예외 권한이 남아도 선택 학생을 완전 정리한다."""
        support = StudentSupportSession.objects.create(
            tenant=self.tenant_a,
            student=self.student_a,
            operator=self.admin_a,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        video = Video.objects.create(
            tenant=self.tenant_a,
            title="영상 권한 정리",
            status=Video.Status.READY,
        )
        inactive = InactiveVideoEntitlement.objects.create(
            tenant=self.tenant_a,
            student=self.student_a,
            enrollment=self.enrollment_a,
            video=video,
            access_mode=AccessMode.FREE_REVIEW,
            source=InactiveVideoEntitlement.Source.STAFF_AUTHORIZATION,
            source_reference="cleanup-test-inactive",
            reason="영구 삭제 테스트",
            granted_by=self.admin_a,
            granted_by_reference="cleanup-test-admin",
        )
        direct = DirectVideoEntitlement.objects.create(
            tenant=self.tenant_a,
            student=self.student_a,
            video=video,
            source=DirectVideoEntitlement.Source.STAFF_AUTHORIZATION,
            source_reference="cleanup-test-direct",
            reason="영구 삭제 테스트",
            granted_by=self.admin_a,
            granted_by_reference="cleanup-test-admin",
        )

        response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(StudentSupportSession.objects.filter(id=support.id).exists())
        self.assertFalse(InactiveVideoEntitlement.objects.filter(id=inactive.id).exists())
        self.assertFalse(DirectVideoEntitlement.objects.filter(id=direct.id).exists())

    def test_permanent_delete_nulls_omr_batch_submission_references(self):
        """OMR 배치 이력은 보존하되 삭제 제출 참조는 비운다."""
        batch = OmrUploadBatch.objects.create(
            tenant=self.tenant_a,
            created_by=self.admin_a,
            exam_id=1,
            total_count=2,
        )
        submission_item = OmrUploadBatchItem.objects.create(
            tenant=self.tenant_a,
            exam_id=1,
            batch=batch,
            ordinal=0,
            submission=self.sub_a,
            admission_status=OmrUploadBatchItem.AdmissionStatus.RECEIVED,
        )
        duplicate_item = OmrUploadBatchItem.objects.create(
            tenant=self.tenant_a,
            exam_id=1,
            batch=batch,
            ordinal=1,
            duplicate_of_submission=self.sub_a,
            admission_status=OmrUploadBatchItem.AdmissionStatus.DUPLICATE,
        )

        response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        submission_item.refresh_from_db()
        duplicate_item.refresh_from_db()
        self.assertIsNone(submission_item.submission_id)
        self.assertIsNone(duplicate_item.duplicate_of_submission_id)

    def test_permanent_delete_accepts_legacy_null_tenant_omr_batch_item(self):
        """legacy null item은 same-tenant batch이면 안전하게 참조만 비운다."""
        batch = OmrUploadBatch.objects.create(
            tenant=self.tenant_a,
            created_by=self.admin_a,
            exam_id=1,
            total_count=1,
        )
        item = OmrUploadBatchItem.objects.create(
            tenant=None,
            exam_id=1,
            batch=batch,
            ordinal=0,
            submission=self.sub_a,
        )

        response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 200, response.data)
        item.refresh_from_db()
        self.assertIsNone(item.submission_id)

    def test_enrollment_child_owner_preflight_blocks_foreign_video(self):
        """tenant 필드 없는 enrollment child도 소유 video tenant를 선행 검증한다."""
        foreign_video = Video.objects.create(
            tenant=self.tenant_b,
            title="foreign enrollment child",
            status=Video.Status.READY,
        )
        video_access_model = django_apps.get_model("video", "VideoAccess")
        access = video_access_model.objects.create(
            video=foreign_video,
            enrollment=self.enrollment_a,
        )

        response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["code"], "cross_tenant_reference")
        self.assertTrue(Student.objects.filter(id=self.student_a.id).exists())
        self.assertTrue(video_access_model.objects.filter(id=access.id).exists())

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_submission_reverse_relations_preflight_tenant_before_any_mutation(
        self,
        delete_object_r2_ai,
    ):
        """모든 submission reverse FK의 tenant·batch parent 오염을 선행 차단한다."""

        def submission_answer():
            SubmissionAnswer.objects.create(
                tenant=self.tenant_b,
                submission=self.sub_a,
                exam_question_id=91001,
            )

        def recognition_run():
            OMRRecognitionRun.objects.create(
                tenant=self.tenant_b,
                submission=self.sub_a,
                job_id="foreign-run",
                status="done",
            )

        def detected_answer():
            run = OMRRecognitionRun.objects.create(
                tenant=self.tenant_a,
                submission=self.sub_a,
                job_id="valid-parent-run",
                status="done",
            )
            OMRDetectedAnswer.objects.create(
                tenant=self.tenant_b,
                submission=self.sub_a,
                recognition_run=run,
                question_number=1,
            )

        def student_match():
            OMRStudentMatch.objects.create(
                tenant=self.tenant_b,
                submission=self.sub_a,
                status=OMRStudentMatch.Status.NEEDS_REVIEW,
            )

        def submission_media():
            SubmissionMedia.objects.create(
                tenant=self.tenant_b,
                submission=self.sub_a,
                client_upload_id=uuid.uuid4(),
                upload_batch_id=uuid.uuid4(),
                fingerprint="f" * 64,
                object_key=(
                    f"tenants/{self.tenant_a.id}/ai/submissions/"
                    f"{self.sub_a.id}/foreign.jpg"
                ),
                original_filename="foreign.jpg",
                media_kind=SubmissionMedia.Kind.IMAGE,
                mime_type="image/jpeg",
                size=512,
                position=0,
                status=SubmissionMedia.Status.UPLOADED,
            )

        def exam_result():
            foreign_exam = Exam.objects.create(
                tenant=self.tenant_b,
                title="foreign exam",
            )
            ExamResult.objects.create(
                submission=self.sub_a,
                exam=foreign_exam,
            )

        def batch_item_tenant():
            batch = OmrUploadBatch.objects.create(
                tenant=self.tenant_b,
                created_by=self.admin_a,
                exam_id=1,
                total_count=1,
            )
            OmrUploadBatchItem.objects.create(
                tenant=self.tenant_b,
                exam_id=1,
                batch=batch,
                ordinal=0,
                submission=self.sub_a,
            )

        def batch_parent_tenant():
            batch = OmrUploadBatch.objects.create(
                tenant=self.tenant_b,
                created_by=self.admin_a,
                exam_id=1,
                total_count=1,
            )
            OmrUploadBatchItem.objects.create(
                tenant=self.tenant_a,
                exam_id=1,
                batch=batch,
                ordinal=0,
                duplicate_of_submission=self.sub_a,
            )

        cases = {
            "submission_answer": submission_answer,
            "recognition_run": recognition_run,
            "detected_answer": detected_answer,
            "student_match": student_match,
            "submission_media": submission_media,
            "exam_result": exam_result,
            "batch_item_tenant": batch_item_tenant,
            "batch_parent_tenant": batch_parent_tenant,
        }
        for name, create_corrupt_relation in cases.items():
            with self.subTest(name=name):
                savepoint = transaction.savepoint()
                try:
                    create_corrupt_relation()
                    response = self._call(
                        self.tenant_a,
                        self.admin_a,
                        [self.student_a.id],
                    )
                    self.assertEqual(response.status_code, 409, response.data)
                    self.assertEqual(response.data["code"], "cross_tenant_reference")
                    self.assertTrue(Student.objects.filter(id=self.student_a.id).exists())
                    self.assertTrue(Submission.objects.filter(id=self.sub_a.id).exists())
                    self.assertFalse(SubmissionStorageCleanupIntent.objects.exists())
                    delete_object_r2_ai.assert_not_called()
                finally:
                    transaction.savepoint_rollback(savepoint)
                    delete_object_r2_ai.reset_mock()

    def test_permanent_delete_only_selected_enrollments_assessment_corrections(self):
        Correction = django_apps.get_model("progress", "AssessmentCorrection")
        Session = django_apps.get_model("lectures", "Session")
        lesson = Session.objects.create(lecture=self.lecture_a, order=1)
        for kind, completed in (("exam", True), ("homework", False)):
            Correction.objects.create(
                tenant=self.tenant_a, session=lesson, enrollment=self.enrollment_a,
                source_type=kind, source_id=1, completed=completed, note="선택한 학생", updated_by=self.admin_a,
            )
        keep = []
        for tenant, session in (
            (self.tenant_a, lesson),
            (self.tenant_b, Session.objects.create(lecture=Lecture.objects.create(tenant=self.tenant_b, name="B"), order=1)),
        ):
            user = User.objects.create_user(username=f"retained-{tenant.pk}", tenant=tenant)
            student = Student.objects.create(tenant=tenant, user=user, ps_number="OTHER", name=self.student_a.name)
            other = Enrollment.objects.create(tenant=tenant, student=student, lecture=session.lecture)
            keep.append(Correction.objects.create(
                tenant=tenant, session=session, enrollment=other, source_type="exam", source_id=1, note="보존",
            ).pk)
        response = self._call(self.tenant_a, self.admin_a, [self.student_a.pk])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["deleted"], 1)
        self.assertFalse(Correction.objects.filter(enrollment_id=self.enrollment_a.pk).exists())
        self.assertEqual(Correction.objects.filter(pk__in=keep, note="보존").count(), 2)
        self.assertTrue(Session.objects.filter(pk=lesson.pk).exists())
        self.assertTrue(Submission.objects.filter(pk=self.sub_b.pk).exists())
        connection.check_constraints()

    def test_permanent_delete_rejects_inconsistent_assessment_corrections(self):
        Correction = django_apps.get_model("progress", "AssessmentCorrection")
        Session = django_apps.get_model("lectures", "Session")
        lesson = Session.objects.create(lecture=self.lecture_a, order=1)
        for owner, lecture in (
            (self.tenant_b, self.lecture_a),
            (self.tenant_a, Lecture.objects.create(tenant=self.tenant_b, name="Foreign")),
            (self.tenant_a, Lecture.objects.create(tenant=self.tenant_a, name="Other", title="Other course")),
        ):
            with self.subTest(tenant=owner.pk, lecture=lecture.pk):
                session = lesson if lecture == self.lecture_a else Session.objects.create(lecture=lecture, order=1)
                record = Correction.objects.create(
                    tenant=owner, session=session, enrollment=self.enrollment_a, source_type="exam", source_id=1, note="보존",
                )
                response = self._call(self.tenant_a, self.admin_a, [self.student_a.pk])
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data["code"], "cross_tenant_reference")
                self.assertTrue(Correction.objects.filter(pk=record.pk, note="보존").exists())
                self.assertTrue(Student.objects.filter(pk=self.student_a.pk).exists())
                self.assertTrue(Submission.objects.filter(pk=self.sub_a.pk).exists())
                record.delete()

    def test_permanent_delete_preserves_namesakes_homework_inspections(self):
        Inspection = django_apps.get_model("results", "HomeworkInspection")
        Session = django_apps.get_model("lectures", "Session")
        Homework = django_apps.get_model("homework_results", "Homework")
        session = Session.objects.create(lecture=self.lecture_a, order=1)
        homework = Homework.objects.create(tenant=self.tenant_a, session=session, title="Practice")
        owned = Inspection.objects.create(tenant=self.tenant_a, enrollment=self.enrollment_a, session=session,
                                          homework=homework, solved=0, total=5, feedback="Target")
        foreign_lecture = Lecture.objects.create(tenant=self.tenant_b, name="Foreign practice")
        foreign_session = Session.objects.create(lecture=foreign_lecture, order=1)
        foreign_homework = Homework.objects.create(tenant=self.tenant_b, session=foreign_session, title="Practice")
        preserved = []
        for tenant, other_session, other_homework in (
            (self.tenant_a, session, homework),
            (self.tenant_b, foreign_session, foreign_homework),
        ):
            user = User.objects.create_user(username=f"inspection-namesake-{tenant.pk}", tenant=tenant)
            student = Student.objects.create(tenant=tenant, user=user, ps_number="OTHER01", name=self.student_a.name)
            enrollment = Enrollment.objects.create(tenant=tenant, student=student, lecture=other_session.lecture)
            preserved.append(Inspection.objects.create(
                tenant=tenant, session=other_session, homework=other_homework, enrollment=enrollment,
                solved=3, total=5, feedback="Keep",
            ).pk)
        response = self._call(self.tenant_a, self.admin_a, [self.student_a.pk])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["deleted"], 1)
        self.assertFalse(Inspection.objects.filter(pk=owned.pk).exists())
        self.assertEqual(Inspection.objects.filter(pk__in=preserved, solved=3, total=5, feedback="Keep").count(), 2)
        self.assertTrue(Homework.objects.filter(pk=homework.pk).exists())

    def test_permanent_delete_blocks_inconsistent_homework_inspections_before_cleanup(self):
        Inspection = django_apps.get_model("results", "HomeworkInspection")
        Session = django_apps.get_model("lectures", "Session")
        Homework = django_apps.get_model("homework_results", "Homework")
        session = Session.objects.create(lecture=self.lecture_a, order=1)
        other_lecture = Lecture.objects.create(tenant=self.tenant_b, name="Foreign practice")
        other_session = Session.objects.create(lecture=other_lecture, order=1)
        homework = Homework.objects.create(tenant=self.tenant_a, session=session, title="Practice")
        for field, value in (
            ("tenant", self.tenant_b),
            ("session", other_session),
            ("homework", Homework.objects.create(tenant=self.tenant_b, session=session, title="Wrong owner")),
            ("homework", Homework.objects.create(tenant=self.tenant_a, session=other_session, title="Wrong session")),
        ):
            with self.subTest(field=field, value=value.pk):
                fields = {"tenant": self.tenant_a, "session": session, "homework": homework}
                fields[field] = value
                record = Inspection.objects.create(**fields, enrollment=self.enrollment_a, feedback="Keep")
                with self.assertRaises(StudentLifecycleError) as caught:
                    permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
                self.assertEqual(caught.exception.code, "cross_tenant_reference")
                self.assertTrue(Inspection.objects.filter(pk=record.pk, feedback="Keep").exists())
                self.assertTrue(Student.objects.filter(pk=self.student_a.pk).exists())
                self.assertTrue(Submission.objects.filter(pk=self.sub_a.pk).exists())
                record.delete()

    def test_homework_inspection_author_and_direct_enrollment_deletion(self):
        Inspection = django_apps.get_model("results", "HomeworkInspection")
        Session = django_apps.get_model("lectures", "Session")
        Homework = django_apps.get_model("homework_results", "Homework")
        session = Session.objects.create(lecture=self.lecture_a, order=1)
        homework = Homework.objects.create(tenant=self.tenant_a, session=session, title="Practice")
        author = User.objects.create_user(username="inspection-author", tenant=self.tenant_a)
        user = User.objects.create_user(username="inspection-direct-delete", tenant=self.tenant_a)
        student = Student.objects.create(tenant=self.tenant_a, user=user, ps_number="DIRECT01", name="Practice")
        enrollment = Enrollment.objects.create(tenant=self.tenant_a, student=student, lecture=self.lecture_a)
        inspection = Inspection.objects.create(
            tenant=self.tenant_a, session=session, homework=homework, enrollment=enrollment,
            updated_by=author, solved=2, total=5, feedback="Keep after author deletion",
        )

        author.delete()
        inspection.refresh_from_db()
        self.assertIsNone(inspection.updated_by_id)
        self.assertEqual((inspection.solved, inspection.total, inspection.feedback), (
            2, 5, "Keep after author deletion",
        ))

        enrollment.delete()
        self.assertFalse(Inspection.objects.filter(pk=inspection.pk).exists())
        self.assertTrue(Homework.objects.filter(pk=homework.pk).exists())
        self.assertTrue(Student.objects.filter(pk=student.pk).exists())

    def _parent_comment(self, *, tenant, lecture, enrollment, suffix):
        Session = django_apps.get_model("lectures", "Session")
        Comment = django_apps.get_model("results", "ParentAssessmentComment")
        Revision = django_apps.get_model("results", "ParentAssessmentCommentRevision")
        session = Session.objects.create(lecture=lecture, order=1, title=suffix)
        comment = Comment.objects.create(tenant=tenant, session=session, enrollment=enrollment,
            assessment_kind="exam", assessment_id=1, text=suffix, version=2, updated_by=self.admin_a)
        for version in (1, 2):
            Revision.objects.create(comment=comment, version=version, text=f"{suffix}-{version}", author=self.admin_a)
        return comment

    def test_permanent_delete_clears_only_the_owned_pending_homework_progress(self):
        Pending = django_apps.get_model("progress", "PendingHomeworkProgress")
        Session = django_apps.get_model("lectures", "Session")
        session = Session.objects.create(lecture=self.lecture_a, order=1, title="Pending")
        owned = Pending.objects.create(tenant=self.tenant_a, session=session, enrollment=self.enrollment_a)
        user = User.objects.create_user(username="preserve-pending", tenant=self.tenant_a)
        other = Student.objects.create(tenant=self.tenant_a, user=user, name="Other", ps_number="A-pending")
        enrollment = Enrollment.objects.create(tenant=self.tenant_a, student=other, lecture=self.lecture_a)
        kept = Pending.objects.create(tenant=self.tenant_a, session=session, enrollment=enrollment)
        response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["deleted"], 1)
        self.assertFalse(Pending.objects.filter(pk=owned.pk).exists())
        self.assertTrue(Pending.objects.filter(pk=kept.pk, revision=kept.revision).exists())

    def test_permanent_delete_rejects_mismatched_pending_homework_progress(self):
        Pending = django_apps.get_model("progress", "PendingHomeworkProgress")
        Session = django_apps.get_model("lectures", "Session")
        foreign = Lecture.objects.create(tenant=self.tenant_b, name="Foreign", title="Foreign")
        other = Lecture.objects.create(tenant=self.tenant_a, name="Other", title="Other")
        for tenant, lecture in ((self.tenant_b, self.lecture_a), (self.tenant_a, foreign), (self.tenant_a, other)):
            with self.subTest(tenant=tenant.pk, lecture=lecture.pk):
                session = Session.objects.create(lecture=lecture, order=1, title="Mismatched")
                pending = Pending.objects.create(tenant=tenant, session=session, enrollment=self.enrollment_a)
                with self.assertRaises(StudentLifecycleError) as error:
                    permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
                self.assertEqual(error.exception.code, "cross_tenant_reference")
                self.assertTrue(Pending.objects.filter(pk=pending.pk, revision=pending.revision).exists())
                self.assertTrue(Enrollment.objects.filter(pk=self.enrollment_a.pk).exists())
                self.assertTrue(Submission.objects.filter(pk=self.sub_a.pk).exists())
                pending.delete()

    def test_permanent_delete_cascades_parent_comments_and_revisions_only_for_owned_student(self):
        Comment = django_apps.get_model("results", "ParentAssessmentComment")
        Revision = django_apps.get_model("results", "ParentAssessmentCommentRevision")
        owned = self._parent_comment(tenant=self.tenant_a, lecture=self.lecture_a,
            enrollment=self.enrollment_a, suffix="Owned comment")
        foreign_user = User.objects.create_user(username="comment-foreign", tenant=self.tenant_b)
        foreign_student = Student.objects.create(tenant=self.tenant_b, user=foreign_user, name="Preserved", ps_number="B-comment")
        foreign_lecture = Lecture.objects.create(tenant=self.tenant_b, name="Foreign comment class")
        foreign_enrollment = Enrollment.objects.create(tenant=self.tenant_b, student=foreign_student, lecture=foreign_lecture)
        foreign = self._parent_comment(tenant=self.tenant_b, lecture=foreign_lecture,
            enrollment=foreign_enrollment, suffix="Preserved comment")
        response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["deleted"], 1)
        self.assertFalse(Comment.objects.filter(pk=owned.pk).exists())
        self.assertFalse(Revision.objects.filter(comment_id=owned.pk).exists())
        self.assertTrue(Comment.objects.filter(pk=foreign.pk, text="Preserved comment").exists())
        self.assertEqual(Revision.objects.filter(comment_id=foreign.pk).count(), 2)
        self.assertTrue(User.objects.filter(pk=self.admin_a.pk).exists())
        self.assertTrue(User.objects.filter(pk=foreign_user.pk).exists())
        self.assertTrue(Submission.objects.filter(pk=self.sub_b.pk).exists())

    def test_permanent_delete_denies_foreign_comment_tenant_or_session_before_cleanup(self):
        Comment = django_apps.get_model("results", "ParentAssessmentComment")
        Revision = django_apps.get_model("results", "ParentAssessmentCommentRevision")
        foreign_lecture = Lecture.objects.create(tenant=self.tenant_b, name="Foreign session")
        for tenant, lecture in ((self.tenant_b, self.lecture_a), (self.tenant_a, foreign_lecture)):
            with self.subTest(tenant=tenant.id, lecture=lecture.id):
                comment = self._parent_comment(tenant=tenant, lecture=lecture,
                    enrollment=self.enrollment_a, suffix="Corrupt cross tenant reference")
                with self.assertRaises(StudentLifecycleError) as raised:
                    permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.id])
                self.assertEqual(raised.exception.code, "cross_tenant_reference")
                self.assertTrue(Student.objects.filter(pk=self.student_a.pk).exists())
                self.assertTrue(Enrollment.objects.filter(pk=self.enrollment_a.pk).exists())
                self.assertTrue(Submission.objects.filter(pk=self.sub_a.pk).exists())
                self.assertTrue(Comment.objects.filter(pk=comment.pk).exists())
                self.assertEqual(Revision.objects.filter(comment_id=comment.pk).count(), 2)
                comment.delete()

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_permanent_delete_cleans_homework_preview_and_preserves_other_tenant(self, delete_object):
        preview_model = django_apps.get_model("submissions", "HomeworkMediaPreview")
        previews = []
        for tenant, submission in ((self.tenant_a, self.sub_a), (self.tenant_b, self.sub_b)):
            prefix = f"tenants/{tenant.pk}/ai/submissions/{submission.pk}"
            previews.append(preview_model.objects.create(
                tenant=tenant, submission=submission, source_media_id=f"legacy-{submission.pk}",
                source_key=f"{prefix}/original.mp4", source_fingerprint="a" * 64,
                object_key=f"{prefix}/compatible.mp4", status="ready",
            ))
        with self.captureOnCommitCallbacks(execute=True):
            response = self._call(self.tenant_a, self.admin_a, [self.student_a.pk])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(preview_model.objects.filter(pk=previews[0].pk).exists())
        self.assertTrue(preview_model.objects.filter(pk=previews[1].pk).exists())
        self.assertTrue(Submission.objects.filter(pk=self.sub_b.pk).exists())
        self.assertEqual({call.kwargs["key"] for call in delete_object.call_args_list},
                         {previews[0].source_key, previews[0].object_key})

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_permanent_delete_denies_cross_tenant_homework_preview_before_cleanup(self, delete_object):
        preview_model = django_apps.get_model("submissions", "HomeworkMediaPreview")
        preview = preview_model.objects.create(
            tenant=self.tenant_b, submission=self.sub_a, source_media_id=f"legacy-{self.sub_a.pk}",
            source_key=f"tenants/{self.tenant_b.pk}/ai/submissions/{self.sub_a.pk}/original.mp4",
            source_fingerprint="a" * 64,
        )
        with self.assertRaises(StudentLifecycleError) as raised:
            permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
        self.assertEqual(raised.exception.code, "cross_tenant_reference")
        self.assertTrue(preview_model.objects.filter(pk=preview.pk).exists())
        self.assertTrue(Student.objects.filter(pk=self.student_a.pk).exists())
        self.assertTrue(Submission.objects.filter(pk=self.sub_a.pk).exists())
        delete_object.assert_not_called()

    def test_permanent_delete_verifies_and_removes_only_weekly_recipient_records(self):
        from uuid import uuid4

        Session = django_apps.get_model("lectures", "Session")
        Guide = django_apps.get_model("results", "WeeklyGuide")
        Draft = django_apps.get_model("results", "WeeklyGuideStudent")
        Dispatch = django_apps.get_model("results", "WeeklyGuideDispatch")
        Publication = django_apps.get_model("results", "WeeklyGuidePublication")
        Delivery = django_apps.get_model("attendance", "ClassAttendanceAlertDelivery")
        Outbox = django_apps.get_model("messaging", "ScheduledNotification")
        session = Session.objects.create(lecture=self.lecture_a, order=1, title="주간 안내")
        foreign_lecture = Lecture.objects.create(tenant=self.tenant_b, name="다른 학원")
        foreign = Session.objects.create(lecture=foreign_lecture, order=1, title="다른 학원")
        guide = Guide.objects.create(session=session)
        dispatch = Dispatch.objects.create(session=session, actor_id=self.admin_a.pk, token_id=uuid4())
        draft = Draft.objects.create(guide=guide, enrollment=self.enrollment_a, completion_percent=20)
        publication = Publication.objects.create(dispatch=dispatch, enrollment=self.enrollment_a, body="안내")
        foreign_box = Outbox.objects.create(tenant=self.tenant_b, trigger="check_in_complete",
                                           send_at=timezone.now(), payload={})
        delivery = Delivery.objects.create(session=session, enrollment=self.enrollment_a, actor_id=self.admin_a.pk,
                                           status="PRESENT")
        for target, field, invalid, valid in (
            (guide, "session", foreign, session),
            (dispatch, "session", foreign, session),
            (delivery, "outbox", foreign_box, None),
        ):
            setattr(target, field, invalid)
            target.save(update_fields=[field])
            with self.assertRaises(StudentLifecycleError) as error:
                permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
            self.assertEqual(error.exception.code, "cross_tenant_reference")
            setattr(target, field, valid)
            target.save(update_fields=[field])
        result = permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
        self.assertEqual(result.deleted_count, 1)
        for record in (draft, publication, delivery):
            self.assertFalse(type(record).objects.filter(pk=record.pk).exists())
        for record in (guide, dispatch, foreign_box):
            self.assertTrue(type(record).objects.filter(pk=record.pk).exists())

    def test_review_usage_and_streams_follow_only_the_owned_student(self):
        from uuid import uuid4

        usage_model = django_apps.get_model("video", "VideoReviewWatchUsage")
        stream_model = django_apps.get_model("video", "VideoReviewWatchStream")
        owned = Video.objects.create(tenant=self.tenant_a, title="복습")
        foreign = Video.objects.create(tenant=self.tenant_b, title="다른 학원")
        usage = usage_model.objects.create(video=owned, student=self.student_a, used_ms=3000)
        stream = stream_model.objects.create(
            usage=usage, key=uuid4(), access_until=timezone.now(), user_id=self.user_x.pk, policy_version=1,
        )
        mismatch = usage_model.objects.create(video=foreign, student=self.student_a)
        with self.assertRaises(StudentLifecycleError) as error:
            permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
        self.assertEqual(error.exception.code, "cross_tenant_reference")
        self.assertTrue(stream_model.objects.filter(pk=stream.pk).exists())
        mismatch.delete()
        permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
        self.assertFalse(usage_model.objects.filter(pk=usage.pk).exists())
        self.assertFalse(stream_model.objects.filter(pk=stream.pk).exists())
        self.assertTrue(Video.objects.filter(pk=foreign.pk).exists())

    def _booklet_day(self, tenant, lecture):
        session = django_apps.get_model("lectures", "Session").objects.create(lecture=lecture, order=1)
        homework = django_apps.get_model("homework_results", "Homework").objects.create(
            tenant=tenant, session=session, title="QA weekly homework",
        )
        return django_apps.get_model("homework_results", "WeeklyOmrDay").objects.create(
            homework=homework, week=1, day=1, first_number=1, answer_key="12", question_types=["A", "B"],
        )

    def _booklet_peer(self, tenant, lecture, label):
        user = User.objects.create_user(username=f"qa-booklet-{label}", tenant=tenant)
        student = Student.objects.create(tenant=tenant, user=user, ps_number=label, name=self.student_a.name)
        return Enrollment.objects.create(tenant=tenant, student=student, lecture=lecture)

    def _booklet_photo(self, day, enrollment):
        submission = Submission.objects.create(
            tenant=enrollment.tenant, user=enrollment.student.user, enrollment=enrollment,
            target_type=Submission.TargetType.HOMEWORK, target_id=day.homework_id,
            source=Submission.Source.HOMEWORK_IMAGE, status=Submission.Status.DONE,
        )
        return SubmissionMedia.objects.create(
            tenant=enrollment.tenant, submission=submission, client_upload_id=uuid.uuid4(), upload_batch_id=uuid.uuid4(),
            fingerprint="a" * 64, object_key=f"tenants/{enrollment.tenant_id}/ai/submissions/{submission.pk}/qa.jpg",
            original_filename="qa.jpg", media_kind=SubmissionMedia.Kind.IMAGE, mime_type="image/jpeg",
            size=8, position=0, status=SubmissionMedia.Status.UPLOADED,
        )

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_permanent_delete_removes_only_selected_booklet_attempts_and_owned_photo(self, delete_object):
        responses = django_apps.get_model("homework_results", "WeeklyOmrResponse").objects
        day = self._booklet_day(self.tenant_a, self.lecture_a)
        foreign_lecture = Lecture.objects.create(tenant=self.tenant_b, name="QA foreign")
        other_day = self._booklet_day(self.tenant_b, foreign_lecture)
        photo = self._booklet_photo(day, self.enrollment_a)
        responses.create(day=day, enrollment=self.enrollment_a, choices="11")
        responses.create(day=day, enrollment=self.enrollment_a, attempt=2, via_photo=True, photo=photo,
                         choices="12", confirmed_by=self.admin_a)
        retained = []
        for tenant, lecture, booklet, label in (
            (self.tenant_a, self.lecture_a, day, "QA-SAME"), (self.tenant_b, foreign_lecture, other_day, "QA-OTHER"),
        ):
            peer = self._booklet_peer(tenant, lecture, label)
            evidence = self._booklet_photo(booklet, peer)
            author = self.admin_a if tenant == self.tenant_a else self.user_x
            retained.append(responses.create(day=booklet, enrollment=peer, via_photo=True, photo=evidence,
                                             choices="21", confirmed_by=author))
        with self.captureOnCommitCallbacks(execute=True):
            result = self._call(self.tenant_a, self.admin_a, [self.student_a.pk])
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data["deleted"], 1)
        self.assertFalse(responses.filter(enrollment_id=self.enrollment_a.pk).exists())
        self.assertFalse(SubmissionMedia.objects.filter(pk=photo.pk).exists())
        delete_object.assert_called_once()
        self.assertEqual(delete_object.call_args.kwargs["key"], photo.object_key)
        for row in retained:
            self.assertTrue(responses.filter(pk=row.pk, choices="21", photo_id=row.photo_id, confirmed_by_id=row.confirmed_by_id).exists())
            self.assertTrue(SubmissionMedia.objects.filter(pk=row.photo_id, object_key=row.photo.object_key).exists())
        for booklet in (day, other_day):
            booklet.refresh_from_db()
            self.assertEqual((booklet.answer_key, booklet.question_types), ("12", ["A", "B"]))
        self.assertTrue(User.objects.filter(pk=self.admin_a.pk).exists())

    @patch("apps.infrastructure.storage.r2.delete_object_r2_ai")
    def test_mismatched_booklet_day_or_photo_blocks_deletion_before_storage(self, delete_object):
        responses = django_apps.get_model("homework_results", "WeeklyOmrResponse").objects
        day = self._booklet_day(self.tenant_a, self.lecture_a)
        other_lecture = Lecture.objects.create(tenant=self.tenant_b, name="QA foreign")
        foreign_day = self._booklet_day(self.tenant_b, other_lecture)
        peer = self._booklet_peer(self.tenant_a, self.lecture_a, "QA-SAME")
        foreign = self._booklet_peer(self.tenant_b, other_lecture, "QA-OTHER")
        photo = self._booklet_photo(day, self.enrollment_a)
        peer_photo, foreign_photo = self._booklet_photo(day, peer), self._booklet_photo(foreign_day, foreign)
        own = responses.create(enrollment=self.enrollment_a, day=day, photo=photo, via_photo=True)
        for enrollment, booklet, evidence, error in (
            (self.enrollment_a, foreign_day, None, "cross_tenant_reference"),
            (self.enrollment_a, day, foreign_photo, "cross_tenant_reference"),
            (self.enrollment_a, day, peer_photo, "storage_cleanup_scope_mismatch"),
            (peer, day, photo, "storage_cleanup_scope_mismatch"),
            (foreign, foreign_day, photo, "storage_cleanup_scope_mismatch"),
        ):
            with self.subTest(enrollment=enrollment.pk, day=booklet.pk, photo=evidence and evidence.pk):
                conflict = responses.create(enrollment=enrollment, day=booklet, photo=evidence, via_photo=bool(evidence), attempt=2)
                with self.captureOnCommitCallbacks(execute=True), self.assertRaises(StudentLifecycleError) as caught:
                    permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
                self.assertEqual(caught.exception.code, error)
                self.assertTrue(responses.filter(pk=own.pk, photo=photo).exists())
                self.assertTrue(responses.filter(pk=conflict.pk, photo=evidence).exists())
                self.assertTrue(SubmissionMedia.objects.filter(pk=photo.pk).exists())
                self.assertTrue(Student.objects.filter(pk=self.student_a.pk).exists())
                self.assertFalse(SubmissionStorageCleanupIntent.objects.exists())
                delete_object.assert_not_called()
                conflict.delete()

        with self.captureOnCommitCallbacks(execute=True):
            result = self._call(self.tenant_a, self.admin_a, [self.student_a.pk])
        self.assertEqual(result.status_code, 200, result.data)
        self.assertFalse(responses.filter(pk=own.pk).exists())
        self.assertEqual(delete_object.call_args.kwargs["key"], photo.object_key)
        self.assertTrue(SubmissionMedia.objects.filter(pk=foreign_photo.pk).exists())
        self.assertTrue(SubmissionMedia.objects.filter(pk=peer_photo.pk).exists())

    def test_private_question_and_homework_decisions_are_scoped_before_enrollment_purge(self):
        Post = django_apps.get_model("community", "PostEntity")
        Route = django_apps.get_model("community", "QnaPostEnrollment")
        Decision = django_apps.get_model("progress", "HomeworkFileAcceptance")
        Session = django_apps.get_model("lectures", "Session")
        Homework = django_apps.get_model("homework_results", "Homework")
        post = Post.objects.create(
            tenant=self.tenant_a, post_type="qna", title="질문", created_by=self.student_a, author_role="student",
        )
        route = Route.objects.create(post=post, enrollment=self.enrollment_a)
        session = Session.objects.create(lecture=self.lecture_a, order=1, title="과제")
        second = Session.objects.create(lecture=self.lecture_a, order=2, title="다른 차시")
        homework = Homework.objects.create(tenant=self.tenant_a, session=session, title="파일 과제")
        decision = Decision.objects.create(
            tenant=self.tenant_a, enrollment=self.enrollment_a, session=session, homework=homework,
        )
        peer = self._booklet_peer(self.tenant_a, self.lecture_a, "QA-PEER")
        for obj, field, invalid, valid in (
            (post, "tenant", self.tenant_b, self.tenant_a),
            (post, "created_by", peer.student, self.student_a),
            (decision, "tenant", self.tenant_b, self.tenant_a),
            (decision, "session", second, session),
            (homework, "tenant", self.tenant_b, self.tenant_a),
        ):
            setattr(obj, field, invalid)
            obj.save(update_fields=[field])
            with self.assertRaises(StudentLifecycleError) as error:
                permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
            self.assertEqual(error.exception.code, "cross_tenant_reference")
            self.assertTrue(Route.objects.filter(pk=route.pk).exists())
            self.assertTrue(Decision.objects.filter(pk=decision.pk).exists())
            setattr(obj, field, valid)
            obj.save(update_fields=[field])
        permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
        self.assertFalse(Route.objects.filter(pk=route.pk).exists())
        self.assertFalse(Decision.objects.filter(pk=decision.pk).exists())
        self.assertTrue(Post.objects.filter(pk=post.pk, created_by=None).exists())
        self.assertTrue(Homework.objects.filter(pk=homework.pk).exists())
        self.assertTrue(Enrollment.objects.filter(pk=peer.pk).exists())

    def test_read_and_file_activity_purge_keeps_parent_sibling_and_shared_material(self):
        Post = django_apps.get_model("community", "PostEntity")
        Attachment = django_apps.get_model("community", "PostAttachment")
        Read = django_apps.get_model("community", "ResourceRead")
        Usage = django_apps.get_model("community", "ResourceUse")
        post = Post.objects.create(tenant=self.tenant_a, post_type="materials", title="공용 자료")
        item = Attachment.objects.create(
            tenant=self.tenant_a, post=post, original_name="test.pdf", watermark_level="light",
            r2_key=f"tenants/{self.tenant_a.pk}/community/posts/{post.pk}/test.pdf",
        )
        sibling = self._booklet_peer(self.tenant_a, self.lecture_a, "SIBLING").student
        guardian = User.objects.create_user(username="qa-parent-reader", tenant=self.tenant_a)
        TenantMembership.ensure_active(tenant=self.tenant_a, user=guardian, role="parent")
        for student, actor, role in (
            (self.student_a, guardian, "parent"), (self.student_a, self.user_x, "student"),
            (sibling, guardian, "parent"),
        ):
            identity = {"student": student, "actor": actor, "actor_role": role}
            Read.objects.create(post=post, read_at=timezone.now(), **identity)
            Usage.objects.create(attachment=item, last_at=timezone.now(), preview_count=1, **identity)
        for record in (post, item):
            type(record).objects.filter(pk=record.pk).update(tenant=self.tenant_b)
            with self.assertRaises(StudentLifecycleError) as error:
                permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
            self.assertEqual(error.exception.code, "cross_tenant_reference")
            self.assertEqual(Read.objects.filter(post=post).count(), 3)
            self.assertEqual(Usage.objects.filter(attachment=item).count(), 3)
            type(record).objects.filter(pk=record.pk).update(tenant=self.tenant_a)
        permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
        self.assertEqual(Read.objects.get(post=post).student_id, sibling.pk)
        self.assertEqual(Usage.objects.get(attachment=item).student_id, sibling.pk)
        self.assertTrue(Attachment.objects.filter(post=post, pk=item.pk, watermark_level="light").exists())
        self.assertTrue(User.objects.filter(pk=guardian.pk).exists())

    def test_video_prompts_and_scan_decisions_follow_only_selected_enrollment(self):
        from uuid import uuid4

        Request = django_apps.get_model("video", "VideoWatchRequest")
        Exam = django_apps.get_model("exams", "Exam")
        Attempt = django_apps.get_model("results", "ExamAttempt")
        Result = django_apps.get_model("results", "Result")
        Publication = django_apps.get_model("results", "ScanPublication")
        peer = self._booklet_peer(self.tenant_a, self.lecture_a, "PUBLICATION")
        video = Video.objects.create(tenant=self.tenant_a, title="강의")
        foreign_video = Video.objects.create(tenant=self.tenant_b, title="다른 학원")
        exam = Exam.objects.create(tenant=self.tenant_a, title="공동 시험")
        foreign_exam = Exam.objects.create(tenant=self.tenant_b, title="다른 학원")
        for enrollment in (peer, self.enrollment_a):
            request = Request.objects.create(enrollment=enrollment, video=video)
            attempt = Attempt.objects.create(enrollment=enrollment, exam=exam, attempt_index=1)
            result = Result.objects.create(enrollment=enrollment, target_type="exam", target_id=exam.pk, attempt=attempt)
            Publication.objects.create(
                result=result, reviewed_source="a" * 64, revision=uuid4(), reviewed_by_id=self.admin_a.pk, published=True,
            )
        for record, field, invalid, valid in (
            (request, "video", foreign_video, video),
            (result, "target_id", foreign_exam.pk, exam.pk),
            (result, "attempt", Attempt.objects.get(enrollment=peer), attempt),
        ):
            type(record).objects.filter(pk=record.pk).update(**{field: invalid})
            with self.assertRaises(StudentLifecycleError) as error:
                permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
            self.assertEqual(error.exception.code, "cross_tenant_reference")
            self.assertEqual(Publication.objects.filter(result__target_type="exam").count(), 2)
            self.assertTrue(Request.objects.filter(pk=request.pk).exists())
            type(record).objects.filter(pk=record.pk).update(**{field: valid})
        permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.pk])
        self.assertEqual(Request.objects.get(video=video).enrollment_id, peer.pk)
        self.assertEqual(Publication.objects.get(result__target_id=exam.pk).result.enrollment_id, peer.pk)
        self.assertTrue(Exam.objects.filter(pk=exam.pk).exists())
        self.assertTrue(Video.objects.filter(pk=video.pk).exists())

    def test_permanent_delete_relation_contract_matches_model_graph(self):
        """신규 Student/Submission FK가 수동 삭제 그래프에서 누락되지 않게 한다."""
        student_relations = {
            (relation.related_model._meta.db_table, relation.field.column)
            for relation in Student._meta.related_objects
        }
        submission_relations = {
            (relation.related_model._meta.db_table, relation.field.column)
            for relation in Submission._meta.related_objects
        }

        self.assertEqual(student_relations, PERMANENT_DELETE_STUDENT_RELATIONS)
        self.assertEqual(submission_relations, PERMANENT_DELETE_SUBMISSION_RELATIONS)
        enrollment_relation_labels = {
            relation.related_model._meta.label
            for relation in Enrollment._meta.get_fields(include_hidden=True)
            if relation.auto_created and relation.is_relation and not relation.related_model._meta.auto_created
        }
        self.assertEqual(
            enrollment_relation_labels,
            set(PERMANENT_DELETE_ENROLLMENT_TENANT_PATHS),
        )
        self.assertEqual({
            relation.related_model._meta.label
            for relation in django_apps.get_model("results", "Result")._meta.get_fields(include_hidden=True)
            if relation.auto_created and relation.is_relation and not relation.related_model._meta.auto_created
        }, {"results.ResultItem", "results.ScanPublication"})

    def test_storage_owner_registry_matches_all_scalar_key_fields(self):
        """새 object-store key 필드는 공유 참조 registry 누락 시 즉시 실패한다."""
        storage_field_names = {field_name for _, _, _, field_name in STORAGE_OBJECT_REFERENCE_FIELDS}
        discovered = {
            (model._meta.app_label, model.__name__, field.name)
            for model in django_apps.get_models()
            for field in model._meta.fields
            if field.name in storage_field_names
            and model is not SubmissionStorageCleanupIntent
        }
        registered = {
            (app_label, model_name, field_name)
            for _, app_label, model_name, field_name in STORAGE_OBJECT_REFERENCE_FIELDS
        }

        self.assertEqual(discovered, registered)
        self.assertIn(
            ("ai", "exams", "ExamAsset", "file_key"),
            STORAGE_OBJECT_REFERENCE_FIELDS,
        )
        self.assertIn(
            ("storage", "exams", "ExamAsset", "file_key"),
            STORAGE_OBJECT_REFERENCE_FIELDS,
        )

    def test_deleted_tenant_pending_reset_removed_even_when_user_retained(self):
        """삭제되는 테넌트의 pending reset은 User가 다른 테넌트에 남아도 정리."""
        create_pending_password_reset(self.user_x, "12345678")

        resp = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(resp.status_code, 200, f"응답: {resp.data}")
        self.assertTrue(User.objects.filter(id=self.user_x.id).exists())
        self.assertFalse(
            PendingPasswordReset.objects.filter(tenant=self.tenant_a, user=self.user_x).exists()
        )

    def test_soft_then_permanent_delete_keeps_cross_tenant_account_active(self):
        """실제 soft delete 경유 후에도 다른 테넌트 계정이 잠기지 않는다."""
        user = User.objects.create_user(
            username="shared_soft_delete",
            password="test1234",
            tenant=self.tenant_a,
            phone="01012121212",
            name="공유계정",
        )
        TenantMembership.ensure_active(tenant=self.tenant_a, user=user, role="student")
        TenantMembership.ensure_active(tenant=self.tenant_b, user=user, role="teacher")
        student = Student.objects.create(
            tenant=self.tenant_a,
            user=user,
            ps_number="A-SHARED",
            name="공유계정학생",
            phone="01012121212",
            parent_phone="01034343434",
            omr_code="12121212",
        )

        soft_delete_student(student, tenant=self.tenant_a)
        user.refresh_from_db()

        self.assertTrue(user.is_active)
        self.assertFalse(TenantMembership.objects.get(tenant=self.tenant_a, user=user).is_active)
        self.assertTrue(TenantMembership.objects.get(tenant=self.tenant_b, user=user).is_active)

        permanently_delete_students(tenant=self.tenant_a, student_ids=[student.id])
        user.refresh_from_db()

        self.assertTrue(user.is_active)
        self.assertFalse(Student.objects.filter(id=student.id).exists())
        self.assertFalse(TenantMembership.objects.filter(tenant=self.tenant_a, user=user).exists())
        self.assertTrue(TenantMembership.objects.filter(tenant=self.tenant_b, user=user).exists())

    def test_user_deleted_when_orphaned(self):
        """멤버십이 전부 삭제되면 User도 삭제."""
        create_pending_password_reset(self.user_x, "12345678")
        refresh = RefreshToken.for_user(self.user_x)
        refresh.blacklist()
        self.assertTrue(OutstandingToken.objects.filter(user=self.user_x).exists())
        self.assertTrue(BlacklistedToken.objects.filter(token__user=self.user_x).exists())
        TenantMembership.objects.filter(tenant=self.tenant_b, user=self.user_x).delete()
        Submission.objects.filter(tenant=self.tenant_b, user=self.user_x).delete()

        resp = self._call(self.tenant_a, self.admin_a, [self.student_a.id])
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertFalse(User.objects.filter(id=self.user_x.id).exists(),
                         "orphan User는 삭제되어야 함")
        self.assertFalse(PendingPasswordReset.objects.filter(user=self.user_x).exists())
        self.assertFalse(OutstandingToken.objects.filter(user_id=self.user_x.id).exists())
        self.assertFalse(BlacklistedToken.objects.filter(token__user_id=self.user_x.id).exists())

    def test_same_tenant_parent_profile_keeps_membership_and_user(self):
        """같은 테넌트에 남은 계정 프로필이 있으면 멤버십과 User를 보존."""
        TenantMembership.objects.filter(tenant=self.tenant_b, user=self.user_x).delete()
        Submission.objects.filter(tenant=self.tenant_b, user=self.user_x).delete()
        Parent.objects.create(
            tenant=self.tenant_a,
            user=self.user_x,
            name="학생X 보호자",
            phone="01088889999",
        )
        resp = self._call(self.tenant_a, self.admin_a, [self.student_a.id])

        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Student.objects.filter(id=self.student_a.id).exists())
        self.assertTrue(User.objects.filter(id=self.user_x.id).exists())
        self.assertTrue(Parent.objects.filter(tenant=self.tenant_a, user=self.user_x).exists())
        self.assertTrue(TenantMembership.objects.filter(tenant=self.tenant_a, user=self.user_x).exists())

    def test_same_tenant_teacher_membership_without_staff_profile_is_preserved(self):
        """학생 프로필 삭제가 같은 테넌트의 staff/teacher 권한을 제거하지 않는다."""
        teacher_user = User.objects.create_user(
            username="student_teacher_shared",
            password="test1234",
            tenant=self.tenant_a,
            is_staff=True,
            name="선생공유",
        )
        TenantMembership.ensure_active(tenant=self.tenant_a, user=teacher_user, role="teacher")
        student = Student.objects.create(
            tenant=self.tenant_a,
            user=teacher_user,
            ps_number="_del_903_TEACHER_SHARED",
            name="선생공유학생",
            phone="",
            parent_phone="01055556666",
            omr_code="55556666",
            deleted_at=timezone.now(),
        )

        permanently_delete_students(tenant=self.tenant_a, student_ids=[student.id])

        self.assertFalse(Student.objects.filter(id=student.id).exists())
        self.assertTrue(User.objects.filter(id=teacher_user.id).exists())
        self.assertTrue(
            TenantMembership.objects.filter(
                tenant=self.tenant_a,
                user=teacher_user,
                role="teacher",
                is_active=True,
            ).exists()
        )

    def test_video_comment_replies_deleted_with_student_comment(self):
        """학생 댓글에 달린 답글이 있어도 영구삭제 그래프가 댓글 트리를 정리."""
        other_user = User.objects.create_user(
            username="video_reply_student",
            password="test1234",
            tenant=self.tenant_a,
            name="댓글학생",
        )
        other_student = Student.objects.create(
            tenant=self.tenant_a,
            user=other_user,
            ps_number="A-VIDEO-REPLY",
            name="댓글학생",
            phone="01023232323",
            parent_phone="01045454545",
            omr_code="23232323",
        )
        video = Video.objects.create(
            tenant=self.tenant_a,
            session=None,
            title="댓글 테스트",
            status=Video.Status.READY,
        )
        parent_comment = VideoComment.objects.create(
            tenant=self.tenant_a,
            video=video,
            author_student=self.student_a,
            content="삭제될 댓글",
        )
        VideoComment.objects.create(
            tenant=self.tenant_a,
            video=video,
            author_student=other_student,
            parent=parent_comment,
            content="답글",
        )

        permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.id])

        self.assertFalse(VideoComment.objects.filter(id=parent_comment.id).exists())
        self.assertFalse(VideoComment.objects.filter(parent_id=parent_comment.id).exists())

    def test_student_push_cleanup_rejects_foreign_relations_and_preserves_other_devices(self):
        device = django_apps.get_model("teacher_app", "StudentPushDevice")
        target = device.objects.create(
            tenant=self.tenant_a, user=self.user_x, student=self.student_a, endpoint="https://web.push.apple.com/qa-a",
        )
        other_user = User.objects.create_user(username="qa-push-b", tenant=self.tenant_b, name="학생B")
        other_student = Student.objects.create(
            tenant=self.tenant_b, user=other_user, name="학생B", ps_number="B-PUSH",
            phone="01012345678", parent_phone="01000001001", omr_code="88888888",
        )
        other = device.objects.create(
            tenant=self.tenant_b, user=other_user, student=other_student, endpoint="https://web.push.apple.com/qa-b",
        )
        Chat = django_apps.get_model("teacher_app", "ChatPushDevice")
        Delivery = django_apps.get_model("teacher_app", "ChatPushDelivery")
        chats = [
            Chat.objects.create(tenant=row.tenant, user=row.user, endpoint=row.endpoint, learning_device=row)
            for row in (target, other)
        ]
        deliveries = [Delivery.objects.create(device=row, message_id=1) for row in chats]
        device.objects.filter(pk=other.pk).update(student=self.student_a)
        with self.assertRaises(StudentLifecycleError) as ctx:
            permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.id])
        self.assertEqual(ctx.exception.code, "cross_tenant_reference")
        self.assertTrue(device.objects.filter(pk=target.pk).exists())
        device.objects.filter(pk=other.pk).update(student=other_student)
        for change in ({"tenant": self.tenant_b}, {"user": other_user}, {"endpoint": "https://example.invalid"}):
            with self.subTest(field=next(iter(change))):
                Chat.objects.filter(pk=chats[0].pk).update(**change)
                self.assertEqual(self._call(self.tenant_a, self.admin_a, [self.student_a.pk]).status_code, 409)
                self.assertTrue(Delivery.objects.filter(pk=deliveries[0].pk).exists())
                self.assertTrue(Submission.objects.filter(pk=self.sub_a.pk).exists())
                Chat.objects.filter(pk=chats[0].pk).update(tenant=self.tenant_a, user=self.user_x, endpoint=target.endpoint)
        response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(Chat.objects.filter(pk=chats[0].pk).exists())
        self.assertFalse(Delivery.objects.filter(pk=deliveries[0].pk).exists())
        self.assertTrue(Delivery.objects.filter(pk=deliveries[1].pk, device=chats[1]).exists())
        self.assertFalse(device.objects.filter(pk=target.pk).exists())
        self.assertTrue(device.objects.filter(pk=other.pk, student=other_student, tenant=self.tenant_b).exists())
        connection.check_constraints()

    def test_omr_reassignment_keeps_current_owner_and_detaches_only_previous_enrollment(self):
        peer = self._booklet_peer(self.tenant_a, self.lecture_a, "reassigned")
        kept = Submission.objects.create(
            tenant=self.tenant_a, user=peer.student.user, enrollment=peer,
            target_type="exam", target_id=1, source="omr_manual", status="done",
        )
        old = OMRStudentMatch.objects.create(
            tenant=self.tenant_a, submission=kept, enrollment=self.enrollment_a, is_current=True,
        )
        self.assertEqual(self._call(self.tenant_a, self.admin_a, [self.student_a.pk]).status_code, 409)
        old.refresh_from_db()
        self.assertTrue(old.is_current)
        old.is_current = False
        old.submission = self.sub_b
        old.save()
        self.assertEqual(self._call(self.tenant_a, self.admin_a, [self.student_a.pk]).status_code, 409)
        old.refresh_from_db()
        self.assertEqual(old.enrollment_id, self.enrollment_a.pk)
        old.submission = kept
        old.save()
        current = OMRStudentMatch.objects.create(
            tenant=self.tenant_a, submission=kept, enrollment=peer, is_current=True,
        )
        response = self._call(self.tenant_a, self.admin_a, [self.student_a.id])
        self.assertEqual(response.status_code, 200, response.data)
        old.refresh_from_db()
        self.assertIsNone(old.enrollment_id)
        self.assertFalse(old.is_current)
        self.assertTrue(OMRStudentMatch.objects.filter(
            pk=current.pk, submission=kept, submission__enrollment=peer, enrollment=peer, is_current=True,
        ).exists())
        connection.check_constraints()

    def test_cross_tenant_student_reference_blocks_permanent_delete(self):
        """테넌트가 틀어진 child row는 조용히 삭제하지 않고 중단."""
        SessionParticipant.objects.create(
            tenant=self.tenant_b,
            student=self.student_a,
            status=SessionParticipant.Status.BOOKED,
        )

        with self.assertRaises(StudentLifecycleError) as ctx:
            permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.id])

        self.assertEqual(ctx.exception.code, "cross_tenant_reference")
        self.assertTrue(Student.objects.filter(id=self.student_a.id).exists())

    def test_cross_tenant_student_id_rejected(self):
        """다른 테넌트 학생 ID → deleted=0."""
        other_user = User.objects.create_user(
            username="t_b_stu", password="test1234", tenant=self.tenant_b, name="학생B",
        )
        other_stu = Student.objects.create(
            tenant=self.tenant_b, user=other_user,
            ps_number="B001", name="학생B",
            phone="01055550000", parent_phone="01066660000", omr_code="55550000",
        )
        other_stu.deleted_at = timezone.now()
        other_stu.save(update_fields=["deleted_at"])

        resp = self._call(self.tenant_a, self.admin_a, [other_stu.id])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data.get("deleted"), 0)
        self.assertTrue(Student.objects.filter(id=other_stu.id).exists())

    def test_service_deletes_fee_and_section_assignment_dependencies(self):
        """영구삭제 SSOT가 현재 Student/Enrollment FK 의존 row를 함께 정리."""
        section = Section.objects.create(
            tenant=self.tenant_a,
            lecture=self.lecture_a,
            label="A",
            section_type="CLASS",
            day_of_week=0,
            start_time="10:00",
        )
        SectionAssignment.objects.create(
            tenant=self.tenant_a,
            enrollment=self.enrollment_a,
            class_section=section,
        )
        template = FeeTemplate.objects.create(
            tenant=self.tenant_a,
            name="월수강료",
            fee_type=FeeTemplate.FeeType.TUITION,
            amount=100000,
        )
        StudentFee.objects.create(
            tenant=self.tenant_a,
            student=self.student_a,
            fee_template=template,
            enrollment=self.enrollment_a,
        )
        invoice = StudentInvoice.objects.create(
            tenant=self.tenant_a,
            student=self.student_a,
            invoice_number=f"FEE-2026-05-{self.student_a.id}",
            billing_year=2026,
            billing_month=5,
            total_amount=100000,
            due_date=timezone.localdate() + timedelta(days=7),
        )
        InvoiceItem.objects.create(
            tenant=self.tenant_a,
            invoice=invoice,
            description="월수강료",
            amount=100000,
        )
        FeePayment.objects.create(
            tenant=self.tenant_a,
            invoice=invoice,
            student=self.student_a,
            amount=100000,
            payment_method="CASH",
            paid_at=timezone.now(),
        )

        result = permanently_delete_students(
            tenant=self.tenant_a,
            student_ids=[self.student_a.id],
        )

        self.assertEqual(result.deleted_count, 1)
        self.assertFalse(SectionAssignment.objects.filter(enrollment=self.enrollment_a).exists())
        self.assertFalse(StudentFee.objects.filter(student_id=self.student_a.id).exists())
        self.assertFalse(StudentInvoice.objects.filter(student_id=self.student_a.id).exists())
        self.assertFalse(InvoiceItem.objects.filter(invoice=invoice).exists())
        self.assertFalse(FeePayment.objects.filter(student_id=self.student_a.id).exists())
        self.assertFalse(Student.objects.filter(id=self.student_a.id).exists())

    def test_permanent_delete_scopes_wrong_number_reports_and_exam_access(self):
        from django.apps import apps

        exam_model = apps.get_model("exams", "Exam")
        access_model = apps.get_model("exams", "ExamOnlineAccess")
        collections = apps.get_model("results", "WrongNoteCollection")
        reports = apps.get_model("results", "WrongNoteReport")
        exam = exam_model.objects.create(tenant=self.tenant_a, title="local")
        foreign = exam_model.objects.create(tenant=self.tenant_b, title="foreign")
        access = access_model.objects.create(
            exam=foreign, student=self.student_a, attempt_number=1, online_allowed=False,
        )
        group = collections.objects.create(lecture=self.lecture_a, exam=exam, sheet_version="initial")
        report = reports.objects.create(
            collection=group, enrollment=self.enrollment_a, numbers=[1], sheet_version="initial",
        )

        def assert_blocked():
            with self.assertRaises(StudentLifecycleError) as caught:
                permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.id])
            self.assertEqual(caught.exception.code, "cross_tenant_reference")
            self.assertTrue(reports.objects.filter(pk=report.pk).exists())
            self.assertTrue(access_model.objects.filter(pk=access.pk).exists())

        assert_blocked()
        access_model.objects.filter(pk=access.pk).update(exam=exam)
        collections.objects.filter(pk=group.pk).update(exam=foreign)
        assert_blocked()
        collections.objects.filter(pk=group.pk).update(exam=exam)
        result = permanently_delete_students(tenant=self.tenant_a, student_ids=[self.student_a.id])
        self.assertEqual(result.deleted_count, 1)
        self.assertFalse(reports.objects.filter(pk=report.pk).exists())
        self.assertFalse(access_model.objects.filter(pk=access.pk).exists())
        self.assertTrue(collections.objects.filter(pk=group.pk).exists())
        self.assertTrue(exam_model.objects.filter(pk=foreign.pk).exists())

    def test_permanent_delete_waits_for_running_wrong_note_pdf(self):
        from django.apps import apps

        wrong_note_pdf = apps.get_model("results", "WrongNotePDF")
        wrong_note_pdf.objects.create(
            enrollment_id=self.enrollment_a.id,
            lecture_id=self.lecture_a.id,
            status="RUNNING",
        )

        with self.assertRaisesRegex(StudentLifecycleError, "PDF 생성이 끝난 뒤"):
            permanently_delete_students(
                tenant=self.tenant_a,
                student_ids=[self.student_a.id],
            )

        self.assertTrue(Student.objects.filter(id=self.student_a.id).exists())
        self.assertTrue(
            Enrollment.objects.filter(id=self.enrollment_a.id).exists()
        )

    def test_service_deletes_omr_fact_dependencies_before_submission(self):
        """OMR fact row가 붙은 submission도 학생 영구삭제에서 FK 오류 없이 정리된다."""
        run = OMRRecognitionRun.objects.create(
            tenant=self.tenant_a,
            submission=self.sub_a,
            job_id="omr-delete-test",
            status="done",
        )
        OMRDetectedAnswer.objects.create(
            tenant=self.tenant_a,
            submission=self.sub_a,
            recognition_run=run,
            question_number=1,
            exam_question_id=101,
            answer="1",
            status="detected",
        )
        OMRStudentMatch.objects.create(
            tenant=self.tenant_a,
            submission=self.sub_a,
            enrollment_id=self.enrollment_a.id,
            status=OMRStudentMatch.Status.CONFIRMED,
            method=OMRStudentMatch.Method.MANUAL,
        )

        result = permanently_delete_students(
            tenant=self.tenant_a,
            student_ids=[self.student_a.id],
        )

        self.assertEqual(result.deleted_count, 1)
        self.assertFalse(OMRDetectedAnswer.objects.filter(submission=self.sub_a).exists())
        self.assertFalse(OMRStudentMatch.objects.filter(submission=self.sub_a).exists())
        self.assertFalse(OMRRecognitionRun.objects.filter(submission=self.sub_a).exists())
        self.assertFalse(Submission.objects.filter(id=self.sub_a.id).exists())
        self.assertFalse(Student.objects.filter(id=self.student_a.id).exists())

    def test_duplicate_cleanup_command_preserves_other_tenant_user_data(self):
        """중복 삭제 정리 명령도 영구삭제 SSOT를 사용해 cross-tenant User를 보존."""
        keep_user = User.objects.create_user(
            username="dup_keep", password="test1234", tenant=self.tenant_a, name="Keep",
        )
        remove_user = User.objects.create_user(
            username="dup_remove", password="test1234", tenant=self.tenant_a, name="Remove",
        )
        TenantMembership.ensure_active(tenant=self.tenant_a, user=keep_user, role="student")
        TenantMembership.ensure_active(tenant=self.tenant_a, user=remove_user, role="student")
        TenantMembership.ensure_active(tenant=self.tenant_b, user=remove_user, role="teacher")
        keep = Student.objects.create(
            tenant=self.tenant_a,
            user=keep_user,
            ps_number="_del_900_DUPKEEP",
            name="중복학생",
            phone="",
            parent_phone="01077778888",
            omr_code="77778888",
            deleted_at=timezone.now() - timedelta(days=2),
        )
        remove = Student.objects.create(
            tenant=self.tenant_a,
            user=remove_user,
            ps_number="_del_901_DUPREMOVE",
            name="중복학생",
            phone="",
            parent_phone="01077778888",
            omr_code="77778888",
            deleted_at=timezone.now() - timedelta(days=1),
        )
        Submission.objects.create(
            tenant=self.tenant_b,
            user=remove_user,
            enrollment_id=None,
            target_type="exam",
            target_id=77,
            source="omr_manual",
            status="done",
        )

        call_command("check_deleted_student_duplicates", "--fix", stdout=StringIO())

        self.assertTrue(Student.objects.filter(id=keep.id).exists())
        self.assertFalse(Student.objects.filter(id=remove.id).exists())
        self.assertTrue(User.objects.filter(id=remove_user.id).exists())
        self.assertTrue(TenantMembership.objects.filter(tenant=self.tenant_b, user=remove_user).exists())
        self.assertTrue(Submission.objects.filter(tenant=self.tenant_b, user=remove_user).exists())

    def test_withdrawals_are_retained_until_manual_deletion(self):
        academy = Tenant.objects.create(code="qa-long-term", name="QA")
        user = User.objects.create_user(username="qa-withdrawn", tenant=academy)
        TenantMembership.ensure_active(tenant=academy, user=user, role="student")
        student = Student.objects.create(
            user=user, tenant=academy, name="QA", ps_number="ARCHIVE", omr_code="88887777",
        )
        soft_delete_student(student, tenant=academy)
        Student.objects.filter(pk=student.pk).update(deleted_at=timezone.now() - timedelta(days=365))
        call_command("purge_deleted_students", "--days", "30", stdout=StringIO())
        student.refresh_from_db()
        self.assertIsNotNone(student.deleted_at)
        self.assertFalse(TenantMembership.objects.filter(user=user, tenant=academy, is_active=True).exists())
        permanently_delete_students(tenant=academy, student_ids=[student.id])
        self.assertFalse(Student.objects.filter(id=student.id).exists())

    def test_scheduled_cleanup_retains_preexisting_archives_and_fees_until_explicit_deletion(self):
        old_user = User.objects.create_user(
            username="old_deleted", password="test1234", tenant=self.tenant_a, name="Old",
        )
        TenantMembership.ensure_active(tenant=self.tenant_a, user=old_user, role="student")
        old_student = Student.objects.create(
            tenant=self.tenant_a,
            user=old_user,
            ps_number="_del_902_OLD",
            name="오래된삭제",
            phone="",
            parent_phone="01066667777",
            omr_code="66667777",
            deleted_at=timezone.now() - timedelta(days=40),
        )
        template = FeeTemplate.objects.create(
            tenant=self.tenant_a,
            name="오래된삭제수강료",
            fee_type=FeeTemplate.FeeType.TUITION,
            amount=50000,
        )
        StudentFee.objects.create(
            tenant=self.tenant_a,
            student=old_student,
            fee_template=template,
        )

        for args in [(), ("--days", "0"), ("--days", "-1"), ("--dry-run",)]:
            call_command("purge_deleted_students", *args, stdout=StringIO())
            self.assertTrue(Student.objects.filter(id=old_student.id, deleted_at=old_student.deleted_at).exists())
            self.assertTrue(StudentFee.objects.filter(student_id=old_student.id).exists())

        permanently_delete_students(tenant=self.tenant_a, student_ids=[old_student.pk])
        self.assertFalse(Student.objects.filter(id=old_student.id).exists())
        self.assertFalse(StudentFee.objects.filter(student_id=old_student.id).exists())
