"""Paper grades and current homework targets must reach the progress projection."""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.models import Tenant, TenantMembership
from apps.domains.progress.models import ClinicLink, LectureProgress, PendingHomeworkProgress, ProgressPolicy, SessionProgress
from apps.domains.progress.services.homework_recovery import refresh_pending
from apps.domains.progress.services.progress_pipeline import ProgressPipelineService


Homework = apps.get_model("homework_results", "Homework")
HomeworkScore = apps.get_model("homework_results", "HomeworkScore")


class HomeworkScoreProgressTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Score progress", code="score-progress")
        self.teacher = get_user_model().objects.create_user(
            username="score-progress-teacher", tenant=self.tenant, is_staff=True,
        )
        TenantMembership.ensure_active(tenant=self.tenant, user=self.teacher, role="teacher")
        self.lecture = apps.get_model("lectures", "Lecture").objects.create(
            tenant=self.tenant, title="Lecture", name="Lecture",
        )
        self.session = apps.get_model("lectures", "Session").objects.create(
            lecture=self.lecture, title="Session", order=1,
        )
        student = apps.get_model("students", "Student").objects.create(
            tenant=self.tenant, name="Student", ps_number="SCORE-1", omr_code="12345678",
            user=get_user_model().objects.create_user(username="score-progress-student", tenant=self.tenant),
        )
        self.enrollment = apps.get_model("enrollment", "Enrollment").objects.create(
            tenant=self.tenant, lecture=self.lecture, student=student, status="ACTIVE",
        )
        apps.get_model("enrollment", "SessionEnrollment").objects.create(
            tenant=self.tenant, session=self.session, enrollment=self.enrollment,
        )
        self.homework = self._homework("First")
        self.policy = ProgressPolicy.objects.create(
            lecture=self.lecture, homework_start_session_order=1,
            homework_pass_type=ProgressPolicy.HomeworkPassType.SCORE,
        )
        SessionProgress.objects.create(
            enrollment=self.enrollment, session=self.session, attendance_type="offline",
            video_progress_rate=93, homework_submitted=False,
        )
        apps.get_model("results", "ScoreEditDraft").objects.create(
            tenant=self.tenant, session=self.session, editor_user=self.teacher,
            payload={"client_id": "score-progress-tab", "changes": []},
        )
        self.client = APIClient()
        self.client.force_authenticate(self.teacher)
        self.headers = {
            "HTTP_HOST": "localhost", "HTTP_X_TENANT_CODE": self.tenant.code,
            "HTTP_X_SCORE_EDITOR_CLIENT": "score-progress-tab",
            "HTTP_X_SCORE_SESSION_ID": str(self.session.id),
        }
        notice = patch("apps.domains.progress.services.clinic_resolution_service._send_resolution_notification")
        notice.start()
        self.addCleanup(notice.stop)
        self._recompute()

    def _homework(self, title, *, assigned=True, removed=False):
        homework = Homework.objects.create(
            tenant=self.tenant, session=self.session, title=title,
            cutline_mode="PERCENT", cutline_value=80,
            meta={"default_max_score": 100, **(
                {"removed_from_session_at": "2026-10-01T00:00:00Z"} if removed else {}
            )},
        )
        if assigned:
            apps.get_model("homework", "HomeworkAssignment").objects.create(
                tenant=self.tenant, session=self.session, enrollment=self.enrollment, homework=homework,
            )
        return homework

    def _score(self, homework=None, *, passed=True, attempt_index=1):
        return HomeworkScore.objects.create(
            homework=homework or self.homework, enrollment=self.enrollment, session=self.session,
            score=90 if passed else 0, max_score=100, passed=passed, attempt_index=attempt_index,
        )

    def _recompute(self):
        ProgressPipelineService().apply(enrollment_id=self.enrollment.id, session_id=self.session.id)

    def _assert_progress(self, expected, *, refresh=None, displayed=None):
        progress = SessionProgress.objects.get(enrollment=self.enrollment, session=self.session)
        self.assertEqual(progress.homework_passed, expected)
        self.assertEqual(progress.completed, expected)
        self.assertEqual(progress.attendance_type, "offline")
        self.assertEqual(progress.video_progress_rate, 93)
        self.assertFalse(progress.homework_submitted)
        self.assertEqual(
            LectureProgress.objects.get(enrollment=self.enrollment).completed_sessions, int(expected),
        )
        response = self.client.get(
            f"/api/v1/results/admin/sessions/{self.session.id}/scores/", **self.headers,
        )
        self.assertEqual(response.status_code, 200, response.data)
        row = next(row for row in response.data["rows"] if row["enrollment_id"] == self.enrollment.id)
        self.assertEqual(row["homework_progress_refresh"], refresh)
        self.assertEqual(row["progress_completed"], expected if displayed is None else displayed)
        if displayed is False:
            self.assertFalse(row["assessment_progress_completed"])
            self.assertTrue(row["clinic_required"])
        self.assertFalse(apps.get_model("submissions", "Submission").objects.filter(
            enrollment=self.enrollment,
        ).exists())

    def _patch(self, *, score=None, value=90, absent=False):
        if score is None:
            url = "/api/v1/homework/scores/quick/"
            data = {"homework_id": self.homework.id, "enrollment_id": self.enrollment.id,
                    "session_id": self.session.id, "score": value, "max_score": 100}
            if absent:
                data["meta_status"] = "NOT_SUBMITTED"
        else:
            url = f"/api/v1/homework/scores/{score.id}/"
            data = {"score": value}
            if absent:
                data["status"] = "NOT_SUBMITTED"
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(url, data, format="json", **self.headers)
        self.assertEqual(response.status_code, 200, response.data)
        return response

    def test_paper_quick_score_pass_fail_and_absence_refresh_read_models(self):
        self._patch(value=90)
        self._assert_progress(True)
        self._patch(value=0)
        self._assert_progress(False)
        self._patch(value=100)
        self._assert_progress(True)
        self._patch(absent=True)
        self._assert_progress(False)

    def test_quick_score_recovers_after_progress_interruption(self):
        self._patch(value=90)
        self._assert_progress(True)
        with patch.object(ProgressPipelineService, "_recompute_for_session",
                          side_effect=RuntimeError("simulated interruption")) as recompute:
            self._patch(value=0)
        recompute.assert_called_once()
        score = HomeworkScore.objects.get(homework=self.homework, enrollment=self.enrollment)
        self.assertEqual(score.score, 0)
        pending = PendingHomeworkProgress.objects.get()
        self.assertEqual(pending.failures, 1)
        self._assert_progress(True, refresh="pending", displayed=False)
        before = self.client.get("/api/v1/results/admin/clinic-targets/", **self.headers)
        self.assertEqual(before.status_code, 200, before.data)
        self.assertEqual([row["enrollment_id"] for row in before.data], [self.enrollment.pk])
        self._retry()
        self._assert_progress(False)
        after = self.client.get("/api/v1/results/admin/clinic-targets/", **self.headers)
        self.assertEqual(after.status_code, 200, after.data)
        self.assertEqual([row["enrollment_id"] for row in after.data], [self.enrollment.pk])
        self.assertFalse(PendingHomeworkProgress.objects.exists())
        self._retry()
        score.refresh_from_db()
        self.assertEqual(score.score, 0)
        self.assertEqual(ClinicLink.objects.filter(
            tenant=self.tenant, enrollment=self.enrollment, session=self.session,
            source_type="homework", source_id=self.homework.id, resolved_at__isnull=True,
        ).count(), 1)

    def test_student_and_selected_parent_reload_grade_and_same_passcard_after_retry(self):
        student = self.enrollment.student
        TenantMembership.ensure_active(tenant=self.tenant, user=student.user, role="student")
        parent = get_user_model().objects.create_user(username="score-progress-parent", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=parent, role="parent")
        student.parent = apps.get_model("parents", "Parent").objects.create(
            tenant=self.tenant, user=parent, name="Parent", phone="01033334444",
        )
        student.save(update_fields=["parent"])
        client = APIClient()

        def read_both(score, target_id=None):
            for user, selection in ((student.user, {}), (parent, {"HTTP_X_STUDENT_ID": str(student.pk)})):
                with self.subTest(user=user.pk, score=score, target_id=target_id):
                    client.force_authenticate(user)
                    headers = {"HTTP_HOST": "localhost", "HTTP_X_TENANT_CODE": self.tenant.code, **selection}
                    grades = client.get("/api/v1/student/grades/", {"scope": "rows"}, **headers)
                    self.assertEqual(grades.status_code, 200, grades.data)
                    mark, = grades.data["homeworks"]
                    self.assertEqual((mark["homework_id"], mark["score"], mark["passed"]),
                                     (self.homework.id, score, score == 90))
                    card = client.get("/api/v1/clinic/idcard/", **headers)
                    self.assertEqual(card.status_code, 200, card.data)
                    self.assertEqual(card.data["passcard_state"], "PASSED" if score == 90 else "CLINIC_REQUIRED")
                    self.assertEqual(card.data["can_leave"], score == 90)
                    self.assertEqual([t["clinic_link_id"] for t in card.data["current_targets"]],
                                     [] if target_id is None else [target_id])

        self._patch(value=90)
        read_both(90)
        with patch("apps.domains.progress.services.homework_recovery.refresh_pending"):
            self._patch(value=0)
        link = ClinicLink.objects.get(enrollment=self.enrollment, session=self.session,
                                      source_type="homework", source_id=self.homework.id, resolved_at__isnull=True)
        read_both(0, link.pk)
        self._retry()
        read_both(0, link.pk)
        self._retry()
        read_both(0, link.pk)

    def test_pending_score_preserves_completion_outside_score_policy(self):
        self._patch(value=90)
        with patch("apps.domains.progress.services.homework_recovery.refresh_pending"):
            self._patch(value=0)
        self.policy.homework_start_session_order = 2
        self.policy.save(update_fields=["homework_start_session_order"])
        self._assert_progress(True, refresh="pending")
        self.policy.homework_start_session_order = 1
        self.policy.homework_pass_type = ProgressPolicy.HomeworkPassType.TEACHER_APPROVAL
        self.policy.save(update_fields=["homework_start_session_order", "homework_pass_type"])
        apps.get_model("progress", "AssessmentCorrection").objects.create(
            tenant=self.tenant, session=self.session, enrollment=self.enrollment,
            source_type="homework", source_id=self.homework.id, completed=True, note="teacher decision",
        )
        self._assert_progress(True, refresh="pending")
        response = self.client.get("/api/v1/results/admin/clinic-targets/", **self.headers)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, [])
        self._retry()
        self._assert_progress(True)

    def _retry(self):
        PendingHomeworkProgress.objects.update(due_at=timezone.now() - timedelta(seconds=1))
        call_command("recover_homework_progress", stdout=StringIO())

    def test_successful_recovery_reports_prior_overdue_wait_only_once(self):
        with patch("apps.domains.progress.services.homework_recovery.refresh_pending"):
            self._patch(value=90)
        PendingHomeworkProgress.objects.update(
            pending_since=timezone.now() - timedelta(minutes=16), due_at=timezone.now() - timedelta(seconds=1),
        )
        for expected in (1, 0):
            output = StringIO()
            call_command("recover_homework_progress", stdout=output)
            fields = dict(item.split("=") for item in output.getvalue().split()[1:])
            self.assertEqual(int(fields["recovered"]), expected)
            self.assertEqual(int(fields["before_overdue_or_repeated"]), expected)
            self.assertEqual(fields["before_max_failures"], "0")
            if expected:
                self.assertGreaterEqual(int(fields["before_oldest_seconds"]), 16 * 60)
            else:
                self.assertEqual(fields["before_oldest_seconds"], "0")
            self.assertEqual(fields["overdue_or_repeated"], "0")
            self.assertEqual(fields["oldest_seconds"], "0")
            self.assertGreaterEqual(int(fields["elapsed_ms"]), 0)
        self._assert_progress(True)

    def test_second_scan_cannot_bypass_backoff_after_first_attempt_fails(self):
        with patch("apps.domains.progress.services.homework_recovery.refresh_pending"):
            self._patch(value=90)

        def run_after_competing_attempt(**scope):
            # Both scans saw the same due revision. The first committed a later retry time.
            with patch.object(ProgressPipelineService, "apply", side_effect=RuntimeError("interrupted")):
                self.assertFalse(refresh_pending(**scope))
            waiting = PendingHomeworkProgress.objects.get()
            self.assertEqual(waiting.failures, 1)
            self.assertGreater(waiting.due_at, timezone.now())
            with patch("apps.domains.progress.services.homework_recovery.timezone") as other_host:
                other_host.now.return_value = waiting.due_at + timedelta(minutes=1)
                self.assertFalse(refresh_pending(**scope))
            self.assertEqual(PendingHomeworkProgress.objects.get().due_at, waiting.due_at)
            return False

        with patch("apps.domains.progress.management.commands.recover_homework_progress.refresh_pending",
                   side_effect=run_after_competing_attempt) as competing:
            self._retry()
        competing.assert_called_once()
        self.assertEqual(PendingHomeworkProgress.objects.get().failures, 1)
        self._retry()
        self._assert_progress(True)

    def test_new_grade_does_not_wait_for_an_older_revision_backoff(self):
        with patch.object(ProgressPipelineService, "apply", side_effect=RuntimeError("interrupted")):
            self._patch(value=0)
        self.assertGreater(PendingHomeworkProgress.objects.get().due_at, timezone.now())
        self._patch(value=90)
        self.assertFalse(PendingHomeworkProgress.objects.exists())
        self._assert_progress(True)

    def test_commit_without_callback_and_out_of_order_edit(self):
        self._patch(value=90)
        with patch("apps.domains.progress.services.homework_recovery.refresh_pending") as stopped:
            self._patch(value=0)
            self._patch(value=90)
        first, last = stopped.call_args_list
        self.assertEqual(PendingHomeworkProgress.objects.count(), 1)
        self.assertFalse(refresh_pending(**first.kwargs))
        self.assertEqual(PendingHomeworkProgress.objects.get().revision, last.kwargs["revision"])
        self._retry()
        self.assertFalse(refresh_pending(**last.kwargs))
        self._assert_progress(True)
        self.assertFalse(ClinicLink.objects.filter(resolved_at__isnull=True).exists())

    def test_partial_projection_failure_is_retried_and_alerts(self):
        self._patch(value=90)
        with patch("apps.domains.progress.services.progress_pipeline.LectureProgressCalculator.calculate",
                   side_effect=RuntimeError("simulated aggregate failure")):
            self._patch(value=0)
            self._assert_progress(True, refresh="pending", displayed=False)
            self._retry()
            with self.assertRaises(CommandError):
                self._retry()
        self.assertEqual(PendingHomeworkProgress.objects.get().failures, 3)
        self._assert_progress(True, refresh="attention", displayed=False)
        self._retry()
        self._assert_progress(False)

    def test_resolution_rollback_and_single_notification_on_recovery(self):
        second = self._homework("Second")
        self._score(second, passed=True)
        link = ClinicLink.objects.create(
            tenant=self.tenant, enrollment=self.enrollment, session=self.session,
            source_type="homework", source_id=second.id, reason=ClinicLink.Reason.AUTO_FAILED, is_auto=True,
        )
        target = "apps.domains.progress.services.clinic_resolution_service."
        with patch(target + "_send_resolution_notification") as notify:
            with patch(target + "_deactivate_today_plan", side_effect=RuntimeError("interrupted resolution")):
                self._patch(value=90)
            self._assert_progress(False, refresh="pending")
            link.refresh_from_db()
            self.assertIsNone(link.resolved_at)
            notify.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                self._retry()
                self._retry()
            self._assert_progress(True)
            notify.assert_called_once()
        link.refresh_from_db()
        self.assertIsNotNone(link.resolved_at)
        self.assertEqual(len(link.resolution_history), 1)

    def test_foreign_resolved_link_blocks_quick_edit_without_modifying_previous_grade(self):
        self._patch(value=90)
        other = Tenant.objects.create(name="Foreign", code="wrong-link")
        link = ClinicLink.objects.create(
            tenant=other, enrollment=self.enrollment, session=self.session, resolved_at=timezone.now(),
            source_type="homework", source_id=self.homework.id, reason=ClinicLink.Reason.AUTO_FAILED,
        )
        response = self.client.patch(
            "/api/v1/homework/scores/quick/",
            {"homework_id": self.homework.id, "enrollment_id": self.enrollment.id,
             "session_id": self.session.id, "score": 0, "max_score": 100},
            format="json", **self.headers,
        )
        self.assertEqual(response.status_code, 404)
        # Neither detail edits nor a batch policy edit may cross that scope.
        score = HomeworkScore.objects.get(homework=self.homework)
        for url, body in (
            (f"/api/v1/homework/scores/{score.pk}/", {"score": 0}),
            (f"/api/v1/homeworks/{self.homework.pk}/", {"cutline_value": 95}),
        ):
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                rejected = self.client.patch(url, body, format="json", **self.headers)
            self.assertEqual(rejected.status_code, 404)
            self.assertEqual(callbacks, [])
            self.homework.refresh_from_db()
            self.assertEqual(self.homework.cutline_value, 80)
            score.refresh_from_db()
            self.assertTrue(score.passed)
        self.assertEqual(HomeworkScore.objects.get(homework=self.homework).score, 90)
        self.assertFalse(PendingHomeworkProgress.objects.exists())
        link.refresh_from_db()
        self.assertIsNotNone(link.resolved_at)
        self.assertEqual(link.resolution_history, [])

    def test_stopped_callback_reloads_latest_after_older_writer(self):
        self._patch(value=90)
        with patch("apps.domains.progress.services.homework_recovery.refresh_pending"):
            self._patch(value=90)
        # Simulate a correction while a rolled-back image cannot update the revision.
        HomeworkScore.objects.filter(homework=self.homework).update(score=0, passed=False)
        self._retry()
        self._assert_progress(False)
        self.assertFalse(PendingHomeworkProgress.objects.exists())

    def _compare(self, **overrides):
        scope = {"tenant_id": self.tenant.pk, "session_id": self.session.pk, "enrollment_id": self.enrollment.pk}
        output = StringIO()
        call_command("check_homework_progress", **{**scope, **overrides}, stdout=output)
        return output.getvalue().strip()

    def test_rollback_without_pending_detects_stale_progress_without_replaying_effects(self):
        self._patch(value=90)
        self.assertEqual(self._compare(), "homework_passed=matched")
        HomeworkScore.objects.filter(homework=self.homework).update(score=0, passed=False)
        self.assertFalse(PendingHomeworkProgress.objects.exists())
        before = list(HomeworkScore.objects.values())
        with CaptureQueriesContext(connection) as queries, patch.object(ProgressPipelineService, "apply") as apply:
            with self.assertRaisesMessage(CommandError, "pass flag mismatch"):
                self._compare()
        apply.assert_not_called()
        self.assertFalse(any(q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for q in queries))
        self.assertTrue(SessionProgress.objects.get(enrollment=self.enrollment).homework_passed)
        self._recompute()
        self.assertEqual(self._compare(), "homework_passed=matched")
        self.assertEqual(list(HomeworkScore.objects.values()), before)

    def test_rollback_comparison_rejects_unverified_scopes_and_pending_work(self):
        with self.assertRaisesMessage(CommandError, "No eligible"):
            self._compare()
        with patch("apps.domains.progress.services.homework_recovery.refresh_pending"):
            self._patch(value=90)
        other = Tenant.objects.create(name="Unrelated", code="unrelated-comparison")
        with self.assertRaisesMessage(CommandError, "No eligible"):
            self._compare(tenant_id=other.pk)
        with self.assertRaisesMessage(CommandError, "revision pending"):
            self._compare()
        self.assertEqual(PendingHomeworkProgress.objects.count(), 1)
        self._retry()
        self.policy.homework_pass_type = ProgressPolicy.HomeworkPassType.TEACHER_APPROVAL
        self.policy.save(update_fields=["homework_pass_type"])
        with self.assertRaisesMessage(CommandError, "No applicable"):
            self._compare()
        self.policy.homework_pass_type = ProgressPolicy.HomeworkPassType.SCORE
        self.policy.save(update_fields=["homework_pass_type"])
        self.enrollment.status = "INACTIVE"
        self.enrollment.save(update_fields=["status"])
        with self.assertRaisesMessage(CommandError, "No eligible"):
            self._compare()
        self.enrollment.status = "ACTIVE"
        self.enrollment.save(update_fields=["status"])
        SessionProgress.objects.filter(enrollment=self.enrollment).delete()
        with self.assertRaisesMessage(CommandError, "projection missing"):
            self._compare()
        self.policy.delete()
        with self.assertRaisesMessage(CommandError, "No applicable"):
            self._compare()
        self.assertFalse(ProgressPolicy.objects.exists())

    def test_pending_rejects_wrong_tenant_and_stays_visible_when_overdue(self):
        with patch("apps.domains.progress.services.homework_recovery.refresh_pending"):
            self._patch(value=90)
        other = Tenant.objects.create(name="Foreign", code="foreign-progress")
        PendingHomeworkProgress.objects.update(tenant=other, pending_since=timezone.now() - timedelta(minutes=6))
        with patch.object(ProgressPipelineService, "apply") as apply, self.assertRaises(CommandError):
            self._retry()
        apply.assert_not_called()
        self.assertTrue(PendingHomeworkProgress.objects.filter(tenant=other).exists())
        self._assert_progress(False)

    def test_recovery_keeps_manual_completion_and_later_revocation(self):
        self.policy.homework_pass_type = ProgressPolicy.HomeworkPassType.TEACHER_APPROVAL
        self.policy.save(update_fields=["homework_pass_type"])
        self._patch(value=40)
        correction = apps.get_model("progress", "AssessmentCorrection").objects.create(
            tenant=self.tenant, session=self.session, enrollment=self.enrollment,
            source_type="homework", source_id=self.homework.id, completed=True, note="teacher decision",
        )
        for decision in (True, False):
            with patch("apps.domains.progress.services.homework_recovery.refresh_pending"):
                self._patch(value=40)
            correction.completed = decision
            correction.save(update_fields=["completed"])
            self._retry()
            self._assert_progress(decision)
            correction.refresh_from_db()
            self.assertEqual(correction.completed, decision)
            self.assertEqual(correction.note, "teacher decision")
            self.assertEqual(HomeworkScore.objects.get(homework=self.homework).score, 40)

    def test_withdrawal_during_interruption_does_not_reopen_clinic(self):
        with patch("apps.domains.progress.services.homework_recovery.refresh_pending"):
            self._patch(value=90)
        self.enrollment.status = "INACTIVE"
        self.enrollment.save(update_fields=["status"])
        with patch.object(ProgressPipelineService, "apply") as apply:
            self._retry()
        apply.assert_not_called()
        self.assertFalse(PendingHomeworkProgress.objects.exists())
        self.assertEqual(HomeworkScore.objects.get(homework=self.homework).score, 90)

    def test_outer_database_error_still_attempts_next_scope(self):
        from django.db import DatabaseError

        another_session = apps.get_model("lectures", "Session").objects.create(
            lecture=self.lecture, title="Next", order=2,
        )
        for session in (self.session, another_session):
            PendingHomeworkProgress.objects.create(
                tenant=self.tenant, enrollment=self.enrollment, session=session,
            )
        with (
            patch("apps.domains.progress.management.commands.recover_homework_progress.refresh_pending",
                  side_effect=[DatabaseError("commit error"), True]) as refresh,
            self.assertRaises(CommandError),
        ):
            self._retry()
        self.assertEqual(refresh.call_count, 2)

    def test_detail_and_policy_interruption_recover_only_the_latest_original(self):
        self._patch(value=90)
        score = HomeworkScore.objects.get()
        for action in ("detail", "cutline", "maximum"):
            with self.subTest(action=action):
                with patch.object(ProgressPipelineService, "apply", side_effect=RuntimeError("interruption")):
                    if action == "detail":
                        self._patch(score=score, value=0)
                    else:
                        with self.captureOnCommitCallbacks(execute=True):
                            response = self.client.patch(
                                f"/api/v1/homeworks/{self.homework.pk}/",
                                {"cutline_value": 95 if action == "cutline" else 80,
                                 "max_score": 100 if action == "cutline" else 200},
                                format="json", **self.headers,
                            )
                        self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(PendingHomeworkProgress.objects.get().failures, 1)
                self._assert_progress(True, refresh="pending", displayed=False)
                before = HomeworkScore.objects.values().get()
                self._retry()
                self._assert_progress(False)
                self.assertEqual(HomeworkScore.objects.values().get(), before)
                if action == "detail":
                    self._patch(value=90)
                if action == "cutline":
                    with self.captureOnCommitCallbacks(execute=True):
                        response = self.client.patch(
                            f"/api/v1/homeworks/{self.homework.pk}/", {"cutline_value": 80},
                            format="json", **self.headers,
                        )
                    self.assertEqual(response.status_code, 200)
                if action != "maximum":
                    self._assert_progress(True)

    def test_cutline_batch_one_failure_does_not_block_next_student_or_reset_age(self):
        self._patch(value=90)
        student = apps.get_model("students", "Student").objects.create(
            tenant=self.tenant, name="Second", ps_number="SCORE-2", omr_code="12345679",
            user=get_user_model().objects.create_user(tenant=self.tenant, username="score-progress-second"),
        )
        second = type(self.enrollment).objects.create(
            tenant=self.tenant, lecture=self.lecture, student=student, status="ACTIVE",
        )
        apps.get_model("enrollment", "SessionEnrollment").objects.create(
            tenant=self.tenant, session=self.session, enrollment=second,
        )
        apps.get_model("homework", "HomeworkAssignment").objects.create(
            tenant=self.tenant, session=self.session, enrollment=second, homework=self.homework,
        )
        HomeworkScore.objects.create(
            enrollment=second, session=self.session, homework=self.homework,
            score=90, max_score=100, passed=True, attempt_index=1,
        )
        other = SessionProgress.objects.create(enrollment=second, session=self.session, homework_passed=True)
        original_apply = ProgressPipelineService.apply

        def interrupt_one(service, **scope):
            if scope["enrollment_id"] == self.enrollment.pk:
                raise RuntimeError("one failed projection")
            return original_apply(service, **scope)

        with patch.object(ProgressPipelineService, "apply", interrupt_one):
            self._patch(value=90)
            first = PendingHomeworkProgress.objects.get()
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.patch(
                    f"/api/v1/homeworks/{self.homework.pk}/", {"cutline_value": 95},
                    format="json", **self.headers,
                )
            self.assertEqual(response.status_code, 200, response.data)
        remaining = PendingHomeworkProgress.objects.get()
        self.assertEqual(remaining.enrollment_id, self.enrollment.pk)
        self.assertEqual(remaining.pending_since, first.pending_since)
        self.assertEqual(remaining.failures, 2)
        self.assertNotEqual(remaining.revision, first.revision)
        other.refresh_from_db()
        self.assertFalse(other.homework_passed)
        self._retry()
        self._assert_progress(False)
        self.assertFalse(PendingHomeworkProgress.objects.exists())
        self.assertEqual(HomeworkScore.objects.filter(score=90, passed=False).count(), 2)

    def test_detail_does_not_convert_a_paper_grade_into_submission_evidence(self):
        self.policy.homework_pass_type = ProgressPolicy.HomeworkPassType.SUBMIT
        self.policy.save(update_fields=["homework_pass_type"])
        score = self._score(passed=False)
        with patch("apps.domains.progress.services.homework_recovery.refresh_pending"):
            self._patch(score=score, value=100)
        self.assertTrue(PendingHomeworkProgress.objects.exists())
        self._retry()
        self._assert_progress(False)
        score.refresh_from_db()
        self.assertTrue(score.passed)

    def test_paper_detail_score_refreshes_without_online_submission(self):
        score = self._score(passed=False)
        self._patch(score=score, value=90)
        self._assert_progress(True)
        self._patch(score=score, value=0)
        self._assert_progress(False)

    def test_every_current_assignment_requires_a_passing_first_score(self):
        second = self._homework("Second")
        self._score()
        self._recompute()
        self._assert_progress(False)
        failing = self._score(second, passed=False)
        self._score(second, attempt_index=2)
        self._recompute()
        self._assert_progress(False)
        failing.passed = True
        failing.score = 90
        failing.save()
        self._recompute()
        self._assert_progress(True)

    def test_unassigned_and_removed_passes_do_not_complete_current_assignment(self):
        self._score(self._homework("Old", assigned=False))
        self._score(self._homework("Removed", removed=True))
        self._recompute()
        self._assert_progress(False)
        self._score()
        self._recompute()
        self._assert_progress(True)

    def test_legacy_scores_keep_any_pass_contract_but_removed_history_is_excluded(self):
        apps.get_model("homework", "HomeworkAssignment").objects.all().delete()
        self._score(passed=False)
        self._score(self._homework("Removed", assigned=False, removed=True))
        self._recompute()
        self._assert_progress(False)
        self._score(self._homework("Legacy", assigned=False))
        self._recompute()
        self._assert_progress(True)

    def test_cutline_and_maximum_changes_refresh_progress_in_both_directions(self):
        score = self._score()
        self._recompute()
        self._assert_progress(True)
        for cutline, maximum, expected in [(95, 100, False), (80, 100, True), (80, 200, False)]:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.patch(
                    f"/api/v1/homeworks/{self.homework.id}/",
                    {"cutline_value": cutline, "max_score": maximum},
                    format="json", **self.headers,
                )
            self.assertEqual(response.status_code, 200, response.data)
            self._assert_progress(expected)
            score.refresh_from_db()
            self.assertEqual(score.score, 90)
            self.assertIsNone(score.reviewed_submission_revision)

    def test_failed_transaction_does_not_publish_progress(self):
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            with self.assertRaises(RuntimeError), transaction.atomic():
                response = self.client.patch(
                    "/api/v1/homework/scores/quick/",
                    {"homework_id": self.homework.id, "enrollment_id": self.enrollment.id,
                     "session_id": self.session.id, "score": 100, "max_score": 100},
                    format="json", **self.headers,
                )
                self.assertEqual(response.status_code, 200, response.data)
                raise RuntimeError("rollback score edit")
        self.assertEqual(callbacks, [])
        self.assertFalse(PendingHomeworkProgress.objects.exists())
        self.assertFalse(HomeworkScore.objects.filter(enrollment=self.enrollment).exists())
        self._assert_progress(False)
