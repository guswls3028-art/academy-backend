import threading
from datetime import timedelta
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.core.models import TenantMembership
from apps.domains.clinic.models import Session, SessionParticipant
from apps.domains.clinic.services.lifecycle import change_participant_status, create_participant
from apps.domains.parents.models import Parent
from tests.clinic_fixtures import ClinicAPITestMixin


class ClinicSessionLimitsTest(APITestCase, ClinicAPITestMixin):
    @classmethod
    def setUpTestData(cls):
        fixtures = ClinicAPITestMixin()
        data = fixtures.setup_api_tenant("clinic_quota", student_count=9)
        cls.tenant, cls.admin = data["tenant"], data["admin_user"]
        cls.students, cls.enrollments = data["students"], data["enrollments"]
        cls.first = data["lecture"]
        cls.second = fixtures.make_lecture(cls.tenant, title="물리", name="물리반")
        cls.b_enrollments = [
            fixtures.make_enrollment(cls.tenant, s, cls.second) for s in cls.students[-3:]
        ]
        cls.foreign = fixtures.setup_full_tenant("clinic_other")
        cls.date = timezone.localdate() + timedelta(days=3)

    def setUp(self):
        self.client.force_authenticate(user=self.admin)
        send = patch("apps.domains.clinic.services.lifecycle.send_clinic_event_notification", return_value=True)
        send.start()
        self.addCleanup(send.stop)

    def _request(self, path, data=None, code=200, method=None, **headers):
        fn = getattr(self.client, method or ("post" if data is not None else "get"))
        response = fn("/api/v1/clinic/" + path, data=data, format="json", **self._headers(self.tenant), **headers)
        self.assertEqual(response.status_code, code, response.data)
        return response.data

    def _limits(self, a=5, b=3):
        return [{"lecture_id": self.first.pk, "max_participants": a},
                {"lecture_id": self.second.pk, "max_participants": b}]

    def _payload(self, **overrides):
        return {
            "date": str(self.date), "start_time": "10:00", "duration_minutes": 60,
            "location": "클리닉실", "max_participants": 8, "lecture_limits": self._limits(),
            "target_lecture_ids": [self.first.pk, self.second.pk], **overrides,
        }

    def _create(self, **overrides):
        return self._request("sessions/", self._payload(**overrides), 201)

    def _status(self, pk, status, code=200):
        return self._request(f"participants/{pk}/set_status/", {"status": status}, code, "patch")

    def test_fixed_eight_places_protects_pending_cancel_direct_bulk_and_restore(self):
        sid = self._create()["id"]
        self.client.force_authenticate(user=self.students[0].user)
        pending = self._request("participants/", {"session": sid}, 201)
        self.assertEqual(pending["status"], "pending")
        self.client.force_authenticate(user=self.admin)
        self._request("participants/bulk-create/", {
            "session_ids": [sid], "enrollment_ids": [e.pk for e in self.enrollments[1:5]],
        }, 201)
        self._request("participants/", {"session": sid, "student": self.students[5].pk}, 409)
        self._request("participants/bulk-create/", {
            "session_ids": [sid], "enrollment_ids": [self.b_enrollments[0].pk, self.enrollments[5].pk],
        }, 409)
        self.assertEqual(SessionParticipant.objects.filter(session_id=sid).count(), 5)
        staff = self._request(f"sessions/{sid}/")
        self.assertEqual(staff["available_slots"], 3)
        self.assertEqual(
            [(r["lecture_id"], r["remaining_capacity"]) for r in staff["lecture_availability"]],
            [(self.first.pk, 0), (self.second.pk, 3)],
        )
        self.assertTrue(all(r["enrollment_id"] is None for r in staff["lecture_availability"]))
        self.client.force_authenticate(user=self.students[5].user)
        student = self._request(f"sessions/{sid}/")
        self.assertTrue(student["is_full"])
        self.assertEqual(student["lecture_limits"], self._limits()[:1])
        self.assertEqual(student["lecture_availability"][0]["enrollment_id"], self.enrollments[5].pk)
        self._request(f"sessions/{sid}/availability/?student_id={self.students[1].pk}", code=403)
        self.client.force_authenticate(user=self.students[0].user)
        self._status(pending["id"], "cancelled")
        self.client.force_authenticate(user=self.admin)
        new = self._request("participants/", {"session": sid, "student": self.students[5].pk}, 201)
        self._status(new["id"], "no_show")
        self._request("participants/", {"session": sid, "student": self.students[0].pk}, 201)
        self._status(new["id"], "booked", 409)
        self.assertEqual(SessionParticipant.objects.get(pk=new["id"]).status, "no_show")
        self._request("participants/bulk-create/", {
            "session_ids": [sid], "enrollment_ids": [e.pk for e in self.b_enrollments],
        }, 201)
        self.assertTrue(self._request(f"sessions/{sid}/")["is_full"])

    def test_availability_follows_saved_limit_order_for_staff_and_filtered_students(self):
        limits = list(reversed(self._limits()))
        sid = self._create(lecture_limits=limits)["id"]
        self._request("participants/", {"session": sid, "student": self.students[0].pk}, 201)
        for suffix in ("", "availability/"):
            with self.subTest(suffix=suffix):
                data = self._request(f"sessions/{sid}/{suffix}")
                self.assertEqual(data["lecture_limits"], limits)
                self.assertEqual(
                    [(r["lecture_id"], r["max_participants"], r["remaining_capacity"])
                     for r in data["lecture_availability"]],
                    [(self.second.pk, 3, 3), (self.first.pk, 5, 4)],
                )
        self.client.force_authenticate(user=self.students[0].user)
        student = self._request(f"sessions/{sid}/availability/")
        self.assertEqual(student["lecture_limits"], limits[1:])
        self.assertEqual(
            [(r["lecture_id"], r["remaining_capacity"]) for r in student["lecture_availability"]],
            [(self.first.pk, 4)],
        )

    def test_window_start_inclusive_end_exclusive_and_staff_exemption(self):
        opens = timezone.now() + timedelta(hours=2)
        closes = opens + timedelta(hours=3)
        created = self._create(booking_opens_at=opens.isoformat(), booking_closes_at=closes.isoformat())
        self.assertEqual(created["booking_window_state"], "before")
        sid = created["id"]
        self.client.force_authenticate(user=self.students[0].user)
        self._request("participants/", {"session": sid}, 400)
        with patch("apps.domains.clinic.booking_cutoff.timezone.now", return_value=opens):
            self.assertEqual(self._request(f"sessions/{sid}/availability/")["booking_window_state"], "open")
            self._request("participants/", {"session": sid}, 201)
        self.tenant.clinic_allow_late_requests = True
        self.tenant.save(update_fields=["clinic_allow_late_requests"])
        self.client.force_authenticate(user=self.students[1].user)
        with patch("apps.domains.clinic.booking_cutoff.timezone.now", return_value=closes):
            self.assertEqual(self._request(f"sessions/{sid}/")["booking_window_state"], "closed")
            self._request("participants/", {"session": sid}, 400)
            self.client.force_authenticate(user=self.admin)
            self._request("participants/", {"session": sid, "student": self.students[1].pk}, 201)

    def test_parent_selected_child_multiple_choices_move_and_foreign_scope(self):
        sid = self._create()["id"]
        destination = self._create(start_time="11:00")["id"]
        student = self.students[-1]
        options = self._request(f"sessions/{sid}/availability/?student_id={student.pk}")
        self.assertEqual({r["enrollment_id"] for r in options["lecture_availability"]},
                         {self.enrollments[-1].pk, self.b_enrollments[-1].pk})
        self._request(f"sessions/{sid}/availability/?student_id={self.foreign['students'][0].pk}", code=404)
        user = self.make_user("clinic_quota_parent")
        user.tenant = self.tenant
        user.save(update_fields=["tenant"])
        TenantMembership.ensure_active(tenant=self.tenant, user=user, role="parent")
        parent = Parent.objects.create(tenant=self.tenant, user=user, name="학부모", phone="01012345678")
        for child in (student, self.students[0]):
            child.parent = parent
            child.save(update_fields=["parent"])
        self.client.force_authenticate(user=user)
        headers = {"HTTP_X_STUDENT_ID": str(student.pk)}
        self._request("participants/", {"session": sid}, 400, **headers)
        self._request("participants/", {"session": sid, "enrollment_id": self.enrollments[0].pk}, 400, **headers)
        body = {"session_ids": [sid], "session_enrollments": {str(sid): self.b_enrollments[-1].pk}}
        self._request("participants/bulk-create/", body, 403, HTTP_X_STUDENT_ID=str(self.students[0].pk))
        pk = self._request("participants/bulk-create/", body, 201, **headers)["participants"][0]["id"]
        booking = SessionParticipant.objects.get(pk=pk)
        self.assertEqual((booking.student_id, booking.seat_lecture_id), (student.pk, self.second.pk))
        move = f"participants/{pk}/change-booking/"
        self._request(move, {"new_session_id": destination}, 400, **headers)
        self.assertEqual(SessionParticipant.objects.get(pk=pk).status, "pending")
        moved = self._request(move, {"new_session_id": destination, "enrollment_id": self.enrollments[-1].pk},
                              **headers)
        self.assertEqual(SessionParticipant.objects.get(pk=moved["id"]).seat_lecture_id, self.first.pk)
        self.assertEqual(SessionParticipant.objects.get(pk=pk).status, "cancelled")

    def test_staff_selected_enrollments_batch_is_bounded_and_filters_inactive_rows(self):
        sid = self._create()["id"]
        url = f"sessions/{sid}/availability/?student_ids="
        ids = ",".join(str(student.pk) for student in self.students)
        self._request(url + str(self.foreign["students"][0].pk), code=404)
        self._request(url + ",".join(["1"] * 101), code=400)
        self._request(url + ids + "&student_id=1", code=400)
        self._request(url + ids)  # warm permission lookups
        with CaptureQueriesContext(connection) as one:
            self._request(url + str(self.students[0].pk))
        with CaptureQueriesContext(connection) as many:
            rows = self._request(url + ids)["eligible_enrollments"]
        self.assertLessEqual(len(many), len(one))
        self.assertEqual(len(rows), len(self.students) + len(self.b_enrollments))
        self.assertIn({"student_id": self.students[-1].pk, "lecture_id": self.second.pk,
                       "enrollment_id": self.b_enrollments[-1].pk}, rows)
        self.second.is_active = False
        self.second.save(update_fields=["is_active"])
        self.enrollments[0].status = "DROPPED"
        self.enrollments[0].save(update_fields=["status"])
        rows = self._request(url + ids)["eligible_enrollments"]
        self.assertEqual({r["enrollment_id"] for r in rows}, {e.pk for e in self.enrollments[1:]})
        self.students[1].deleted_at = timezone.now()
        self.students[1].save(update_fields=["deleted_at"])
        self._request(url + ids, code=404)
        self.client.force_authenticate(user=self.students[-1].user)
        self._request(url + ids, code=403)
        self.assertNotIn("eligible_enrollments", self._request(f"sessions/{sid}/availability/"))

    def test_range_per_lecture_checks_each_interval_and_rejects_quota_reduction(self):
        session = self._create(booking_mode="time_range", booking_interval_minutes=30,
                               max_participants=2, lecture_limits=self._limits(1, 1), duration_minutes=120)
        sid = session["id"]
        payload = {"session": sid, "booking_start_time": "10:00", "booking_end_time": "11:00"}
        first = self._request("participants/", {**payload, "student": self.students[0].pk}, 201)
        self._status(first["id"], "attended")
        self._request("participants/", {
            **payload, "student": self.students[1].pk, "booking_start_time": "10:30", "booking_end_time": "11:30",
        }, 409)
        self._request("participants/", {**payload, "enrollment_id": self.b_enrollments[0].pk}, 201)
        slots = self._request(f"sessions/{sid}/availability/")["slots"]
        self.assertEqual([s["lecture_remaining"][str(self.first.pk)] for s in slots], [0, 0, 1, 1])
        self._request("participants/", {
            **payload, "student": self.students[1].pk, "booking_start_time": "11:00", "booking_end_time": "12:00",
        }, 201)
        self._request(f"sessions/{sid}/", {
            "expected_updated_at": session["updated_at"], "lecture_limits": [], "max_participants": 1,
        }, 409, "patch")
        self.assertEqual(self._request(f"sessions/{sid}/")["lecture_limits"], self._limits(1, 1))

    def test_enabling_on_legacy_rows_is_atomic_and_requires_verifiable_ownership(self):
        legacy = self._create(lecture_limits=[])
        session = Session.objects.get(pk=legacy["id"])
        self.assertIsNone(session.lecture_limits)
        self.assertIsNone(session.booking_opens_at)
        self.assertIsNone(session.booking_closes_at)
        participant = self.make_participant(self.tenant, session, self.students[0])
        other = self.make_participant(self.tenant, session, self.students[1], self.enrollments[1])
        url = f"sessions/{session.pk}/"
        body = {"expected_updated_at": legacy["updated_at"], "lecture_limits": self._limits()}
        self._request(url, body, 409, "patch")
        self.assertIsNone(Session.objects.get(pk=session.pk).lecture_limits)
        self.assertIsNone(SessionParticipant.objects.get(pk=other.pk).seat_lecture_id)
        participant.enrollment = self.enrollments[0]
        participant.save(update_fields=["enrollment"])
        self._request(url, {**body, "lecture_limits": self._limits(1, 7)}, 409, "patch")
        saved = self._request(url, body, method="patch")
        self.assertEqual(saved["lecture_limits"], self._limits())
        self.assertEqual(SessionParticipant.objects.get(pk=participant.pk).seat_lecture_id, self.first.pk)
        self._request(url, {**body, "lecture_limits": []}, 409, "patch")
        self._request(url, {"lecture_limits": []}, 409, "patch")
        self.assertEqual(self._request(url)["lecture_availability"][0]["remaining_capacity"], 3)
        cleared = self._request(url, {
            "expected_updated_at": saved["updated_at"], "lecture_limits": [],
        }, method="patch")
        self.assertEqual(cleared["lecture_limits"], [])
        self.assertEqual(cleared["available_slots"], 6)
        self.assertEqual(SessionParticipant.objects.filter(session=session, status="booked").count(), 2)

    def test_opening_intersects_last_student_booking_and_respects_staff_policy(self):
        self.tenant.clinic_booking_cutoff_mode = "before_start"
        self.tenant.clinic_booking_cutoff_minutes = 60
        self.tenant.save()
        before = Session.objects.filter(tenant=self.tenant).count()

        def opening(hhmm, day=None):
            return f"{day or self.date}T{hhmm}:00+09:00"

        invalid = self._payload(start_time="18:00", booking_opens_at=opening("17:30"))
        error = self._request("sessions/", invalid, 400)
        self.assertIn("17:00", str(error["booking_opens_at"]))
        invalid["dates"] = [str(self.date + timedelta(days=1)), invalid.pop("date")]
        self._request("sessions/bulk-create/", invalid, 400)
        self.assertEqual(Session.objects.filter(tenant=self.tenant).count(), before)
        # Staff operations without a custom opening are independent of the student cutoff.
        staff = self._create(start_time="18:00")
        path = f"sessions/{staff['id']}/"
        self._request(path, {
            "booking_opens_at": opening("17:00"), "expected_updated_at": staff["updated_at"],
        }, 400, method="patch")
        self._request(path, {
            "booking_opens_at": opening("16:59"), "expected_updated_at": staff["updated_at"],
        }, method="patch")
        self._request(path, {"start_time": "17:50"}, 400, method="patch")

    def test_range_previous_day_late_and_no_cutoff_boundaries(self):
        self.tenant.clinic_booking_cutoff_minutes = 60
        previous = self.date - timedelta(days=1)
        for index, (mode, late, day, allowed, denied) in enumerate((
            ("before_start", False, self.date, "17:29", "17:30"),
            ("before_start", True, self.date, "18:29", "18:30"),
            ("previous_day", False, previous, "20:59", "21:00"),
            ("previous_day", True, self.date, "18:29", "18:30"),
            ("none", False, self.date, "18:59", "19:00"),
        )):
            with self.subTest(mode=mode, late=late):
                self.tenant.clinic_booking_cutoff_mode = mode
                self.tenant.clinic_allow_late_requests = late
                self.tenant.save()
                payload = self._payload(
                    start_time="18:00", booking_mode="time_range", booking_interval_minutes=30,
                    location=f"자유 {index}",
                )
                self._request("sessions/", dict(payload, booking_opens_at=f"{day}T{denied}:00+09:00"), 400)
                self._request("sessions/", dict(payload, booking_opens_at=f"{day}T{allowed}:00+09:00"), 201)

    def test_rejects_invalid_window_quota_and_lecture_scope_on_single_and_bulk(self):
        opens = (timezone.now() + timedelta(days=1)).isoformat()
        foreign_pk = self.foreign["lecture"].pk
        invalid = [
            {"booking_opens_at": opens, "booking_closes_at": opens},
            {"booking_opens_at": (timezone.now() + timedelta(days=5)).isoformat()},
            {"lecture_limits": self._limits(0, 8)},
            {"lecture_limits": self._limits(5, 4)},
            {"lecture_limits": self._limits()[:1]},
            {"lecture_limits": [self._limits()[0], self._limits()[0]]},
            {"lecture_limits": [{"lecture_id": foreign_pk, "max_participants": 8}], "target_lecture_ids": [foreign_pk]},
        ]
        for overrides in invalid:
            with self.subTest(overrides=overrides):
                payload = self._payload(**overrides)
                self._request("sessions/", payload, 400)
                payload["dates"] = [payload.pop("date")]
                self._request("sessions/bulk-create/", payload, 400)
        self.assertFalse(Session.objects.filter(tenant=self.tenant, date=self.date).exists())

    def test_bulk_creation_and_student_multi_slot_closed_destination_roll_back_all(self):
        payload = self._payload(allow_multi_slot_booking=True)
        payload["dates"] = [payload.pop("date"), str(self.date + timedelta(days=1))]
        result = self._request("sessions/bulk-create/", payload, 201)
        self.assertEqual(result["created_count"], 2)
        first = result["created"][0]["id"]
        second = self._create(allow_multi_slot_booking=True, start_time="11:00",
                              booking_closes_at=timezone.now().isoformat())
        self.assertEqual(self._request(f"sessions/{first}/")["lecture_limits"], self._limits())
        self.client.force_authenticate(user=self.students[-1].user)
        payload = {
            "session_ids": [first, second["id"]],
            "session_enrollments": {str(first): self.enrollments[-1].pk, str(second["id"]): self.b_enrollments[-1].pk},
        }
        self._request("participants/bulk-create/", payload, 400)
        self.assertFalse(SessionParticipant.objects.filter(session_id__in=payload["session_ids"]).exists())
        self.client.force_authenticate(user=self.admin)
        self._request(f"sessions/{second['id']}/", {
            "booking_closes_at": None, "expected_updated_at": second["updated_at"],
        }, method="patch")
        self.client.force_authenticate(user=self.students[-1].user)
        self._request("participants/bulk-create/", payload, 201)
        self.assertEqual(list(SessionParticipant.objects.filter(session_id__in=payload["session_ids"])
                              .order_by("session__start_time").values_list("seat_lecture_id", flat=True)),
                         [self.first.pk, self.second.pk])


