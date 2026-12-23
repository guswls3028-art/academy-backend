from unittest.mock import patch

from django.apps import apps
from rest_framework.test import APITestCase

from apps.core.models import Tenant, TenantMembership, User
from apps.domains.video.models import (
    AccessMode, Video, VideoAccess, VideoPlaybackSession, VideoProgress, VideoReviewWatchUsage, VideoWatchRequest,
)


class AttendanceDeliveryTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(code="qa-delivery", name="QA", is_active=True)
        self.staff = self.user("teacher")
        self.student_user = self.user("student")
        self.parent_user = self.user("parent")
        parent = apps.get_model("parents", "Parent").objects.create(
            tenant=self.tenant, user=self.parent_user, name="QA parent", phone="01000111222",
        )
        self.student = apps.get_model("students", "Student").objects.create(
            tenant=self.tenant, user=self.student_user, parent=parent, name="QA student",
            ps_number="QAD01", omr_code="12345678",
        )
        self.lecture = apps.get_model("lectures", "Lecture").objects.create(
            tenant=self.tenant, title="QA Lecture", name="QA", subject="QA",
        )
        self.session = apps.get_model("lectures", "Session").objects.create(
            lecture=self.lecture, title="QA Session", order=1,
        )
        self.video = Video.objects.create(
            tenant=self.tenant, session=self.session, title="QA Video", duration=600, status=Video.Status.READY,
        )
        self.enrollment = self.enroll(self.student)
        self.staff_url = f"media/videos/{self.video.pk}/"
        self.policy = self.staff_url + "attendance-delivery/"
        self.prompts = self.staff_url + "watch-requests/"
        self.student_url = f"student/video/videos/{self.video.pk}/"
        self.play = self.student_url + "playback/"
        self.home = "student/video/me/"

    def user(self, role, suffix=""):
        user = User.objects.create_user(username=f"qa-video-{role}{suffix}", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=user, role=role)
        return user

    def enroll(self, student):
        enrollment = apps.get_model("enrollment", "Enrollment").objects.create(
            tenant=self.tenant, student=student, lecture=self.lecture, status="ACTIVE",
        )
        apps.get_model("enrollment", "SessionEnrollment").objects.create(
            tenant=self.tenant, enrollment=enrollment, session=self.session,
        )
        return enrollment

    def call(self, path, method="get", payload=None, *, actor=None, status=200):
        self.client.force_authenticate(actor or self.staff)
        headers = {"HTTP_HOST": "localhost", "HTTP_X_TENANT_CODE": self.tenant.code}
        if actor == self.parent_user:
            headers["HTTP_X_STUDENT_ID"] = str(self.student.pk)
        response = getattr(self.client, method)("/api/v1/" + path, payload or {}, format="json", **headers)
        self.assertEqual(response.status_code, status, response.content[:450])
        return response.data

    def attendance(self, status):
        apps.get_model("attendance", "Attendance").objects.update_or_create(
            tenant=self.tenant, session=self.session, enrollment=self.enrollment, defaults={"status": status},
        )

    def configure(self, statuses, *, version=None, status=200):
        return self.call(self.policy, "put", {
            "expected_version": version or self.call(self.policy)["version"], "allowed_statuses": statuses,
        }, status=status)

    def request_watch(self, *, ids=None, version=None, action="request", status=200):
        return self.call(self.prompts, "post", {
            "expected_version": version or self.call(self.policy)["version"], "action": action,
            "enrollment_ids": ids if ids is not None else [self.enrollment.pk],
        }, status=status)

    def requests(self, actor=None):
        return self.call(self.home + "?include_watch_requests=1", actor=actor or self.student_user)["watch_requests"]

    def override(self, mode, *, ids=None, status=200):
        return self.call("media/video-permissions/bulk_set/", "post", {
            "video_id": self.video.pk, "enrollments": ids or [self.enrollment.pk], "access_mode": mode,
        }, status=status)

    def test_attendance_correction_controls_list_playback_progress_and_existing_token(self):
        initial = self.call(self.policy)
        self.assertIsNone(initial["allowed_statuses"])
        self.assertNotIn("SECESSION", [row["value"] for row in initial["statuses"]])
        self.assertEqual(initial["students"][0]["attendance_status"], "UNSET")
        self.assertTrue(initial["students"][0]["can_watch"])
        saved = self.configure(["ABSENT", "ONLINE"])
        self.assertFalse(saved["students"][0]["can_watch"])
        self.assertEqual(self.call(self.policy), saved)
        self.configure(None, version=initial["version"], status=409)
        listing = f"student/video/sessions/{self.session.pk}/videos/"
        for user in (self.student_user, self.parent_user):
            row = self.call(listing, actor=user)["items"][0]
            self.assertEqual((row["access_mode"], row["effective_rule"]), ("BLOCKED", "blocked"))
            self.call(self.play + "?access_check=true", actor=user, status=403)
        self.call(self.student_url + "progress/", "post", {"progress": 0.55}, actor=self.student_user, status=403)
        self.assertFalse(VideoProgress.objects.exists())
        self.attendance("ONLINE")
        self.assertEqual(self.call(listing, actor=self.student_user)["items"][0]["access_mode"], "PROCTORED_CLASS")
        self.attendance("ABSENT")
        self.assertEqual(self.call(listing, actor=self.student_user)["items"][0]["access_mode"], "FREE_REVIEW")
        with patch("apps.domains.video.services.playback_session.init_session_redis"):
            token = self.call(self.play, "post", {"device_id": "qa-device"}, actor=self.student_user)["playback_token"]
        self.attendance("PRESENT")
        self.call(self.play, "post", {"device_id": "qa-device"}, actor=self.student_user, status=403)
        for action in ("refresh", "renew", "heartbeat"):
            self.call(f"media/playback/{action}/", "post", {"token": token}, actor=self.student_user, status=403)
        self.configure(None)
        self.call(self.play + "?access_check=true", actor=self.student_user)

    def test_override_priority_does_not_grant_membership_or_restore_withdrawal(self):
        self.configure(["ABSENT"])
        self.override(AccessMode.FREE_REVIEW)
        self.call(self.play + "?access_check=true", actor=self.student_user)
        self.assertEqual(self.call(self.policy)["students"][0]["override"], "allow")
        self.attendance("ABSENT")
        self.override(AccessMode.BLOCKED)
        self.assertEqual(self.call(self.policy)["students"][0]["override"], "blocked")
        self.call(self.play + "?access_check=true", actor=self.student_user, status=403)
        self.override(AccessMode.FREE_REVIEW)
        self.attendance("SECESSION")
        self.assertEqual(self.call(self.policy)["students"], [])
        self.call(self.play + "?access_check=true", actor=self.student_user, status=403)
        self.attendance("ONLINE")
        apps.get_model("enrollment", "SessionEnrollment").objects.filter(enrollment=self.enrollment).delete()
        self.call(self.play + "?access_check=true", actor=self.student_user, status=403)
        self.assertEqual(self.call(self.policy)["students"], [])

    def test_student_only_prompt_is_idempotent_rechecked_cancelable_and_hidden_after_progress(self):
        self.assertNotIn("watch_requests", self.call(self.home, actor=self.student_user))
        initial = self.configure(["UNSET"])
        saved = self.request_watch(version=initial["version"])
        self.assertTrue(saved["students"][0]["requested"])
        first = self.requests()
        self.assertEqual([row["video_id"] for row in first], [self.video.pk])
        self.assertEqual(self.requests(self.parent_user), [])
        self.request_watch(version=initial["version"])
        self.assertEqual(self.requests(), first)
        self.assertEqual(VideoWatchRequest.objects.count(), 1)
        self.attendance("ABSENT")
        self.assertEqual(self.requests(), [])
        self.request_watch(status=409)
        self.attendance("UNSET")
        self.override(AccessMode.BLOCKED)
        self.assertEqual(self.requests(), [])
        self.override(AccessMode.FREE_REVIEW)
        self.assertEqual(self.requests(), first)
        self.request_watch(action="cancel")
        self.assertEqual(self.requests(), [])
        self.request_watch()
        self.call(self.student_url + "progress/", "post", {"progress": 0.2, "last_position": 120},
                  actor=self.student_user)
        self.assertEqual(self.requests(), [])
        row = self.call(self.policy)["students"][0]
        self.assertTrue(row["started"])
        self.assertFalse(row["can_request"])
        self.request_watch(status=409)
        self.enrollment.delete()
        self.assertFalse(VideoWatchRequest.objects.exists())

    def test_staff_stats_and_home_recheck_session_and_visibility_on_every_read(self):
        self.configure(["UNSET"])
        self.request_watch()
        self.assertEqual(len(self.requests()), 1)
        self.assertEqual(self.call(self.staff_url + "stats/")["students"][0]["access_mode"], "FREE_REVIEW")
        self.video.visibility = Video.Visibility.PUBLIC
        self.video.save(update_fields=["visibility"])
        self.assertEqual(self.requests(), [])
        self.video.visibility = Video.Visibility.ENROLLED
        self.video.save(update_fields=["visibility"])
        self.assertEqual(len(self.requests()), 1)
        self.attendance("SECESSION")
        self.assertEqual(self.requests(), [])
        row = self.call(self.staff_url + "stats/")["students"][0]
        self.assertEqual((row["access_mode"], row["effective_rule"]), ("BLOCKED", "blocked"))
        self.attendance("UNSET")
        apps.get_model("enrollment", "SessionEnrollment").objects.filter(enrollment=self.enrollment).delete()
        self.assertEqual(self.requests(), [])
        self.assertEqual(self.call(self.staff_url + "stats/")["students"][0]["access_mode"], "BLOCKED")

    def test_generic_permission_scope_and_video_version_are_consistent(self):
        base = "media/video-permissions/"
        version = self.call(self.policy)["version"]
        row = self.call(base, "post", {
            "video": self.video.pk, "enrollment": self.enrollment.pk,
            "access_mode": "BLOCKED", "rule": "blocked", "is_override": True,
        }, status=201)
        self.configure(["UNSET"], version=version, status=409)
        self.call(self.play + "?access_check=true", actor=self.student_user, status=403)
        self.call(f"{base}{row['id']}/", "delete", status=204)
        self.call(self.play + "?access_check=true", actor=self.student_user)

    def test_bulk_rechecks_every_candidate_and_ignores_all_started_evidence(self):
        peer = apps.get_model("students", "Student").objects.create(
            tenant=self.tenant, user=self.user("student", "2"), name="QA peer", ps_number="QAD02", omr_code="12345679",
        )
        second = self.enroll(peer)
        before = self.call(self.policy)["version"]
        ids = [self.enrollment.pk, second.pk]
        for evidence in (
            lambda: VideoProgress.objects.create(video=self.video, enrollment=second, last_position=1),
            lambda: VideoProgress.objects.create(video=self.video, enrollment=second, completed=True),
            lambda: VideoPlaybackSession.objects.create(
                video=self.video, enrollment=second, session_id="qa-session", device_id="qa-device",
            ),
            lambda: VideoReviewWatchUsage.objects.create(video=self.video, student=peer, used_ms=1),
        ):
            started = evidence()
            self.request_watch(ids=ids, version=before, status=409)
            self.request_watch(ids=ids, status=409)
            self.assertFalse(VideoWatchRequest.objects.exists())
            started.delete()
        self.request_watch(ids=ids)
        self.assertEqual(VideoWatchRequest.objects.count(), 2)
        self.assertEqual(len(self.requests(peer.user)), 1)
        self.request_watch(ids=ids, action="cancel")
        self.assertFalse(VideoWatchRequest.objects.exists())

    def test_invalid_or_unauthorized_targets_are_rejected_without_changing_any_grant(self):
        self.call(self.policy, actor=self.student_user, status=403)
        self.call(self.policy, actor=self.parent_user, status=403)
        for statuses in ([], ["SECESSION"], ["UNKNOWN"], ["ONLINE", "ONLINE"]):
            self.configure(statuses, status=400)
        self.request_watch(ids=[], status=400)
        for index, tenant in enumerate((self.tenant, Tenant.objects.create(code="qa-other", name="QA other"))):
            lecture = apps.get_model("lectures", "Lecture").objects.create(
                tenant=tenant, title=f"QA other {index}", name="QA other", subject="QA",
            )
            enrollment = apps.get_model("enrollment", "Enrollment").objects.create(
                tenant=tenant, lecture=lecture, student=self.student,
            )
            ids = [self.enrollment.pk, enrollment.pk]
            self.override(AccessMode.FREE_REVIEW, ids=ids, status=400)
            self.call("media/video-permissions/", "post", {
                "video": self.video.pk, "enrollment": enrollment.pk, "access_mode": "FREE_REVIEW",
            }, status=400)
            self.request_watch(ids=ids, status=409)
        self.assertFalse(VideoAccess.objects.exists())
        self.assertFalse(VideoWatchRequest.objects.exists())
        self.video.visibility = Video.Visibility.PUBLIC
        self.video.save(update_fields=["visibility"])
        self.call(self.policy, status=404)
