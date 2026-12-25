import datetime
import threading
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.core.models import TenantMembership
from apps.domains.clinic.models import SessionParticipant
from apps.domains.clinic.services.lifecycle import booking_availability_for_session, create_participant
from apps.domains.clinic.test_support import create_clinic_session_fixture
from apps.domains.lectures.models import Section
from apps.domains.messaging.models import NotificationLog, ScheduledNotification
from tests.clinic_fixtures import ClinicAPITestMixin


User = get_user_model()


class ClinicTimeRangePolicyAPITest(APITestCase, ClinicAPITestMixin):
    def setUp(self):
        self.data = self.setup_api_tenant("clinic_time_range", student_count=3)
        self.tenant = self.data["tenant"]
        self.admin = self.data["admin_user"]
        self.students = self.data["students"]
        self.session = self.data["clinic_session"]
        self.session.date = datetime.date.today() + datetime.timedelta(days=1)
        self.session.start_time = datetime.time(9, 0)
        self.session.duration_minutes = 480
        self.session.max_participants = 2
        self.session.booking_mode = "time_range"
        self.session.booking_interval_minutes = 30
        self.session.booking_max_stay_minutes = 180
        self.session.save(update_fields=[
            "date",
            "start_time",
            "duration_minutes",
            "max_participants",
            "booking_mode",
            "booking_interval_minutes",
            "booking_max_stay_minutes",
            "updated_at",
        ])

    def _headers(self):
        return super()._headers(self.tenant)

    def _book(self, student, start="10:00", end="11:30"):
        self.client.force_authenticate(user=student.user)
        return self.client.post(
            "/api/v1/clinic/participants/bulk-create/",
            {
                "session_ids": [self.session.id],
                "booking_start_time": start,
                "booking_end_time": end,
            },
            format="json",
            **self._headers(),
        )

    def test_time_range_requires_aligned_actual_range_and_persists_it(self):
        missing = self._book(self.students[0], start="", end="")
        misaligned = self._book(self.students[0], start="10:15", end="11:15")
        too_long = self._book(self.students[0], start="10:00", end="13:30")
        valid = self._book(self.students[0])

        self.assertEqual(missing.status_code, 400, missing.data)
        self.assertEqual(misaligned.status_code, 400, misaligned.data)
        self.assertEqual(too_long.status_code, 400, too_long.data)
        self.assertEqual(valid.status_code, 201, valid.data)
        participant = SessionParticipant.objects.get(id=valid.data["participants"][0]["id"])
        self.assertEqual(participant.booking_start_time, datetime.time(10, 0))
        self.assertEqual(participant.booking_end_time, datetime.time(11, 30))
        self.assertEqual(valid.data["participants"][0]["booking_start_time"], "10:00:00")
        self.assertEqual(valid.data["participants"][0]["booking_end_time"], "11:30:00")

    def test_time_range_rejects_subminute_offsets_without_creating_bookings(self):
        for start, end in (
            ("10:00:01", "11:00:01"),
            ("10:00:00.000001", "11:00"),
            ("10:00", "13:00:59"),
        ):
            with self.subTest(start=start, end=end):
                response = self._book(self.students[0], start=start, end=end)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertFalse(SessionParticipant.objects.filter(session=self.session).exists())

        self.client.force_authenticate(user=self.admin)
        staff_response = self.client.post(
            "/api/v1/clinic/participants/",
            {
                "session": self.session.id,
                "student": self.students[0].id,
                "booking_start_time": "10:00",
                "booking_end_time": "13:00:00.000001",
            },
            format="json", **self._headers(),
        )
        self.assertEqual(staff_response.status_code, 400, staff_response.data)
        self.assertFalse(SessionParticipant.objects.filter(session=self.session).exists())

        valid = self._book(self.students[0], start="10:00:00", end="13:00:00")
        self.assertEqual(valid.status_code, 201, valid.data)

    def test_legacy_subminute_session_preserves_accepted_booking_inputs(self):
        cases = (
            (datetime.time(9, 0, 30), "10:00:45", "11:00:45"),
            (datetime.time(9, 0, 0, 1), "10:00:00.000002", "11:00:00.000002"),
            (datetime.time(9, 0, 30), "10:01", "11:01"),
        )
        for index, (session_start, start, end) in enumerate(cases):
            with self.subTest(session_start=session_start):
                self.session.start_time = session_start
                self.session.max_participants = len(cases)
                self.session.save(update_fields=["start_time", "max_participants"])
                response = self._book(self.students[index], start=start, end=end)
                self.assertEqual(response.status_code, 201, response.data)
                participant = SessionParticipant.objects.get(id=response.data["participants"][0]["id"])
                self.assertEqual(participant.booking_start_time, datetime.time.fromisoformat(start))
                self.assertEqual(participant.booking_end_time, datetime.time.fromisoformat(end))

    def test_legacy_availability_labels_book_exact_stored_grid_and_reload(self):
        self.session.start_time = datetime.time(9, 0, 30, 123)
        self.session.max_participants = 1
        self.session.duration_minutes = 75
        self.session.save(update_fields=["start_time", "max_participants", "duration_minutes"])
        self.client.force_authenticate(user=self.students[0].user)
        availability = self.client.get(
            f"/api/v1/clinic/sessions/{self.session.id}/availability/", **self._headers(),
        )
        self.assertEqual(availability.status_code, 200, availability.data)
        self.assertEqual(availability.data["window"]["end_time"], "10:15")
        self.assertEqual(len(availability.data["slots"]), 2)
        first, second = availability.data["slots"][:2]
        booked = self._book(self.students[0], first["start_time"], first["end_time"])
        self.assertEqual(booked.status_code, 201, booked.data)
        participant = SessionParticipant.objects.get(id=booked.data["participants"][0]["id"])
        self.assertEqual(participant.booking_start_time, datetime.time(9, 0, 30, 123))
        self.assertEqual(participant.booking_end_time, datetime.time(9, 30, 30, 123))
        reloaded = self.client.get(
            f"/api/v1/clinic/participants/{participant.id}/", **self._headers(),
        )
        self.assertEqual(reloaded.status_code, 200, reloaded.data)
        self.assertEqual(reloaded.data["booking_start_time"], "09:00:30.000123")
        conflicting = self._book(self.students[1], first["start_time"], first["end_time"])
        self.assertEqual(conflicting.status_code, 409, conflicting.data)
        adjacent = self._book(self.students[1], second["start_time"], second["end_time"])
        self.assertEqual(adjacent.status_code, 201, adjacent.data)
        self.client.force_authenticate(user=self.admin)
        partial = self.client.post(
            "/api/v1/clinic/participants/",
            {
                "session": self.session.id, "student": self.students[2].id,
                "booking_start_time": "10:00", "booking_end_time": "10:15",
            },
            format="json", **self._headers(),
        )
        self.assertEqual(partial.status_code, 400, partial.data)

    def test_fixed_slot_partial_availability_and_staff_booking_are_preserved(self):
        fixed = self.make_clinic_session(
            self.tenant, date=self.session.date, start_time=datetime.time(9), location="legacy-fixed",
        )
        fixed.duration_minutes = 75
        fixed.save(update_fields=["duration_minutes"])
        self.client.force_authenticate(user=self.admin)
        availability = self.client.get(
            f"/api/v1/clinic/sessions/{fixed.id}/availability/", **self._headers(),
        )
        self.assertEqual(availability.status_code, 200, availability.data)
        self.assertEqual(availability.data["booking_mode"], "fixed_slot")
        self.assertEqual(availability.data["slots"][-1]["end_time"], "10:15")
        booked = self.client.post(
            "/api/v1/clinic/participants/",
            {"session": fixed.id, "student": self.students[0].id},
            format="json", **self._headers(),
        )
        self.assertEqual(booked.status_code, 201, booked.data)
        self.assertIsNone(SessionParticipant.objects.get(id=booked.data["id"]).booking_start_time)

    def test_time_range_capacity_is_concurrent_per_interval_not_whole_window(self):
        first = self._book(self.students[0], start="10:00", end="11:00")
        second = self._book(self.students[1], start="11:00", end="12:00")
        spanning = self._book(self.students[2], start="10:30", end="11:30")

        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(second.status_code, 201, second.data)
        self.assertEqual(spanning.status_code, 201, spanning.data)

        fourth = self.make_student(self.tenant, "range_fourth", name="시간범위")
        fourth.user.tenant = self.tenant
        fourth.user.save(update_fields=["tenant"])
        TenantMembership.ensure_active(tenant=self.tenant, user=fourth.user, role="student")
        self.make_enrollment(self.tenant, fourth, self.data["lecture"])
        rejected = self._book(fourth, start="10:30", end="11:30")

        self.assertEqual(rejected.status_code, 409, rejected.data)
        self.assertEqual(
            SessionParticipant.objects.filter(tenant=self.tenant, session=self.session).count(),
            3,
        )

    def test_availability_reports_each_interval_without_cross_tenant_data(self):
        self.assertEqual(self._book(self.students[0], start="10:00", end="11:00").status_code, 201)
        self.client.force_authenticate(user=self.students[1].user)

        response = self.client.get(
            f"/api/v1/clinic/sessions/{self.session.id}/availability/",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["booking_mode"], "time_range")
        self.assertEqual(response.data["interval_minutes"], 30)
        self.assertEqual(response.data["max_stay_minutes"], 180)
        slots = {slot["start_time"]: slot for slot in response.data["slots"]}
        self.assertEqual(slots["10:00"]["remaining_capacity"], 1)
        self.assertEqual(slots["11:00"]["remaining_capacity"], 2)

        foreign = self.setup_api_tenant("clinic_time_range_foreign", student_count=1)
        self.client.force_authenticate(user=foreign["admin_user"])
        denied = self.client.get(
            f"/api/v1/clinic/sessions/{self.session.id}/availability/",
            **super()._headers(foreign["tenant"]),
        )
        self.assertEqual(denied.status_code, 404, denied.data)

    def test_fixed_slot_default_remains_backward_compatible(self):
        fixed = self.make_clinic_session(
            self.tenant,
            date=self.session.date,
            start_time=datetime.time(18, 0),
            location="고정 시간대",
            max_participants=1,
        )
        self.client.force_authenticate(user=self.students[0].user)

        response = self.client.post(
            "/api/v1/clinic/participants/",
            {"session": fixed.id},
            format="json",
            **self._headers(),
        )

        self.assertEqual(response.status_code, 201, response.data)
        fixed.refresh_from_db()
        participant = SessionParticipant.objects.get(id=response.data["id"])
        self.assertEqual(fixed.booking_mode, "fixed_slot")
        self.assertIsNone(participant.booking_start_time)
        self.assertIsNone(participant.booking_end_time)

    def test_session_section_reads_are_bounded_for_staff_and_students(self):
        section = Section.objects.create(
            tenant=self.tenant, lecture=self.data["lecture"], label="A", section_type="CLINIC",
            day_of_week=self.session.date.weekday(), start_time=datetime.time(10),
        )
        expected = {self.session.pk: (None, None, None)}

        def add_session(hour):
            slot = create_clinic_session_fixture(
                tenant=self.tenant, section=section, date=self.session.date,
                start_time=datetime.time(hour), location="101호", max_participants=10,
            )
            expected[slot.pk] = (section.pk, section.label, section.section_type)

        def read_sessions(user):
            self.client.force_authenticate(user=user)
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get("/api/v1/clinic/sessions/", **self._headers())
            self.assertEqual(response.status_code, 200, response.data)
            rows = response.data if isinstance(response.data, list) else response.data["results"]
            self.assertEqual({
                row["id"]: (row["section"], row["section_label"], row["section_type"])
                for row in rows
            }, expected)
            return len(queries)

        users = (self.admin, self.students[0].user)
        add_session(10)
        for user in users:
            read_sessions(user)  # Warm permission lookups before comparing request sizes.
        small = [read_sessions(user) for user in users]
        for hour in range(11, 19):
            add_session(hour)
        large = [read_sessions(user) for user in users]
        self.assertEqual(large, small)

    def test_range_list_and_tree_stay_open_when_total_bookings_exceed_capacity(self):
        for student, start, end in zip(
            self.students, ["10:00", "11:00", "12:00"], ["11:00", "12:00", "13:00"]
        ):
            self.assertEqual(self._book(student, start=start, end=end).status_code, 201)
        for user in (self.admin, self.students[0].user):
            self.client.force_authenticate(user=user)
            response = self.client.get("/api/v1/clinic/sessions/", **self._headers())
            self.assertEqual(response.status_code, 200, response.data)
            rows = response.data if isinstance(response.data, list) else response.data["results"]
            row = next(row for row in rows if row["id"] == self.session.id)
            self.assertEqual(row["booked_count"], 3)
            self.assertFalse(row["is_full"])
            self.assertEqual(row["available_slots"], 2)
        self.client.force_authenticate(user=self.admin)
        tree = self.client.get(
            "/api/v1/clinic/sessions/tree/",
            {"year": self.session.date.year, "month": self.session.date.month},
            **self._headers(),
        )
        row = next(row for row in tree.data if row["id"] == self.session.id)
        self.assertEqual(row["booking_mode"], "time_range")
        self.assertEqual(row["booking_interval_minutes"], 30)
        self.assertEqual(row["booking_max_stay_minutes"], 180)
        self.assertFalse(row["is_full"])

    def test_range_summary_is_full_only_when_every_interval_is_full_including_attended(self):
        self.session.duration_minutes = 60
        self.session.max_participants = 1
        self.session.save(update_fields=["duration_minutes", "max_participants"])
        self.assertEqual(self._book(self.students[0], start="09:00", end="09:30").status_code, 201)
        self.assertEqual(self._book(self.students[1], start="09:30", end="10:00").status_code, 201)
        SessionParticipant.objects.filter(tenant=self.tenant, session=self.session).update(status="attended")
        self.client.force_authenticate(user=self.admin)
        response = self.client.get(f"/api/v1/clinic/sessions/{self.session.id}/", **self._headers())
        self.assertTrue(response.data["is_full"])
        self.assertEqual(response.data["available_slots"], 0)
        SessionParticipant.objects.filter(tenant=self.tenant, student=self.students[1]).update(status="cancelled")
        response = self.client.get(f"/api/v1/clinic/sessions/{self.session.id}/", **self._headers())
        self.assertFalse(response.data["is_full"])
        self.assertEqual(response.data["available_slots"], 1)

    def test_availability_does_not_query_per_time_interval(self):
        self.assertEqual(self._book(self.students[0]).status_code, 201)
        with self.assertNumQueries(1):
            availability = booking_availability_for_session(tenant=self.tenant, session=self.session)
        self.assertEqual(len(availability["slots"]), 16)