class ClinicLastLectureSeatRaceTest(TransactionTestCase, ClinicAPITestMixin):
    def test_restore_racing_new_registration_cannot_use_another_lectures_last_seat(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL row-lock contract")
        data = self.setup_api_tenant("clinic_seat_race", student_count=2)
        tenant, lecture = data["tenant"], data["lecture"]
        other = self.make_lecture(tenant, title="화학", name="화학반")
        session = self.make_clinic_session(tenant, date=timezone.localdate() + timedelta(days=3), max_participants=2)
        session.target_lectures.add(lecture, other)
        session.lecture_limits = [{"lecture_id": row.pk, "max_participants": 1} for row in (lecture, other)]
        session.save(update_fields=["lecture_limits"])
        old = self.make_participant(tenant, session, data["students"][0], data["enrollments"][0], status="no_show")
        barrier = threading.Barrier(2, timeout=10)
        outcomes = []

        def attempt(restore):
            close_old_connections()
            try:
                barrier.wait()
                if restore:
                    change_participant_status(
                        tenant=tenant, participant_id=old.pk, next_status="booked", actor=data["admin_user"],
                    )
                else:
                    create_participant(tenant=tenant, validated_data={"session": session, "student": data["students"][1]})
                outcomes.append(200)
            except Exception as exc:
                outcomes.append(getattr(exc, "status_code", str(exc)))
            finally:
                close_old_connections()

        threads = [threading.Thread(target=attempt, args=(restore,)) for restore in (True, False)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertCountEqual(outcomes, [200, 409])
        self.assertEqual(SessionParticipant.objects.filter(session=session, seat_lecture_id=lecture.pk,
                                                           status="booked").count(), 1)
