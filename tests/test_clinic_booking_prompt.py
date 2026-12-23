from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.domains.clinic.services.booking_prompt import student_prompt
from tests.clinic_fixtures import ClinicAPITestMixin


class TestClinicBookingPrompt(ClinicAPITestMixin, TestCase):
    def setUp(self):
        scope = self.setup_api_tenant("ask", 2)
        self.tenant = scope["tenant"]
        self.teacher = scope["admin_user"]
        self.students = scope["students"]
        self.session = scope["clinic_session"]
        self.session.date = timezone.localdate() + timedelta(days=2)
        self.session.save()
        self.links = [
            self.make_clinic_link(enrollment, scope["lec_session"], source_type=None, source_id=None)
            for enrollment in scope["enrollments"]
        ]
        self.url = f"/api/v1/clinic/sessions/{self.session.pk}/booking-prompt/"
        self.client = APIClient()
        self.client.force_authenticate(self.teacher)
        self.headers = self._headers(self.tenant)

    def preview(self):
        response = self.client.get(self.url, **self.headers)
        self.assertEqual(response.status_code, 200)
        return response.data["items"]

    def save(self, rows, active=True, status=200):
        response = self.client.put(self.url, {
            "active": active, "selections": [{k: row[k] for k in ("id", "version")} for row in rows],
        }, format="json", **self.headers)
        self.assertEqual(response.status_code, status, response.content[:300])
        return response.data

    def test_concurrent_booking_and_duplicate_save_and_withdrawal(self):
        rows = self.preview()
        self.assertEqual(len(rows), 2)
        self.make_participant(self.tenant, self.session, self.students[0], status="pending")
        self.assertEqual(self.save(rows), {"applied": 1, "skipped": 1, "unchanged": 0})
        self.assertEqual(self.save(rows)["unchanged"], 1)
        self.assertIsNone(student_prompt(self.tenant, self.students[0]))
        self.assertEqual(student_prompt(self.tenant, self.students[1])["id"], self.session.pk)
        active = self.preview()
        self.assertTrue(active[0]["requested"])
        self.assertEqual(self.save(active, active=False)["applied"], 1)
        self.assertIsNone(student_prompt(self.tenant, self.students[1]))
        self.assertEqual(self.save(rows)["skipped"], 2)

    def test_closed_full_or_resolved_stops_prompt_and_booking_does_not_revive(self):
        rows = self.preview()
        self.assertEqual(self.save(rows)["applied"], 2)
        self.links[0].resolved_at = timezone.now()
        self.links[0].save(update_fields=["resolved_at", "updated_at"])
        self.assertIsNone(student_prompt(self.tenant, self.students[0]))
        reserved = self.make_participant(self.tenant, self.session, self.students[1])
        self.assertIsNone(student_prompt(self.tenant, self.students[1]))
        reserved.status = "cancelled"
        reserved.save()
        self.assertIsNone(student_prompt(self.tenant, self.students[1]))
        self.assertEqual(self.save(self.preview())["applied"], 1)
        self.session.booking_closes_at = timezone.now()
        self.session.save()
        self.assertEqual(self.preview(), [])
        self.assertIsNone(student_prompt(self.tenant, self.students[1]))

    def test_student_dashboard_only_and_capacity_recheck(self):
        self.session.max_participants = 1
        self.session.save()
        rows = self.preview()
        self.assertEqual(self.save(rows[:1])["applied"], 1)
        self.client.force_authenticate(self.students[0].user)
        response = self.client.get("/api/v1/student/dashboard/", **self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["badges"]["clinic_booking_prompt"]["id"], self.session.pk)
        self.client.force_authenticate(self.students[1].user)
        other = self.client.get("/api/v1/student/dashboard/", **self.headers)
        self.assertEqual(other.status_code, 200)
        self.assertNotIn("clinic_booking_prompt", other.data["badges"])
        self.make_participant(self.tenant, self.session, self.students[1])
        self.assertIsNone(student_prompt(self.tenant, self.students[0]))

    def test_too_far_or_oversized_id(self):
        self.session.date = timezone.localdate() + timedelta(days=61)
        self.session.save()
        self.assertEqual(self.preview(), [])
        self.url = f"/api/v1/clinic/sessions/{2**64}/booking-prompt/"
        self.assertEqual(self.client.get(self.url, **self.headers).status_code, 404)

    def test_target_change_and_authorization(self):
        rows = self.preview()
        self.save([], status=400)
        self.save(rows + rows, status=400)
        self.session.target_grade = 2
        self.session.save()
        self.assertEqual(self.save(rows)["applied"], 0)
        other = self.setup_api_tenant("elsewhere")
        self.client.force_authenticate(self.students[0].user)
        self.save(rows, status=403)
        self.client.force_authenticate(other["admin_user"])
        self.headers = self._headers(other["tenant"])
        self.save(rows, status=404)
