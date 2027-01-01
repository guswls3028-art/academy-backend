from unittest.mock import patch

from django.core.management.base import CommandError
from django.test import TestCase

from apps.core.models import Tenant, User
from apps.core.services import homework_progress_development_scenario as scenario
from apps.domains.homework_results.models import HomeworkScore
from apps.domains.progress.models import AssessmentCorrection, ClinicLink, LectureProgress, PendingHomeworkProgress, SessionProgress


class HomeworkProgressDevelopmentTests(TestCase):
    options = {"release": "sha-" + "a" * 40 + "-run-1-1", "production_database": "production"}

    def test_wrong_release_rejected_before_access(self):
        with self.assertNumQueries(0), self.assertRaises(CommandError):
            scenario.run(**self.options)

    def test_real_retry_and_alert_leave_unrelated_due_work_untouched(self):
        tenant = Tenant.objects.create(code="qa-progress-foreign", name="Unrelated")
        other = scenario._Grade(tenant)
        due = PendingHomeworkProgress.objects.create(**other.scope, failures=4)
        with patch.object(scenario, "check_boundary") as check:
            scenario.run(**self.options)
        check.assert_called_once_with(self.options["release"], self.options["production_database"])
        remaining = PendingHomeworkProgress.objects.get()
        self.assertEqual((remaining.pk, remaining.revision, remaining.failures, remaining.due_at),
                         (due.pk, due.revision, due.failures, due.due_at))
        self.assertEqual(Tenant.objects.get().pk, tenant.pk)
        self.assertEqual(SessionProgress.objects.get().enrollment_id, other.enrollment.pk)
        self.assertFalse(User.objects.exclude(tenant=tenant).exists())
        for model in (HomeworkScore, AssessmentCorrection, ClinicLink, LectureProgress):
            self.assertFalse(model.objects.exists())

    def test_replayed_resolution_notice_fails_and_rolls_back_unscored_decision(self):
        notify = scenario.clinic_resolution_service._send_resolution_notification

        def duplicate(*args):
            notify(*args)
            notify(*args)

        with (patch.object(scenario, "check_boundary"),
              patch.object(scenario.clinic_resolution_service, "_send_resolution_notification", side_effect=duplicate),
              self.assertRaisesRegex(CommandError, "repeated teacher resolution notice")):
            scenario.run(**self.options)
        for model in (Tenant, User, HomeworkScore, AssessmentCorrection, ClinicLink, PendingHomeworkProgress):
            self.assertFalse(model.objects.exists())

    def test_missing_alert_aborts_and_rolls_back_entire_scenario(self):
        actual_command = scenario.call_command

        def swallow_alert(name, **kwargs):
            try:
                actual_command(name, **kwargs)
            except CommandError:
                if name != "recover_homework_progress":
                    raise

        with (patch.object(scenario, "check_boundary"), patch.object(scenario, "call_command", side_effect=swallow_alert),
              self.assertRaisesRegex(CommandError, "did not fail the cron")):
            scenario.run(**self.options)
        for model in (Tenant, User, HomeworkScore, ClinicLink, LectureProgress, SessionProgress, PendingHomeworkProgress):
            self.assertFalse(model.objects.exists())
