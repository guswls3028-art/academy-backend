"""Exercise quick grades and the production retry command on a rollback-only QA scope."""
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.test import TestCase
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.management.commands.verify_development_wrong_notes import check_boundary
from apps.core.models import Tenant, TenantMembership, User
from apps.domains.enrollment.models import Enrollment, SessionEnrollment
from apps.domains.homework.models import HomeworkAssignment
from apps.domains.homework_results.models import Homework, HomeworkScore
from apps.domains.lectures.models import Lecture, Session
from apps.domains.parents.models import Parent
from apps.domains.progress.models import ClinicLink, LectureProgress, PendingHomeworkProgress, ProgressPolicy, SessionProgress
from apps.domains.progress.services import clinic_resolution_service, homework_recovery, progress_pipeline
from apps.domains.results.models import ScoreEditDraft
from apps.domains.students.models import Student


def _require(condition, detail):
    if not condition:
        raise CommandError(f"Homework progress QA: {detail}")


class _Grade:
    def __init__(self, tenant):
        self.tenant = tenant

        def member(role):
            user = User.objects.create_user(username=f"{tenant.code}-{role}", tenant=tenant)
            TenantMembership.ensure_active(tenant=tenant, user=user, role=role)
            return user

        self.teacher, self.parent = member("teacher"), member("parent")
        parent = Parent.objects.create(tenant=tenant, user=self.parent, name="QA Parent", phone="01000000000")
        self.student = Student.objects.create(
            tenant=tenant, user=member("student"), parent=parent, name="QA Student", ps_number="QA-1", omr_code="12345678",
        )
        lecture = Lecture.objects.create(tenant=tenant, title="QA", name="QA")
        self.session = Session.objects.create(lecture=lecture, title="QA", order=1)
        self.enrollment = Enrollment.objects.create(
            tenant=tenant, lecture=lecture, student=self.student, status="ACTIVE",
        )
        self.scope = dict(tenant_id=tenant.pk, enrollment_id=self.enrollment.pk, session_id=self.session.pk)
        self.pending = PendingHomeworkProgress.objects.filter(**self.scope)
        SessionEnrollment.objects.create(**self.scope)
        self.homework = Homework.objects.create(
            tenant=tenant, session=self.session, title="QA", cutline_mode="PERCENT", cutline_value=80,
            meta={"default_max_score": 100},
        )
        HomeworkAssignment.objects.create(**self.scope, homework=self.homework)
        ProgressPolicy.objects.create(
            lecture=lecture, homework_start_session_order=1, homework_pass_type=ProgressPolicy.HomeworkPassType.SCORE,
        )
        SessionProgress.objects.create(
            enrollment=self.enrollment, session=self.session, attendance_type="offline", video_progress_rate=93,
        )
        ScoreEditDraft.objects.create(
            tenant=tenant, session=self.session, editor_user=self.teacher, payload={"client_id": tenant.code, "changes": []},
        )

    def request(self, method, path, user, data=None, **headers):
        request = getattr(APIRequestFactory(), method)(
            path, data, format="json", HTTP_HOST="localhost", HTTP_X_TENANT_CODE=self.tenant.code, **headers,
        )
        request.tenant = self.tenant
        force_authenticate(request, user=user)
        route = resolve(path)
        response = route.func(request, **route.kwargs)
        _require(response.status_code == 200, f"{route.url_name} returned {response.status_code}")
        return response.data

    def save(self, score):
        # Execute callbacks registered by this PATCH only. The outer transaction never commits.
        with TestCase.captureOnCommitCallbacks(execute=True):
            self.request("patch", "/api/v1/homework/scores/quick/", self.teacher, {
                "homework_id": self.homework.pk, "enrollment_id": self.enrollment.pk,
                "session_id": self.session.pk, "score": score, "max_score": 100,
            }, HTTP_X_SCORE_EDITOR_CLIENT=self.tenant.code, HTTP_X_SCORE_SESSION_ID=str(self.session.pk))

    def retry(self, *, recovered=0, alert=False):
        # The cron normally scans every tenant. Restrict BOTH selection and its aggregate
        # to the disposable scope in this one-off process, including repeated retries.
        self.pending.update(due_at=timezone.now())
        output = StringIO()
        with (patch.object(PendingHomeworkProgress.objects, "get_queryset", return_value=self.pending),
              TestCase.captureOnCommitCallbacks(execute=True)):
            try:
                call_command("recover_homework_progress", stdout=output)
            except CommandError as error:
                if not alert or str(error) != "Homework progress requires attention":
                    raise
            else:
                _require(not alert, "repeated failures did not fail the cron")
        report = output.getvalue().split()
        _require(f"recovered={recovered}" in report and f"overdue_or_repeated={int(alert)}" in report
                 and "errors=0" in report and (not alert or "max_failures=3" in report), "wrong retry counters")

    def compare(self, expected_error=None):
        comparison = StringIO()
        try:
            call_command("check_homework_progress", stdout=comparison, **self.scope)
        except CommandError as error:
            if not expected_error or str(error) != expected_error:
                raise
        else:
            _require(not expected_error and comparison.getvalue().strip() == "homework_passed=matched", "unsafe comparison")

    def verify(self, score, state=None):
        passed = score == 90
        projected = passed or state is not None
        saved = HomeworkScore.objects.get(homework=self.homework, enrollment=self.enrollment)
        progress = SessionProgress.objects.get(enrollment=self.enrollment, session=self.session)
        aggregate = LectureProgress.objects.get(enrollment=self.enrollment)
        _require(saved.score == score and saved.passed == passed and progress.homework_passed == projected
                 and progress.completed == projected and aggregate.completed_sessions == int(projected)
                 and not progress.homework_submitted and progress.video_progress_rate == 93, "grade or projection drift")
        _require(self.pending.exists() == (state is not None), "unexpected pending revision")
        self.compare("Homework progress revision pending" if state else None)
        row, = self.request("get", f"/api/v1/results/admin/sessions/{self.session.pk}/scores/", self.teacher)["rows"]
        _require(row["homework_progress_refresh"] == state and row["progress_completed"] == passed
                 and row["clinic_required"] == (not passed), "staff score status mismatch")
        roster = self.request("get", "/api/v1/results/admin/clinic-targets/", self.teacher)
        _require([r["enrollment_id"] for r in roster] == ([] if passed else [self.enrollment.pk]), "clinic roster drift")
        links = ClinicLink.objects.filter(**self.scope, resolved_at__isnull=True, source_id=self.homework.pk,
                                          source_type="homework")
        targets = list(links.values_list("pk", flat=True))
        _require(len(targets) == int(not passed), "missing or duplicate clinic link")
        for user, headers in ((self.student.user, {}), (self.parent, {"HTTP_X_STUDENT_ID": str(self.student.pk)})):
            mark, = self.request("get", "/api/v1/student/grades/", user, {"scope": "rows"}, **headers)["homeworks"]
            card = self.request("get", "/api/v1/clinic/idcard/", user, **headers)
            _require((mark["homework_id"], mark["score"], mark["passed"]) == (self.homework.pk, score, passed)
                     and card["passcard_state"] == ("PASSED" if passed else "CLINIC_REQUIRED")
                     and card["can_leave"] == passed and [t["clinic_link_id"] for t in card["current_targets"]] == targets,
                     "student or selected parent view drift")
        return saved.pk, saved.updated_at, targets

    def exercise(self):
        with patch.object(homework_recovery, "refresh_pending", wraps=homework_recovery.refresh_pending) as first:
            self.save(90)
        _require(first.call_count == 1, "quick grade callback missing or duplicated")
        self.verify(90)
        # Simulate the old writer's missing marker on this scope, then undo that fixture only.
        with transaction.atomic():
            HomeworkScore.objects.filter(homework=self.homework, enrollment=self.enrollment).update(score=0, passed=False)
            self.compare("Homework pass flag mismatch")
            transaction.set_rollback(True)
        # A late aggregate error must roll back even the already calculated session.
        with (patch.object(progress_pipeline.LectureProgressCalculator, "calculate",
                           side_effect=RuntimeError("QA aggregate interruption")) as interrupted,
              patch.object(progress_pipeline.logger, "exception"), patch.object(homework_recovery.logger, "exception")):
            self.save(0)
            original = self.verify(0, "pending")
            _require(not homework_recovery.refresh_pending(**first.call_args.kwargs), "stale grade consumed correction")
            self.retry()
            self.retry(alert=True)
            _require(interrupted.call_count == 3 and self.pending.get().failures == 3, "retry count mismatch")
            _require(self.verify(0, "attention") == original, "retry changed the score or clinic link")
        self.retry(recovered=1)
        self.retry()
        _require(self.verify(0) == original, "recovery replayed the score or clinic link")


def run(*, release, production_database):
    check_boundary(release, production_database)
    code = f"qa-progress-{uuid4().hex}"
    tenant_id = None
    try:
        with (transaction.atomic(), patch.object(clinic_resolution_service, "send_clinic_resolution_notification") as send):
            tenant = Tenant.objects.create(code=code, name="QA Homework")
            tenant_id = tenant.pk
            _Grade(tenant).exercise()
            _require(not send.called, "unexpected notification")
            transaction.set_rollback(True)
    finally:
        if tenant_id is not None and (
            Tenant.objects.filter(code=code).exists() or User.objects.filter(tenant_id=tenant_id).exists()
            or Student.objects.filter(tenant_id=tenant_id).exists() or Lecture.objects.filter(tenant_id=tenant_id).exists()
            or HomeworkScore.objects.filter(homework__tenant_id=tenant_id).exists()
            or PendingHomeworkProgress.objects.filter(tenant_id=tenant_id).exists()
            or ClinicLink.objects.filter(tenant_id=tenant_id).exists()
        ):
            raise CommandError("Homework progress development rollback left residue")