class ClinicCapabilityAndContactAPITest(APITestCase, ClinicAPITestMixin):
    def setUp(self):
        self.data = self.setup_api_tenant("clinic_capabilities", student_count=1)
        self.tenant = self.data["tenant"]
        self.student = self.data["students"][0]
        self.student.phone = "010-1111-2222"
        self.student.parent_phone = "010-3333-4444"
        self.student.save(update_fields=["phone", "parent_phone", "updated_at"])
        self.session = self.data["clinic_session"]
        self.session.date = datetime.date.today() + datetime.timedelta(days=1)
        self.session.save(update_fields=["date", "updated_at"])
        self.participant = self.make_participant(
            self.tenant,
            self.session,
            self.student,
            status="booked",
        )

    def _headers(self):
        return super()._headers(self.tenant)

    def _make_role_user(self, role):
        user = User.objects.create_user(username=f"clinic_{role}", password="test1234")
        user.tenant = self.tenant
        user.is_staff = True
        user.save(update_fields=["tenant", "is_staff"])
        TenantMembership.objects.create(tenant=self.tenant, user=user, role=role, is_active=True)
        return user

    def test_all_staff_roles_read_contacts_and_write_student_operations(self):
        role_users = {
            "owner": self._make_role_user("owner"),
            "teacher": self._make_role_user("teacher"),
            "staff": self._make_role_user("staff"),
            "admin": self.data["admin_user"],
        }
        for role, user in role_users.items():
            self.client.force_authenticate(user=user)
            detail = self.client.get(
                f"/api/v1/clinic/participants/{self.participant.id}/",
                **self._headers(),
            )
            self.assertEqual(detail.status_code, 200, (role, detail.data))
            self.assertEqual(detail.data["recipient_contacts"], [
                {"role": "student", "name": self.student.name, "phone": "010-1111-2222"},
                {"role": "parent", "name": f"{self.student.name} 학부모", "phone": "010-3333-4444"},
            ])
            settings = self.client.get("/api/v1/clinic/settings/", **self._headers())
            self.assertEqual(settings.status_code, 200, (role, settings.data))
            self.assertTrue(settings.data["capabilities"]["student_operations"]["read"])
            self.assertTrue(settings.data["capabilities"]["student_operations"]["write"])
            self.assertTrue(settings.data["capabilities"]["student_contacts"]["read"])
            self.assertEqual(
                settings.data["capabilities"]["booking_policy"]["write"],
                role in {"owner", "admin"},
            )

    def test_student_never_receives_staff_contacts_or_capabilities(self):
        self.client.force_authenticate(user=self.student.user)
        detail = self.client.get(
            f"/api/v1/clinic/participants/{self.participant.id}/",
            **self._headers(),
        )
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertNotIn("recipient_contacts", detail.data)
        settings = self.client.get("/api/v1/clinic/settings/", **self._headers())
        self.assertEqual(settings.status_code, 403, settings.data)

    def test_booking_policy_patch_is_owner_admin_only_and_atomic(self):
        teacher = self._make_role_user("teacher")
        self.client.force_authenticate(user=teacher)
        denied = self.client.patch(
            "/api/v1/clinic/settings/",
            {
                "booking_mode": "time_range",
                "booking_interval_minutes": 30,
                "booking_max_stay_minutes": 180,
            },
            format="json",
            **self._headers(),
        )
        self.assertEqual(denied.status_code, 403, denied.data)

        self.client.force_authenticate(user=self.data["admin_user"])
        allowed = self.client.patch(
            "/api/v1/clinic/settings/",
            {
                "booking_mode": "time_range",
                "booking_interval_minutes": 30,
                "booking_max_stay_minutes": 180,
            },
            format="json",
            **self._headers(),
        )
        self.assertEqual(allowed.status_code, 200, allowed.data)
        self.assertEqual(allowed.data["booking_mode"], "time_range")
        self.assertEqual(allowed.data["booking_interval_minutes"], 30)
        self.assertEqual(allowed.data["booking_max_stay_minutes"], 180)


