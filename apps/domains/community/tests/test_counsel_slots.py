from datetime import timedelta
import threading
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.models import Tenant, TenantDomain, TenantMembership
from apps.domains.community.models import CounselBooking, CounselSlot
from apps.domains.community.services import counsel_slots
from apps.support.students.lifecycle import permanently_delete_students, soft_delete_student


ROOT = "/api/v1/community/counsel-slots/"
HOST = "qa-counsel.example.test"


def person(tenant, role, number):
    user = get_user_model().objects.create_user(
        username=f"qa-counsel-{number}", tenant=tenant, name=f"상담 {number}",
    )
    if role == "student":
        apps.get_model("students", "Student").objects.create(
            tenant=tenant, user=user, name=f"학생 {number}", ps_number=f"QAS{number}", omr_code=f"{number:08d}",
        )
    TenantMembership.ensure_active(user=user, tenant=tenant, role=role)
    return user


def start_time():
    return (timezone.localtime() + timedelta(days=2)).replace(hour=14, minute=0, second=0, microsecond=0)


class CounselSlotsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(code="qa-counsel", name="QA", is_active=True)
        TenantDomain.objects.create(host=HOST, tenant=cls.tenant, is_primary=False)
        cls.other = Tenant.objects.create(code="qa-counsel-other", name="QA", is_active=True)
        cls.owner = person(cls.tenant, "owner", 1)
        cls.teacher = person(cls.tenant, "teacher", 2)
        cls.staff = person(cls.tenant, "staff", 3)
        cls.student = person(cls.tenant, "student", 4)
        cls.peer = person(cls.tenant, "student", 5)
        cls.parent = person(cls.tenant, "parent", 6)
        cls.foreign = person(cls.other, "teacher", 7)
        cls.admin = person(cls.tenant, "admin", 8)
        cls.stranger = person(cls.tenant, "student", 9)
        parent = apps.get_model("parents", "Parent").objects.create(
            tenant=cls.tenant, user=cls.parent, name="학부모", phone="01012345678",
        )
        for user in (cls.student, cls.peer):
            child = user.student_profile
            child.parent = parent
            child.save(update_fields=["parent"])
        cls.start = start_time()

    def api(self, user, path="", body=None, status=200, *, child=None, query=None):
        client = APIClient()
        client.force_authenticate(user)
        headers = {"HTTP_HOST": HOST, "secure": True}
        if child is not None:
            headers["HTTP_X_STUDENT_ID"] = str(child.student_profile.pk)
        if body is None:
            response = client.get(ROOT + path, query or {}, **headers)
        else:
            response = client.post(ROOT + path, body, format="json", **headers)
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def create(self, teacher=None, minutes=0, status=201, user=None, duration=30):
        start = self.start + timedelta(minutes=minutes)
        return self.api(user or self.owner, body={
            "teacher_id": (teacher or self.teacher).pk, "starts_at": start.isoformat(),
            "ends_at": (start + timedelta(minutes=duration)).isoformat(), "location": "상담실",
        }, status=status)

    def act(self, user, item, action, status=200, *, target=None, child=None, **extra):
        body = {"expected_version": item["version"], **extra}
        if target:
            body.update(target_slot_id=target["id"], target_version=target["version"])
        return self.api(user, f"{item['id']}/{action}/", body, status, child=child)

    def test_teacher_scope_calendar_and_half_open_overlap(self):
        slot = self.create(user=self.teacher)
        UUID(slot["version"])
        self.assertEqual(slot["teacher_id"], self.teacher.pk)
        self.create(minutes=29, status=409, user=self.admin)
        self.create(minutes=30)
        self.create(self.staff, user=self.staff)
        self.create(self.staff, user=self.teacher, status=403)
        self.create(user=self.student, status=403)
        self.create(self.foreign, status=400)
        self.create(minutes=60, duration=0, status=400)
        self.create(minutes=60, duration=241, status=400)
        self.create(minutes=-5000, status=400)
        self.assertEqual({t["id"] for t in self.api(self.owner)["teachers"]},
                         {self.owner.pk, self.admin.pk, self.teacher.pk, self.staff.pk})
        self.assertEqual(self.api(self.teacher)["teachers"], [{"id": self.teacher.pk, "name": self.teacher.name}])
        self.assertEqual(len(self.api(self.teacher)["items"]), 2)
        self.assertEqual(len(self.api(self.admin)["items"]), 3)
        self.api(self.teacher, query={"date_from": "2026-01-01", "date_to": "2026-03-04"}, status=400)
        self.assertEqual(self.api(self.teacher, query={
            "date_from": str(self.start.date()), "date_to": str(self.start.date()),
        })["items"][0]["id"], slot["id"])
        self.act(self.staff, slot, "close", 404)
        self.act(self.student, slot, "close", 403)
        self.act(self.teacher, slot, "book", 403)
        self.assertEqual(self.act(self.teacher, slot, "close")["status"], "closed")
        self.act(self.student, slot, "book", 409)
        self.create()

    def test_parent_selected_child_move_cancel_and_shared_state(self):
        first = self.create()
        second = self.create(self.staff, minutes=30)
        self.api(self.parent, status=403)
        self.api(self.parent, child=self.stranger, status=403)
        visible = self.api(self.parent, child=self.student)
        self.assertNotIn("teachers", visible)
        self.assertNotIn("teacher_id", visible["items"][0])
        booked = self.act(self.parent, first, "book", 201, child=self.student, student_id=self.peer.student_profile.pk)
        self.assertNotIn("teacher_id", booked)
        self.assertNotEqual(first["version"], booked["version"])
        self.assertEqual(booked["booking"]["student_id"], self.student.student_profile.pk)
        self.assertEqual(self.api(self.student)["items"][0], booked)
        self.assertEqual(self.api(self.teacher)["items"][0]["booking"], booked["booking"])
        self.assertEqual([s["id"] for s in self.api(self.parent, child=self.peer)["items"]], [second["id"]])
        self.act(self.peer, first, "book", 409)
        self.act(self.parent, booked, "cancel", 404, child=self.peer)
        self.act(self.staff, booked, "cancel", 404)
        self.act(self.teacher, booked, "move", 404, target=second)
        self.act(self.teacher, booked, "close", 409)
        moved = self.act(self.student, booked, "move", target=second)
        self.assertEqual(moved["booking"], self.api(self.staff)["items"][0]["booking"])
        self.assertEqual(self.api(self.teacher)["items"][0]["status"], "open")
        self.assertEqual(CounselBooking.objects.get(pk=booked["booking"]["id"]).cancellation_reason, "move")
        self.assertEqual(CounselBooking.objects.values("series_id").distinct().count(), 1)
        cancelled = self.act(self.parent, moved, "cancel", child=self.student)
        self.assertEqual(cancelled["status"], "open")
        self.assertIsNone(self.api(self.staff)["items"][0]["booking"])
        self.act(self.peer, second, "book", 409)
        self.act(self.peer, cancelled, "book", 201)
        self.act(self.student, moved, "cancel", 404)

    def test_student_overlap_and_failed_move_leave_current_booking_intact(self):
        first = self.create()
        conflict = self.create(self.staff, minutes=15)
        next_slot = self.create(minutes=30)
        last = self.create(minutes=60)
        original = self.act(self.student, first, "book", 201)
        self.act(self.student, conflict, "book", 409)
        self.act(self.student, next_slot, "book", 201)
        self.act(self.student, original, "move", 409, target=conflict)
        self.act(self.student, original, "move", 409, target={**last, "version": str(uuid4())})
        self.assertEqual(self.api(self.student)["items"][0], original)
        moved = self.act(self.teacher, original, "move", target=last)
        self.assertEqual(moved["id"], last["id"])
        self.act(self.admin, moved, "cancel")
        self.assertEqual(CounselBooking.objects.filter(cancelled_at__isnull=True).count(), 1)

    def test_future_only_inactive_staff_and_tenant_isolation(self):
        slot = self.create()
        future = self.create(minutes=60)
        booked = self.act(self.student, slot, "book", 201)
        with patch("apps.domains.community.services.counsel_slots.timezone.now", return_value=self.start):
            self.act(self.student, booked, "cancel", 409)
            self.act(self.owner, booked, "move", 409, target=future)
        foreign = CounselSlot.objects.create(
            tenant=self.other, teacher=self.foreign, starts_at=self.start, ends_at=self.start + timedelta(minutes=30),
        )
        inaccessible = {"id": foreign.pk, "version": str(foreign.version)}
        self.act(self.owner, inaccessible, "close", 404)
        self.act(self.student, inaccessible, "book", 404)
        self.act(self.student, booked, "move", 404, target=inaccessible)
        TenantMembership.objects.filter(tenant=self.tenant, user=self.teacher).update(is_active=False)
        self.assertNotIn(self.teacher.pk, [t["id"] for t in self.api(self.owner)["teachers"]])
        self.assertEqual([s["id"] for s in self.api(self.student)["items"]], [slot["id"]])
        self.act(self.peer, future, "book", 409)
        self.act(self.student, booked, "cancel")
        self.assertEqual(self.api(self.student)["items"], [])

    def test_soft_deletion_releases_future_only_permanent_deletion_preserves_slot_and_peer(self):
        first = self.create()
        second = self.create(minutes=30)
        booked = self.act(self.student, first, "book", 201)
        self.act(self.peer, second, "book", 201)
        student = self.student.student_profile
        soft_delete_student(student, tenant=self.tenant)
        self.assertEqual(CounselBooking.objects.get(student=student).cancellation_reason, "student_deleted")
        reopened = self.api(self.teacher)["items"][0]
        self.assertNotEqual(reopened["version"], booked["version"])
        self.assertEqual(reopened["status"], "open")
        self.act(self.stranger, reopened, "book", 201)
        foreign = CounselSlot.objects.create(
            tenant=self.other, teacher=self.foreign, starts_at=self.start, ends_at=self.start + timedelta(minutes=30),
        )
        malformed = CounselBooking.objects.create(tenant=self.tenant, slot=foreign, student=student)
        with self.assertRaisesMessage(ValueError, "상담 예약"):
            permanently_delete_students(tenant=self.tenant, student_ids=[student.pk])
        malformed.delete()
        permanently_delete_students(tenant=self.tenant, student_ids=[student.pk])
        self.assertFalse(CounselBooking.objects.filter(student_id=student.pk).exists())
        self.assertEqual(CounselSlot.objects.filter(tenant=self.tenant).count(), 2)
        self.assertEqual(CounselBooking.objects.filter(tenant=self.tenant, cancelled_at__isnull=True).count(), 2)

    def test_archived_past_reservation_hides_identity_and_booking_has_no_other_effects(self):
        with patch("apps.domains.messaging.services.send_event_notification") as send:
            with self.captureOnCommitCallbacks(execute=True):
                first = self.create()
                self.act(self.student, first, "book", 201)
            send.assert_not_called()
        self.assertFalse(apps.get_model("community", "PostEntity").objects.filter(tenant=self.tenant).exists())
        self.assertFalse(apps.get_model("clinic", "Session").objects.filter(tenant=self.tenant).exists())
        later = self.start + timedelta(hours=1)
        with patch("django.utils.timezone.now", return_value=later):
            soft_delete_student(self.student.student_profile, tenant=self.tenant)
            history = self.api(self.teacher)["items"][0]
        self.assertIsNone(history["booking"])
        self.assertEqual(history["status"], "closed")
        self.assertIsNone(CounselBooking.objects.get().cancelled_at)


