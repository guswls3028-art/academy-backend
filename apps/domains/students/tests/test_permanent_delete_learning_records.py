"""Student permanent deletion must clear only the selected student's dependent learning rows."""

from datetime import time, timedelta
from uuid import uuid4

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.students.services.lifecycle import StudentLifecycleError, permanently_delete_students
from apps.domains.students.views.student_views import StudentViewSet


def create(model_label, **values):
    return apps.get_model(model_label).objects.create(**values)


class PermanentDeleteLearningRecordsTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Test", code="learner-cleanup")
        self.lecture = create("lectures.Lecture", tenant=self.tenant, name="Math", title="Math")
        self.lesson = create("lectures.Session", lecture=self.lecture, title="Lesson", order=1)
        self.student, self.enrollment = self._learner(1)

    def _learner(self, n):
        user = get_user_model().objects.create_user(username=f"cleanup-{n}", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=user, role="student")
        student = create("students.Student", tenant=self.tenant, user=user, name="Student",
                         ps_number=f"C{n}", omr_code=f"{n:08d}", deleted_at=timezone.now())
        enrollment = create("enrollment.Enrollment", tenant=self.tenant, student=student,
                            lecture=self.lecture, status="INACTIVE")
        return student, enrollment

    def _schedule(self, enrollment):
        member = create("enrollment.SessionEnrollment", tenant=self.tenant, enrollment=enrollment,
                        session=self.lesson)
        schedule = create("lectures.SessionSchedule", session=self.lesson, date=timezone.localdate(),
                          label=f"Slot {enrollment.pk}")
        return create("lectures.SessionScheduleMembership", session_enrollment=member, schedule=schedule)

    def _batch(self, enrollment):
        video, _ = apps.get_model("video.Video").objects.get_or_create(
            tenant=self.tenant, session=self.lesson, order=1,
            defaults={"title": "Test video", "status": "READY", "duration": 300},
        )
        playback = create("video.VideoPlaybackSession", video=video, enrollment=enrollment,
                          session_id=str(uuid4()), device_id="test-device", event_protocol_version=2,
                          expires_at=timezone.now() + timedelta(minutes=10))
        return create("video.VideoPlaybackEventBatch", playback_session=playback, batch_id=uuid4(),
                      payload_sha256="a" * 64, event_count=1, violated_count=0)

    def _plan(self, enrollment):
        clinic = create("clinic.Session", tenant=self.tenant, title="Clinic", date=timezone.localdate(),
                        start_time=time(14), duration_minutes=90, location=f"Room {enrollment.pk}",
                        max_participants=8)
        participant = create("clinic.SessionParticipant", tenant=self.tenant, session=clinic,
                             student=enrollment.student, enrollment=enrollment,
                             status="booked", source="student_request")
        link = create("progress.ClinicLink", tenant=self.tenant, enrollment=enrollment,
                      session=self.lesson, is_auto=True, reason="AUTO_FAILED")
        return create("clinic.SessionParticipantPlanItem", participant=participant, clinic_link=link)

    def _delete(self):
        permanently_delete_students(tenant=self.tenant, student_ids=[self.student.pk])
        connection.check_constraints()

    def _assert_rejected(self, *preserved, students=None):
        with self.assertRaises(StudentLifecycleError) as error:
            permanently_delete_students(tenant=self.tenant, student_ids=students or [self.student.pk])
        self.assertEqual(error.exception.code, "cross_tenant_reference")
        for row in (self.student, self.enrollment, *preserved):
            row.refresh_from_db()
        connection.check_constraints()

    def test_removes_only_owned_learning_rows_including_removed_plan(self):
        _, other = self._learner(2)
        selected = [make(self.enrollment) for make in (self._schedule, self._batch, self._plan)]
        peer = [make(other) for make in (self._schedule, self._batch, self._plan)]
        selected[-1].removed_at = timezone.now()
        selected[-1].save(update_fields=["removed_at"])
        self._delete()
        for row in selected:
            self.assertFalse(type(row).objects.filter(pk=row.pk).exists())
        for row in (*peer, selected[0].schedule, selected[1].playback_session.video, selected[2].participant.session):
            row.refresh_from_db()

    def test_wrong_lesson_schedule_blocks_deletion(self):
        row = self._schedule(self.enrollment)
        row.schedule.session = create("lectures.Session", lecture=self.lecture, title="Other", order=2)
        row.schedule.save(update_fields=["session"])
        self._assert_rejected(row)

    def test_student_cannot_delete_archived_peer_records(self):
        row = self._schedule(self.enrollment)
        peer, _ = self._learner(2)
        type(peer).objects.filter(pk=peer.pk).update(deleted_at=None)
        request = APIRequestFactory().post(
            "/api/v1/students/bulk_permanent_delete/", {"ids": [self.student.pk]}, format="json",
        )
        request.tenant = self.tenant
        force_authenticate(request, user=peer.user)
        response = StudentViewSet.as_view({"post": "bulk_permanent_delete"})(request)
        self.assertEqual(response.status_code, 403)
        row.refresh_from_db()
        self.student.refresh_from_db()

    def test_foreign_video_lesson_blocks_deletion_and_preserves_schedule(self):
        schedule = self._schedule(self.enrollment)
        batch = self._batch(self.enrollment)
        other = Tenant.objects.create(name="Other", code="foreign-video")
        lecture = create("lectures.Lecture", tenant=other, title="Class", name="Class")
        foreign = create("lectures.Session", lecture=lecture, title="Foreign", order=1)
        video = batch.playback_session.video
        type(video).objects.filter(pk=video.pk).update(session=foreign)
        self._assert_rejected(schedule, batch)

    def test_public_video_can_use_system_enrollment_in_same_tenant(self):
        batch = self._batch(self.enrollment)
        video = batch.playback_session.video
        video.visibility = "PUBLIC"
        video.save(update_fields=["visibility"])
        self.enrollment.lecture = type(self.lecture).get_or_create_system_lecture(self.tenant)
        self.enrollment.save(update_fields=["lecture"])
        self._delete()
        self.assertFalse(type(batch).objects.filter(pk=batch.pk).exists())
        video.refresh_from_db()

    def test_cross_student_plan_is_rejected_from_either_parent_even_in_one_selection(self):
        student, peer = self._learner(2)
        row = self._plan(self.enrollment)
        row.participant.student = student
        row.participant.enrollment = peer
        row.participant.save(update_fields=["student", "enrollment"])
        for students in ([self.student.pk], [student.pk], [self.student.pk, student.pk]):
            with self.subTest(students=students):
                self._assert_rejected(row, student, peer, students=students)

    def test_unassigned_participant_keeps_ownership_through_student_and_link(self):
        row = self._plan(self.enrollment)
        type(row.participant).objects.filter(pk=row.participant_id).update(enrollment=None)
        self._delete()
        self.assertFalse(type(row).objects.filter(pk=row.pk).exists())

    def test_foreign_clinic_session_blocks_deletion_and_preserves_other_learning_rows(self):
        schedule = self._schedule(self.enrollment)
        batch = self._batch(self.enrollment)
        row = self._plan(self.enrollment)
        other = Tenant.objects.create(name="Other", code="foreign-clinic")
        clinic = row.participant.session
        type(clinic).objects.filter(pk=clinic.pk).update(tenant=other)
        self._assert_rejected(schedule, batch, row)