class ClinicNotificationHistoryAndRetryAPITest(APITestCase, ClinicAPITestMixin):
    def setUp(self):
        self.data = self.setup_api_tenant("clinic_notification_history", student_count=1)
        self.tenant = self.data["tenant"]
        self.admin = self.data["admin_user"]
        self.student = self.data["students"][0]
        self.participant = self.make_participant(
            self.tenant,
            self.data["clinic_session"],
            self.student,
            status="booked",
        )
        self.client.force_authenticate(user=self.admin)

    def _headers(self):
        return super()._headers(self.tenant)

    def _log(self, *, suffix="reservation", status="failed"):
        business_key = f"clinic-retry-{self.participant.id}-{suffix}"
        origin = f"clinic_participant:{self.participant.id}:{suffix}"
        log = NotificationLog.objects.create(
            tenant=self.tenant,
            status=status,
            success=status == "sent",
            message_mode="alimtalk",
            notification_type="clinic_reservation_created",
            business_idempotency_key=business_key,
            origin_type="clinic",
            origin_id=origin,
            target_type="student",
            target_id=str(self.student.id),
            target_name=self.student.name,
        )
        ScheduledNotification.objects.create(
            tenant=self.tenant,
            trigger="clinic_reservation_created",
            send_at=timezone.now(),
            business_idempotency_key=business_key,
            origin_type="clinic",
            origin_id=origin,
            payload={
                "tenant_id": self.tenant.id,
                "to": self.student.phone or "01011112222",
                "text": "원본 알림톡",
                "message_mode": "alimtalk",
                "template_id": "approved-template",
                "event_type": "clinic_reservation_created",
                "target_type": "student",
                "target_id": self.student.id,
                "target_name": self.student.name,
                "occurrence_key": origin,
                "domain_object_id": origin,
                "origin_id": origin,
            },
        )
        return log

    def test_log_history_filters_by_participant_origin_prefix(self):
        own = self._log()
        self._log(suffix="checkout")
        response = self.client.get(
            "/api/v1/messaging/log/",
            {"origin_id_prefix": f"clinic_participant:{self.participant.id}:"},
            **self._headers(),
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 2)
        self.assertIn(own.origin_id, {item["origin_id"] for item in response.data["results"]})

    def test_failed_retry_is_idempotent_and_sent_or_ambiguous_is_blocked(self):
        failed = self._log()

        def create_retry(*, tenant_id, trigger, payload):
            return ScheduledNotification.objects.create(
                tenant_id=tenant_id,
                trigger=trigger,
                send_at=timezone.now(),
                payload=payload,
                origin_type=payload["origin_type"],
                origin_id=payload["origin_id"],
            )

        url = f"/api/v1/clinic/participants/{self.participant.id}/retry-notification/"
        with patch(
            "apps.domains.messaging.scheduled.dispatch_notification_now",
            side_effect=create_retry,
        ) as dispatch:
            first = self.client.post(url, {"log_id": failed.id}, format="json", **self._headers())
            second = self.client.post(url, {"log_id": failed.id}, format="json", **self._headers())

        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(first.data["outbox_id"], second.data["outbox_id"])
        self.assertEqual(dispatch.call_count, 1)

        sent = self._log(suffix="sent", status="sent")
        denied = self.client.post(url, {"log_id": sent.id}, format="json", **self._headers())
        self.assertEqual(denied.status_code, 409, denied.data)