class CounselRaceTest(TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL row-lock contract")
        self.tenant = Tenant.objects.create(code="qa-counsel-race", name="QA", is_active=True)
        self.teacher = person(self.tenant, "teacher", 10)
        self.first = person(self.tenant, "student", 11)
        self.second = person(self.tenant, "student", 12)

    def _race(self, left, right):
        start = threading.Barrier(2, timeout=10)
        results = []

        def run(target):
            close_old_connections()
            try:
                start.wait()
                target()
                results.append(201)
            except Exception as exc:
                results.append(getattr(exc, "status_code", repr(exc)))
            finally:
                close_old_connections()

        threads = [threading.Thread(target=run, args=(fn,)) for fn in (left, right)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertCountEqual(results, [201, 409])

    def _request(self, user):
        return SimpleNamespace(tenant=self.tenant, user=user, META={})

    def test_teacher_concurrent_first_slots(self):
        def publish(minutes):
            start = start_time() + timedelta(minutes=minutes)
            counsel_slots.create_slot(self._request(self.teacher), teacher_id=self.teacher.pk, starts_at=start,
                                      ends_at=start + timedelta(minutes=30))

        self._race(lambda: publish(0), lambda: publish(15))
        self.assertEqual(CounselSlot.objects.count(), 1)

    def test_students_contend_for_same_slot_then_same_student_contends_for_different_slots(self):
        start = start_time()
        teachers = [self.teacher, person(self.tenant, "teacher", 13)]
        a, b = [CounselSlot.objects.create(tenant=self.tenant, teacher=teacher, starts_at=start,
                                           ends_at=start + timedelta(minutes=30)) for teacher in teachers]

        def book(student, slot):
            counsel_slots.change(self._request(student), slot.pk, "book", expected_version=slot.version)

        self._race(lambda: book(self.first, a), lambda: book(self.second, a))
        current = CounselBooking.objects.get(cancelled_at__isnull=True)
        a.refresh_from_db()
        counsel_slots.change(self._request(self.teacher), a.pk, "cancel", expected_version=a.version)
        a.refresh_from_db()
        self.assertTrue(CounselBooking.objects.filter(pk=current.pk, cancelled_at__isnull=False).exists())
        self._race(lambda: book(self.first, a), lambda: book(self.first, b))
        self.assertEqual(CounselBooking.objects.filter(cancelled_at__isnull=True).count(), 1)