class ClinicTimeRangePostgresConcurrencyTest(TransactionTestCase, ClinicAPITestMixin):
    reset_sequences = True

    def setUp(self):
        self.data = self.setup_api_tenant("clinic_time_range_pg", student_count=2)
        self.session = self.data["clinic_session"]
        self.session.date = datetime.date.today() + datetime.timedelta(days=1)
        self.session.start_time = datetime.time(9, 0)
        self.session.duration_minutes = 480
        self.session.booking_mode = "time_range"
        self.session.booking_interval_minutes = 30
        self.session.booking_max_stay_minutes = 180
        self.session.max_participants = 1
        self.session.save(update_fields=[
            "date",
            "start_time",
            "duration_minutes",
            "booking_mode",
            "booking_interval_minutes",
            "booking_max_stay_minutes",
            "max_participants",
            "updated_at",
        ])

    def test_overlapping_writes_serialize_on_the_session_capacity(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL row-lock contract")

        barrier = threading.Barrier(2, timeout=10)
        outcomes = []

        def book(student_id):
            close_old_connections()
            try:
                tenant = type(self.data["tenant"]).objects.get(pk=self.data["tenant"].id)
                student = type(self.data["students"][0]).objects.get(pk=student_id)
                session = type(self.session).objects.get(pk=self.session.id)
                barrier.wait()
                result = create_participant(
                    tenant=tenant,
                    validated_data={
                        "session": session,
                        "student": student,
                        "booking_start_time": datetime.time(10, 0),
                        "booking_end_time": datetime.time(11, 0),
                    },
                )
                outcomes.append(("created", result.participant.id))
            except Exception as exc:  # pragma: no cover - asserted below
                outcomes.append(("error", getattr(exc, "status_code", None)))
            finally:
                close_old_connections()

        threads = [
            threading.Thread(target=book, args=(student.id,))
            for student in self.data["students"]
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(sorted(outcome[0] for outcome in outcomes), ["created", "error"])
        self.assertIn(("error", 409), outcomes)
        self.assertEqual(
            SessionParticipant.objects.filter(tenant=self.data["tenant"], session=self.session).count(),
            1,
        )
