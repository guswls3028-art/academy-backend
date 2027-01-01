"""Cross-domain journeys for one shared lesson with multiple teaching dates."""
from datetime import date, datetime
from zoneinfo import ZoneInfo
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from django.db import OperationalError, close_old_connections, connection, transaction
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from rest_framework.test import force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.attendance.models import Attendance, AttendanceQrPoint
from apps.domains.attendance.services.qr import class_roster
from apps.domains.attendance.views import AttendanceViewSet
from apps.domains.enrollment.models import Enrollment, SessionEnrollment
from apps.domains.lectures.models import Lecture, Section, SectionAssignment, Session, SessionScheduleChange, SessionScheduleMembership
from apps.domains.lectures.services.schedules import ScheduleConflict, save_schedules, schedule_state
from apps.domains.lectures.tests.test_lecture_stabilization import LectureTestBase, User
from apps.domains.lectures.views import LectureViewSet, SessionViewSet
from apps.domains.results.views.session_scores_view import SessionScoresView
from apps.domains.students.models import Student
from apps.domains.student_app.sessions.views import StudentSessionDetailView, StudentSessionListView
from apps.domains.video.models import Video, VideoProgress
from apps.support.lectures.schedule_queries import student_schedule_annotations
from apps.support.lectures.schedule_dependencies import lock_attendance_parent_rows
from apps.support.student_app.dashboard_dependencies import today_lecture_sessions_for_dashboard
from apps.support.student_app.session_dependencies import get_student_lecture_sessions


class TestSessionSchedules(LectureTestBase):
    def setUp(self):
        super().setUp()
        self.session = Session.objects.create(lecture=self.lecture, order=1, title="공통 1차시", date=date(2026, 4, 8))
        self.students, self.enrollments = [], []
        for index in range(3):
            user = User.objects.create_user(username=f"schedule-{index}", tenant=self.tenant)
            student = Student.objects.create(
                tenant=self.tenant, user=user, name=f"학생 {index}", ps_number=f"S{index}",
                phone=f"0103333{index:04d}", parent_phone=f"0104444{index:04d}", omr_code=f"3333{index:04d}",
            )
            enrollment = Enrollment.objects.create(tenant=self.tenant, lecture=self.lecture, student=student)
            SessionEnrollment.objects.create(tenant=self.tenant, session=self.session, enrollment=enrollment)
            Attendance.objects.create(tenant=self.tenant, session=self.session, enrollment=enrollment, status="UNSET")
            self.students.append(student)
            self.enrollments.append(enrollment)
            TenantMembership.ensure_active(tenant=self.tenant, user=user, role="student")

    def request(self, method, view, data=None, **kwargs):
        request = getattr(self.factory, method)("/", data or {}, format="json")
        request.tenant = self.tenant
        force_authenticate(request, user=self.admin)
        return view(request, **kwargs)

    def schedules(self, method="get", data=None, session=None):
        return self.request(method, SessionViewSet.as_view({method: "schedules"}), data, pk=(session or self.session).pk)

    def configure(self):
        state = self.schedules().data
        response = self.schedules("put", {"version": state["version"], "schedules": [
            {"label": "수요일", "date": "2026-04-08", "start_time": "17:00", "end_time": "18:00", "enrollment_ids": [self.enrollments[0].pk]},
            {"label": "목요일", "date": "2026-04-09", "enrollment_ids": [self.enrollments[1].pk]},
        ]})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def lecture_detail(self, method="get", data=None, lecture=None):
        action = {"get": "retrieve", "patch": "partial_update"}[method]
        return self.request(method, LectureViewSet.as_view({method: action}), data, pk=(lecture or self.lecture).pk)

    def work(self, params=None, *, session=None, user=None):
        path = f"/api/v1/results/admin/sessions/{(session or self.session).pk}/work-roster/"
        match = resolve(path)
        request = self.factory.get(path, params or {})
        request.tenant = self.tenant
        force_authenticate(request, user=user or self.admin)
        return match.func(request, **match.kwargs)

    def test_work_roster_respects_all_assigned_unassigned_and_reloads_actual_marks(self):
        schedule = self.configure()["schedules"][0]["id"]
        ids = [e.pk for e in self.enrollments]
        before = list(Attendance.objects.order_by("pk").values())
        with CaptureQueriesContext(connection) as queries:
            for scope, expected in ((None, ids), (0, ids[2:]), (schedule, ids[:1])):
                response = self.work({} if scope is None else {"schedule": scope})
                self.assertEqual(response.status_code, 200, response.data)
                data = response.data
                self.assertEqual((data["session_id"], data["lecture_id"], data["schedule_id"]),
                                 (self.session.pk, self.lecture.pk, scope))
                self.assertEqual(data["grading"], [])
                self.assertCountEqual([row["enrollment_id"] for row in data["unset"]], expected)
        self.assertFalse(any(q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for q in queries))
        self.assertEqual(list(Attendance.objects.order_by("pk").values()), before)
        self.assertEqual(data["unset"][0]["attendance_id"], before[0]["id"])
        Attendance.objects.filter(pk=data["unset"][0]["attendance_id"]).update(status="PRESENT")
        self.assertEqual(self.work({"schedule": schedule}).data["unset"], [])
        self.assertEqual(len(self.work().data["unset"]), 2)
        Attendance.objects.filter(enrollment_id=ids[1]).delete()
        Attendance.objects.filter(enrollment_id=ids[2]).update(status="SECESSION")
        self.assertEqual(self.work().data["unset"], [])
        self.assertEqual(Attendance.objects.count(), 2)

    def test_work_roster_patch_only_changes_an_unset_row_once_and_preserves_normal_correction(self):
        import urllib.parse

        schedule = self.configure()["schedules"][0]["id"]
        expected = self.work({"schedule": schedule}).data["unset"][0]
        mark = Attendance.objects.get(pk=expected["attendance_id"])
        mark.memo = "teacher memo"
        mark.save(update_fields=["memo"])
        path = f"/api/v1/lectures/attendance/{mark.pk}/"
        route = resolve(path)
        scope = {"work_unset": 1, "work_session": self.session.pk,
                 "work_enrollment": mark.enrollment_id, "work_schedule": schedule}

        def save(params, **data):
            url = f"{path}?{urllib.parse.urlencode(params, doseq=True)}"
            req = self.factory.patch(url, data, format="json")
            req.tenant = self.tenant
            force_authenticate(req, user=self.admin)
            return route.func(req, **route.kwargs)

        for change in ({"work_schedule": 0}, {"work_session": self.session.pk + 1},
                       {"work_enrollment": self.enrollments[1].pk}):
            self.assertEqual(save({**scope, **change}, status="LATE").status_code, 409)
        for change in ({"work_unset": "x"}, {"work_schedule": -1}, {"work_session": [1, 2]}):
            self.assertEqual(save({**scope, **change}, status="LATE").status_code, 400)
        for data in ({"status": "UNSET"}, {"status": "SECESSION"}, {"status": "LATE", "memo": "overwrite"}):
            self.assertEqual(save(scope, **data).status_code, 400)
        self.assertEqual(save({"work_session": self.session.pk}, status="LATE").status_code, 400)
        mark.refresh_from_db()
        self.assertEqual((mark.status, mark.memo), ("UNSET", "teacher memo"))
        saved = save(scope, status="PRESENT")
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(self.work({"schedule": schedule}).data["unset"], [])
        self.assertEqual(save(scope, status="LATE").status_code, 409)
        self.assertEqual(save(scope, status="PRESENT").status_code, 409)
        mark.refresh_from_db()
        self.assertEqual((mark.status, mark.memo), ("PRESENT", "teacher memo"))
        self.assertEqual(save({}, status="LATE").status_code, 200)
        mark.refresh_from_db()
        self.assertEqual((mark.status, mark.memo), ("LATE", "teacher memo"))

    def test_work_roster_excludes_other_sections_inactive_and_foreign_students(self):
        section = Section.objects.create(
            tenant=self.tenant, lecture=self.lecture, label="B", day_of_week=0, start_time="10:00",
        )
        other = Session.objects.create(lecture=self.lecture, section=section, order=1)
        for e in self.enrollments:
            Attendance.objects.create(tenant=self.tenant, session=other, enrollment=e, status="UNSET")
        for e in self.enrollments[:2]:
            SectionAssignment.objects.create(tenant=self.tenant, class_section=section, enrollment=e)
        Enrollment.objects.filter(pk=self.enrollments[0].pk).update(status="INACTIVE")
        rows = self.work(session=other).data["unset"]
        self.assertEqual([r["enrollment_id"] for r in rows], [self.enrollments[1].pk])
        self.assertEqual(rows[0]["student_name"], self.students[1].name)
        other_tenant = Tenant.objects.create(code="work-other", name="Other")
        lecture = Lecture.objects.create(tenant=other_tenant, title="Other", name="Other")
        hidden = Session.objects.create(lecture=lecture, order=1)
        self.assertEqual(self.work(session=hidden).status_code, 404)
        self.assertEqual(self.work(user=self.students[0].user).status_code, 403)

    def test_work_roster_query_cost_independent_of_number_of_students(self):
        self.work()
        with CaptureQueriesContext(connection) as small:
            self.assertEqual(len(self.work().data["unset"]), 3)
        for index in range(4, 31):
            user = User.objects.create_user(username=f"work-{index}", tenant=self.tenant)
            student = Student.objects.create(
                tenant=self.tenant, user=user, name=f"학생 {index}", ps_number=f"S{index}", omr_code=f"3333{index:04d}",
            )
            enrollment = Enrollment.objects.create(tenant=self.tenant, lecture=self.lecture, student=student)
            if index <= 25:
                Attendance.objects.create(tenant=self.tenant, session=self.session, enrollment=enrollment, status="UNSET")
        with CaptureQueriesContext(connection) as large:
            self.assertEqual(len(self.work().data["unset"]), 25)
        self.assertEqual(len(small), len(large))
        self.assertEqual(Attendance.objects.count(), 25)

    def test_work_roster_invalid_filters_never_expand_to_all_students(self):
        for value in ("", "-1", "invalid", str(2**63), ["0", "1"]):
            self.assertEqual(self.work({"schedule": value}).status_code, 400)
        self.assertEqual(self.work({"schedule": 9999999}).status_code, 404)
        configured = self.configure()["schedules"][0]["id"]
        other = Session.objects.create(lecture=self.lecture, order=2)
        self.assertEqual(self.work({"schedule": configured}, session=other).status_code, 404)

    def test_lecture_schedule_defaults_persist_without_rewriting_existing_lesson(self):
        saved = self.configure()
        section = Section.objects.create(
            tenant=self.tenant, lecture=self.lecture, label="기존 반", day_of_week=3, start_time="17:00",
        )
        independent = Session.objects.create(
            lecture=self.lecture, section=section, order=1, title="반별 기존 차시", date=date(2026, 4, 9),
        )
        initial = self.lecture_detail()
        self.assertEqual(initial.data["schedule_mode"], "SINGLE")
        self.assertEqual(initial.data["schedule_defaults"], [])

        defaults = [{"label": "  A반  ", "weekday": 3}, {"label": "B반", "weekday": 4}]
        update = self.lecture_detail("patch", {"schedule_mode": "SPLIT", "schedule_defaults": defaults})
        self.assertEqual(update.status_code, 200, update.data)
        self.assertEqual(self.lecture_detail().data["schedule_defaults"], [
            {"label": "A반", "weekday": 3}, {"label": "B반", "weekday": 4},
        ])
        defaults_only = self.lecture_detail("patch", {"schedule_defaults": [
            {"label": "수요일반", "weekday": 3}, {"label": "목요일반", "weekday": 4},
        ]})
        self.assertEqual(defaults_only.status_code, 200, defaults_only.data)
        self.assertEqual(defaults_only.data["schedule_mode"], "SPLIT")

        self.assertEqual(self.lecture_detail("patch", {"schedule_mode": "SINGLE"}).status_code, 400)
        archived = self.lecture_detail("patch", {"is_active": False, "description": "운영 기록"})
        self.assertEqual(archived.status_code, 200, archived.data)
        self.assertFalse(archived.data["is_active"])
        self.assertEqual(archived.data["schedule_mode"], "SPLIT")
        single = self.lecture_detail("patch", {"schedule_mode": "SINGLE", "schedule_defaults": []})
        self.assertEqual(single.status_code, 200, single.data)
        self.assertEqual(self.lecture_detail().data["schedule_mode"], "SINGLE")
        self.assertEqual(self.schedules().data, saved)
        independent.refresh_from_db()
        self.assertEqual(independent.section_id, section.pk)
        self.assertEqual(independent.date, date(2026, 4, 9))

    def test_lecture_schedule_defaults_reject_invalid_rows_and_foreign_lecture(self):
        good = {"label": "A반", "weekday": 3}
        for row in (
            {"label": "B반", "weekday": True}, {"label": "B반", "weekday": 3.5},
            {"label": "B반", "weekday": 0}, {"label": "B반", "weekday": 8},
            {"label": " a반 ", "weekday": 4}, {"label": 42, "weekday": 4},
            {"label": "B반", "weekday": 4, "date": "2026-11-01"},
        ):
            with self.subTest(row=row):
                response = self.lecture_detail("patch", {"schedule_mode": "SPLIT", "schedule_defaults": [good, row]})
                self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.lecture_detail().data["schedule_defaults"], [])
        other = Tenant.objects.create(name="Other", code="other-lecture-defaults")
        lecture = Lecture.objects.create(tenant=other, name="Other", title="Other")
        self.assertEqual(self.lecture_detail("patch", {"schedule_defaults": [good]}, lecture=lecture).status_code, 404)
        self.assertEqual(Lecture.objects.get(pk=lecture.pk).schedule_defaults, [])

    def test_explicit_lecture_schedule_routes_require_both_settings_and_reuse_staff_boundary(self):
        create = resolve("/api/v1/lectures/lectures/with-schedule-settings/")
        lecture_data = {"title": "새 강의", "name": "담당", "subject": "수학"}
        settings = {"schedule_mode": "SPLIT", "schedule_defaults": [
            {"label": "A반", "weekday": 3}, {"label": "B반", "weekday": 4},
        ]}
        denied_create = self.factory.post("/", {**lecture_data, **settings}, format="json")
        denied_create.tenant = self.tenant
        force_authenticate(denied_create, user=self.students[0].user)
        self.assertEqual(create.func(denied_create).status_code, 403)
        self.assertEqual(self.request("post", create.func, {**lecture_data, "schedule_mode": "SPLIT"}).status_code, 400)
        self.assertFalse(Lecture.objects.filter(tenant=self.tenant, title=lecture_data["title"]).exists())
        created = self.request("post", create.func, {**lecture_data, **settings})
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["tenant"], self.tenant.pk)
        self.assertEqual(created.data["schedule_defaults"], settings["schedule_defaults"])

        patch = resolve(f"/api/v1/lectures/lectures/{created.data['id']}/schedule-settings/")
        rejected = self.request("patch", patch.func, {"description": "저장하지 않음", "schedule_defaults": []}, **patch.kwargs)
        self.assertEqual(rejected.status_code, 400, rejected.data)
        lecture = Lecture.objects.get(pk=created.data["id"])
        self.assertEqual(lecture.description, "")
        self.assertEqual(lecture.schedule_mode, "SPLIT")

        single = {"schedule_mode": "SINGLE", "schedule_defaults": [], "description": "새 기본값"}
        denied = self.factory.patch("/", single, format="json")
        denied.tenant = self.tenant
        force_authenticate(denied, user=self.students[0].user)
        self.assertEqual(patch.func(denied, **patch.kwargs).status_code, 403)
        updated = self.request("patch", patch.func, single, **patch.kwargs)
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(updated.data["schedule_mode"], "SINGLE")
        self.assertEqual(updated.data["schedule_defaults"], [])
        self.assertEqual(updated.data["description"], "새 기본값")

        other = Tenant.objects.create(name="Other", code="other-schedule-settings")
        foreign = Lecture.objects.create(tenant=other, name="Other", title="Other")
        foreign_patch = resolve(f"/api/v1/lectures/lectures/{foreign.pk}/schedule-settings/")
        self.assertEqual(self.request("patch", foreign_patch.func, single, **foreign_patch.kwargs).status_code, 404)

    def create_payload(self, **changes):
        return {
            "lecture": self.lecture.pk, "regular_order": 2, "date": "2026-04-15",
            "create_request_id": str(uuid4()),
            "initial_schedules": [
                {"label": "수요일", "date": "2026-04-15", "start_time": "17:00", "end_time": "18:00"},
                {"label": "목요일", "date": "2026-04-16"},
            ],
            **changes,
        }

    def create_session(self, payload):
        return self.request("post", resolve("/api/v1/lectures/sessions/with-schedules/").func, payload)

    def test_initial_schedules_create_once_and_replay_with_no_implicit_roster(self):
        payload = self.create_payload()
        first = self.create_session(payload)
        self.assertEqual(first.status_code, 201, first.data)
        new_session = Session.objects.get(pk=first.data["id"])
        self.assertEqual([day["label"] for day in first.data["schedule_dates"]], ["수요일", "목요일"])
        self.assertEqual(self.schedules(session=new_session).data["roster"], [])
        self.assertFalse(Attendance.objects.filter(session=new_session).exists())

        retry = self.create_session(payload)
        self.assertEqual(retry.status_code, 201, retry.data)
        self.assertEqual(retry.data, first.data)
        self.assertEqual(Session.objects.filter(lecture=self.lecture).count(), 2)
        self.assertEqual(SessionScheduleChange.objects.filter(session=new_session).count(), 1)

        mismatch = self.create_session({**payload, "title": "다른 차시"})
        self.assertEqual(mismatch.status_code, 409, mismatch.data)
        self.assertEqual(Session.objects.filter(lecture=self.lecture).count(), 2)
        different_request = self.create_session({**payload, "create_request_id": str(uuid4())})
        self.assertEqual(different_request.status_code, 400, different_request.data)

    def test_initial_schedule_validation_rolls_back_session_and_insert_order(self):
        payload = self.create_payload(session_type="SUPPLEMENT", title="보강", regular_order=None, insert_after_order=0)
        payload["initial_schedules"][1]["label"] = "수요일"
        self.assertEqual(self.create_session(payload).status_code, 400)
        self.session.refresh_from_db()
        self.assertEqual(self.session.order, 1)
        self.assertEqual(Session.objects.filter(lecture=self.lecture).count(), 1)
        self.assertFalse(SessionScheduleChange.objects.filter(session__lecture=self.lecture).exists())

        payload["initial_schedules"][1].update(label="목요일", date="2026-02-29")
        self.assertEqual(self.create_session(payload).status_code, 400)
        payload["initial_schedules"][1]["date"] = "2026-04-16"
        payload["initial_schedules"][1]["enrollment_ids"] = [self.enrollments[0].pk]
        self.assertEqual(self.create_session(payload).status_code, 400)
        self.assertEqual(Session.objects.filter(lecture=self.lecture).count(), 1)

    def test_initial_schedule_replay_still_checks_tenant_and_section(self):
        payload = self.create_payload()
        self.assertEqual(self.create_session(payload).status_code, 201)
        other_tenant = Tenant.objects.create(name="Other", code="schedule-other")
        other_lecture = Lecture.objects.create(tenant=other_tenant, name="Other", title="Other")
        foreign_section = Section.objects.create(
            tenant=other_tenant, lecture=other_lecture, label="외부", day_of_week=1, start_time="17:00",
        )
        self.assertEqual(self.create_session({**payload, "lecture": other_lecture.pk}).status_code, 403)
        self.assertEqual(self.create_session({**payload, "section": foreign_section.pk}).status_code, 400)
        self.assertFalse(Session.objects.filter(lecture=other_lecture).exists())

    def test_initial_schedule_pair_and_optional_time_types_are_checked(self):
        payload = self.create_payload()
        for missing in ("initial_schedules", "create_request_id"):
            with self.subTest(missing=missing):
                self.assertEqual(self.create_session({k: v for k, v in payload.items() if k != missing}).status_code, 400)
        payload["initial_schedules"][0]["start_time"] = True
        self.assertEqual(self.create_session(payload).status_code, 400)
        payload["initial_schedules"][0]["start_time"] = "17:00:59"
        self.assertEqual(self.create_session(payload).status_code, 400)
        self.assertEqual(Session.objects.filter(lecture=self.lecture).count(), 1)

    def test_shared_video_progress_and_attendance_survive_assignment_move_and_removal(self):
        video = Video.objects.create(tenant=self.tenant, session=self.session, title="공유 영상", status="READY")
        progress = VideoProgress.objects.create(video=video, enrollment=self.enrollments[0], progress=.65)
        Attendance.objects.filter(enrollment=self.enrollments[0]).update(status="LATE")
        state = self.configure()
        self.assertEqual(state, self.schedules().data)
        state["schedules"][0]["enrollment_ids"] = []
        state["schedules"][1]["enrollment_ids"].append(self.enrollments[0].pk)
        response = self.schedules("put", state)
        self.assertEqual(response.status_code, 200, response.data)
        response = self.schedules("put", {"version": response.data["version"], "schedules": []})
        self.assertEqual(response.status_code, 200)
        progress.refresh_from_db()
        self.assertEqual(progress.progress, .65)
        self.assertEqual(video.session_id, self.session.pk)
        self.assertEqual(Attendance.objects.get(enrollment=self.enrollments[0]).status, "LATE")
        self.assertEqual(SessionEnrollment.objects.filter(session=self.session).count(), 3)
        self.assertEqual(SessionScheduleChange.objects.filter(session=self.session).count(), 3)

    def test_duplicate_foreign_invalid_and_stale_configuration_are_atomic(self):
        state = self.configure()
        other = Session.objects.create(lecture=self.lecture, order=2, title="다른 차시")
        foreign = other.schedules.create(label="외부", date=date(2026, 4, 9))
        invalid_rows = [
            [{**state["schedules"][0], "enrollment_ids": [self.enrollments[0].pk] * 2}],
            [{**state["schedules"][0], "id": foreign.pk}],
            [{**state["schedules"][0], "enrollment_ids": [True]}],
            [{**state["schedules"][0], "enrollment_ids": [9223372036854775808]}],
            [{**state["schedules"][0], "date": "2026-02-30"}],
            [{**state["schedules"][0], "end_time": "16:00"}],
        ]
        for rows in invalid_rows:
            with self.subTest(rows=rows):
                response = self.schedules("put", {"version": state["version"], "schedules": rows})
                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(self.schedules().data, state)
        self.assertEqual(self.schedules("put", {"version": "stale", "schedules": []}).status_code, 409)
        self.assertEqual(self.schedules("post", [1]).status_code, 400)
        self.assertEqual(SessionScheduleChange.objects.count(), 1)

    def test_scope_filters_attendance_scores_and_bulk_present_with_undo(self):
        state = self.configure()
        selected = state["schedules"][1]["id"]
        response = self.request("get", AttendanceViewSet.as_view({"get": "list"}), {"session": self.session.pk, "schedule": selected})
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data.get("results", response.data) if isinstance(response.data, dict) else response.data
        self.assertEqual([r["enrollment_id"] for r in rows], [self.enrollments[1].pk])
        scores = self.request("get", SessionScoresView.as_view(), {"schedule": selected}, session_id=self.session.pk)
        self.assertEqual(scores.status_code, 200, scores.data)
        self.assertEqual([r["enrollment_id"] for r in scores.data["rows"]], [self.enrollments[1].pk])
        response = self.request("post", AttendanceViewSet.as_view({"post": "bulk_set_present"}), {"session": self.session.pk, "schedule": selected})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["updated"], 1)
        self.assertEqual(list(Attendance.objects.order_by("enrollment_id").values_list("status", flat=True)), ["UNSET", "PRESENT", "UNSET"])
        undo = self.request("post", AttendanceViewSet.as_view({"post": "bulk_undo_present"}), {"undo_token": response.data["undo_token"]})
        self.assertEqual(undo.status_code, 200, undo.data)
        self.assertFalse(Attendance.objects.exclude(status="UNSET").exists())
        for scope in ("bad", "999999999999999999999999", "-1"):
            invalid = self.request("post", AttendanceViewSet.as_view({"post": "bulk_set_present"}), {"session": self.session.pk, "schedule": scope})
            self.assertEqual(invalid.status_code, 400)
        unassigned = self.request("get", SessionScoresView.as_view(), {"schedule": "0"}, session_id=self.session.pk)
        self.assertEqual([r["enrollment_id"] for r in unassigned.data["rows"]], [self.enrollments[2].pk])

    def test_malformed_scope_and_session_ids_are_client_errors(self):
        for params in (
            {"session": "wrong", "schedule": "0"},
            {"session": "9223372036854775808", "schedule": "0"},
            {"session": self.session.pk, "schedule": "9" * 5000},
        ):
            response = self.request("get", AttendanceViewSet.as_view({"get": "list"}), params)
            self.assertEqual(response.status_code, 400)

    def progress(self, day=None):
        params = {"include_progress": "1"}
        if day:
            params["date"] = day
        response = self.request("get", SessionViewSet.as_view({"get": "list"}), params)
        self.assertEqual(response.status_code, 200, response.data)
        return [(row["attendance_filled"], row["attendance_total"]) for row in response.data]

    def today(self, day="2026-04-08"):
        response = self.request("get", SessionViewSet.as_view({"get": "list"}),
                                {"date": day, "include_progress": "1"})
        self.assertEqual(response.status_code, 200, response.data)
        row, = response.data
        return row

    def attendance_roster(self, day="2026-04-08", *, session=None, **filters):
        match = resolve(f"/api/v1/lectures/sessions/{(session or self.session).pk}/attendance-roster/")
        return self.request("get", match.func, {"date": day, **filters}, **match.kwargs)

    def test_today_partial_roster_counts_only_actionable_marks_and_reloads_after_edit(self):
        for index in range(3, 30):
            user = User.objects.create_user(username=f"schedule-{index}", tenant=self.tenant)
            student = Student.objects.create(
                tenant=self.tenant, user=user, name=f"학생 {index}", ps_number=f"S{index}", omr_code=f"3333{index:04d}",
            )
            enrollment = Enrollment.objects.create(tenant=self.tenant, lecture=self.lecture, student=student)
            self.enrollments.append(enrollment)
            if index < 25:
                SessionEnrollment.objects.create(tenant=self.tenant, session=self.session, enrollment=enrollment)
                Attendance.objects.create(tenant=self.tenant, session=self.session, enrollment=enrollment)
        Attendance.objects.filter(session=self.session).update(status="PRESENT")
        initial = self.today()
        self.assertEqual((initial["attendance_filled"], initial["attendance_total"]), (25, 30))
        self.assertEqual(initial["attendance_unset"], 0)
        self.assertEqual((initial["attendance_roster_total"], initial["attendance_roster_difference"]), (25, 5))
        row = Attendance.objects.get(session=self.session, enrollment=self.enrollments[1])
        for status, expected in (("UNSET", [row.pk]), ("LATE", [])):
            saved = self.request("patch", AttendanceViewSet.as_view({"patch": "partial_update"}), {"status": status}, pk=row.pk)
            self.assertEqual(saved.status_code, 200, saved.data)
            result = self.attendance_roster()
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual([item["attendance_id"] for item in result.data["unset"]], expected)
            self.assertEqual(self.today()["attendance_unset"], len(expected))
            self.assertEqual({item["enrollment_id"] for item in result.data["roster_difference"]},
                             {e.pk for e in self.enrollments[25:]})
        self.assertEqual(Attendance.objects.filter(session=self.session).count(), 25)
        self.assertEqual(SessionEnrollment.objects.filter(session=self.session).count(), 25)

    def test_today_detail_rejects_missing_invalid_foreign_and_ambiguous_scopes(self):
        self.configure()
        match = resolve(f"/api/v1/lectures/sessions/{self.session.pk}/attendance-roster/")
        day = "2026-04-08"
        other = self.session.schedules.get(date="2026-04-09").pk
        for params in ({}, {"date": ""}, {"date": [day, day]}, {"date": "2026-02-30"},
                       *({"date": day, "schedule": value} for value in ("", "x", 0, 2**63, [1, 2]))):
            with self.subTest(params=params):
                self.assertEqual(self.request("get", match.func, params, **match.kwargs).status_code, 400)
        self.assertEqual(self.attendance_roster(schedule=other).status_code, 404)
        self.assertEqual(self.attendance_roster("2026-04-10").status_code, 404)
        tenant = Tenant.objects.create(code="roster-other", name="외부")
        lecture = Lecture.objects.create(tenant=tenant, title="외부", name="외부")
        foreign = Session.objects.create(lecture=lecture, order=1, date=self.session.date)
        self.assertEqual(self.attendance_roster(session=foreign).status_code, 404)
        request = self.factory.get("/", {"date": day})
        request.tenant = self.tenant
        force_authenticate(request, user=self.students[0].user)
        self.assertEqual(match.func(request, **match.kwargs).status_code, 403)

    def test_supplement_roster_excludes_withdrawals_until_explicit_restoration(self):
        extra = Session.objects.create(lecture=self.lecture, session_type="SUPPLEMENT", order=2, date=date(2026, 4, 9))
        mark = Attendance.objects.create(tenant=self.tenant, session=extra, enrollment=self.enrollments[0],
                                         status="SECESSION")
        Enrollment.objects.filter(pk=self.enrollments[1].pk).update(status="INACTIVE")
        Student.objects.filter(pk=self.students[2].pk).update(deleted_at=datetime.now(ZoneInfo("Asia/Seoul")))
        for status, expected in (("SECESSION", []), ("UNSET", [mark.pk])):
            if status == "UNSET":
                Attendance.objects.filter(pk=mark.pk).update(status=status)
            data = self.attendance_roster("2026-04-09", session=extra).data
            self.assertEqual([row["attendance_id"] for row in data["unset"]], expected)
            self.assertEqual(data["roster_difference"], [])
            row = self.today("2026-04-09")
            self.assertEqual((row["attendance_unset"], row["attendance_roster_difference"]), (len(expected), 0))
        Enrollment.objects.filter(pk=self.enrollments[1].pk).update(status="ACTIVE")
        diff = self.attendance_roster("2026-04-09", session=extra).data["roster_difference"]
        self.assertEqual([item["enrollment_id"] for item in diff], [self.enrollments[1].pk])
        self.assertFalse(SessionEnrollment.objects.filter(session=extra).exists())

    def test_today_query_count_is_constant_and_reads_never_populate_missing_marks(self):
        params = {"date": "2026-04-08", "include_progress": "1"}
        view = SessionViewSet.as_view({"get": "list"})
        def read():
            with CaptureQueriesContext(connection) as queries:
                response = self.request("get", view, params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.attendance_roster().status_code, 200)
            self.assertFalse(any(q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for q in queries))
            return len(queries), len(response.data)
        before, count = read()
        self.assertEqual(count, 1)
        for order in range(2, 6):
            Session.objects.create(lecture=self.lecture, order=order, date=self.session.date)
        self.assertEqual(read(), (before, 5))

    def test_today_counts_recorded_status_not_roster_rows_and_reloads_after_reset(self):
        self.assertEqual(self.progress(), [(0, 3)])
        ordinary = self.request("get", SessionViewSet.as_view({"get": "list"}))
        self.assertNotIn("attendance_filled", ordinary.data[0])
        self.assertNotIn("attendance_total", ordinary.data[0])
        for params in ({"include_progress": "1"}, {"date": "2026-04-08"}):
            row = self.request("get", SessionViewSet.as_view({"get": "list"}), params).data[0]
            self.assertFalse({"attendance_unset", "attendance_roster_total", "attendance_roster_difference"} & row.keys())
        self.configure()
        row = Attendance.objects.get(enrollment=self.enrollments[0])
        for status, count in (("ABSENT", 1), ("PRESENT", 1), ("UNSET", 0)):
            response = self.request("patch", AttendanceViewSet.as_view({"patch": "partial_update"}),
                                    {"status": status}, pk=row.pk)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(self.progress("2026-04-08"), [(count, 1)])
            self.assertEqual(self.progress("2026-04-09"), [(0, 1)])
            self.assertEqual(self.progress(), [(count, 3)])

    def test_progress_excludes_withdrawn_and_unavailable_students_on_both_rosters(self):
        self.configure()
        Attendance.objects.filter(enrollment=self.enrollments[0]).update(status="SECESSION")
        Attendance.objects.exclude(enrollment=self.enrollments[0]).update(status="LATE")
        Enrollment.objects.filter(pk=self.enrollments[1].pk).update(status="INACTIVE")
        Student.objects.filter(pk=self.students[2].pk).update(deleted_at=datetime.now(ZoneInfo("Asia/Seoul")))
        self.assertEqual(self.progress(), [(0, 0)])
        self.assertEqual(self.progress("2026-04-08"), [(0, 0)])
        self.assertEqual(self.progress("2026-04-09"), [(0, 0)])

    def test_progress_on_same_day_counts_each_assignment_once_and_ignores_unassigned(self):
        self.configure()
        self.session.schedules.update(date=date(2026, 4, 8))
        Attendance.objects.exclude(enrollment=self.enrollments[1]).update(status="ONLINE")
        self.assertEqual(self.progress("2026-04-08"), [(1, 2)])
        self.assertEqual(self.progress("2026-04-09"), [])
        first, second = self.session.schedules.order_by("pk")
        mark = Attendance.objects.get(enrollment=self.enrollments[1])
        expected = [{"attendance_id": mark.pk, "student_name": self.students[1].name,
                     "enrollment_id": self.enrollments[1].pk, "schedule_id": second.pk}]
        self.assertEqual(self.attendance_roster().data["unset"], expected)
        self.assertEqual(self.attendance_roster(schedule=first.pk).data["unset"], [])
        self.assertEqual(self.attendance_roster(schedule=second.pk).data["unset"], expected)
        self.assertEqual(self.today()["attendance_unset"], 1)
        self.assertEqual(self.today()["attendance_roster_difference"], 0)
        Attendance.objects.filter(pk=mark.pk).delete()
        self.assertEqual(self.today()["attendance_roster_difference"], 1)
        self.assertEqual(self.attendance_roster(schedule=first.pk).data["roster_difference"], [])
        self.assertEqual(self.attendance_roster().data["roster_difference"][0]["schedule_id"], second.pk)

    def test_section_progress_matches_only_current_tenant_class_and_session(self):
        section = Section.objects.create(tenant=self.tenant, lecture=self.lecture, label="A", section_type="CLASS",
                                         day_of_week=0, start_time="10:00")
        current = Session.objects.create(lecture=self.lecture, section=section, order=1, date=date(2026, 4, 9))
        for enrollment in self.enrollments[:2]:
            SectionAssignment.objects.create(tenant=self.tenant, class_section=section, enrollment=enrollment)
        Attendance.objects.filter(enrollment=self.enrollments[0]).update(status="SECESSION")
        Attendance.objects.create(tenant=self.tenant, session=current, enrollment=self.enrollments[0], status="LATE")
        other = Tenant.objects.create(code="foreign-mark", name="Other")
        Attendance.objects.create(tenant=other, session=current, enrollment=self.enrollments[1], status="PRESENT")
        Attendance.objects.create(tenant=self.tenant, session=current, enrollment=self.enrollments[2], status="ABSENT")
        self.assertEqual(self.progress("2026-04-09"), [(1, 2)])
        self.assertEqual(self.progress("2026-04-08"), [(0, 2)])
        # Equal row counts hide an out-of-section mark and a different student's missing row.
        today = self.today("2026-04-09")
        self.assertEqual((today["attendance_unset"], today["attendance_roster_difference"]), (0, 1))
        data = self.attendance_roster("2026-04-09", session=current).data
        self.assertEqual(data["unset"], [])
        self.assertEqual(data["roster_difference"], [{"enrollment_id": self.enrollments[1].pk,
                         "student_name": self.students[1].name, "schedule_id": None}])

    def test_student_calendar_today_and_qr_follow_assigned_date(self):
        self.configure()
        for day in ("2026-04-08", "2026-04-09"):
            staff = self.request("get", SessionViewSet.as_view({"get": "list"}), {"date": day, "include_progress": "1"})
            self.assertEqual(staff.status_code, 200, staff.data)
            self.assertEqual([row["id"] for row in staff.data], [self.session.pk])
            self.assertEqual(len(staff.data[0]["schedule_dates"]), 2)
            self.assertEqual(staff.data[0]["attendance_total"], 1)
            self.assertEqual(staff.data[0]["attendance_filled"], 0)
        expected = [date(2026, 4, 8), date(2026, 4, 9), None]
        point = AttendanceQrPoint.objects.create(tenant=self.tenant, kind="class", lecture=self.lecture, label="수업")
        for index, student in enumerate(self.students):
            with self.subTest(student=index):
                session = Session.objects.annotate(**student_schedule_annotations(tenant=self.tenant, student=student)).get(pk=self.session.pk)
                self.assertEqual(session.effective_date, expected[index])
                self.assertTrue(session.schedule_configured)
                today = today_lecture_sessions_for_dashboard(tenant=self.tenant, student=student, today=date(2026, 4, 9))
                self.assertEqual(today.exists(), index == 1)
                qr = class_roster(tenant=self.tenant, student=student, point=point, now=datetime(2026, 4, 9, 17, tzinfo=ZoneInfo("Asia/Seoul")))
                self.assertEqual(qr.exists(), index == 1)
                rows = get_student_lecture_sessions(session_ids=[self.session.pk], tenant=self.tenant, student=student, hidden_before=None, hidden_session_ids=set())
                self.assertEqual(rows[0].effective_date, expected[index])
                request = self.factory.get("/")
                request.tenant = self.tenant
                force_authenticate(request, user=student.user)
                detail = StudentSessionDetailView.as_view()(request, pk=self.session.pk)
                self.assertEqual(detail.status_code, 200, detail.data)
                self.assertEqual(detail.data["date"], expected[index].isoformat() if expected[index] else None)
                self.assertTrue(detail.data["schedule_configured"])
                listing = StudentSessionListView.as_view()(request)
                self.assertEqual(listing.status_code, 200, listing.data)
                self.assertEqual(listing.data[0]["date"], detail.data["date"])
                denied = SessionViewSet.as_view({"get": "schedules"})(request, pk=self.session.pk)
                self.assertEqual(denied.status_code, 403)

    def test_copy_shifts_dates_adds_active_roster_without_restoring_removed_students(self):
        self.configure()
        target = Session.objects.create(lecture=self.lecture, order=2, title="다음 차시", date=date(2026, 4, 15))
        Attendance.objects.create(tenant=self.tenant, session=target, enrollment=self.enrollments[1], status="SECESSION")
        self.enrollments[2].status = "INACTIVE"
        self.enrollments[2].save(update_fields=["status"])
        response = self.schedules("post", {"version": schedule_state(target)["version"], "source_session": self.session.pk}, target)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row["date"] for row in response.data["schedules"]], ["2026-04-15", "2026-04-16"])
        self.assertEqual([row["enrollment_id"] for row in response.data["roster"]], [self.enrollments[0].pk])
        self.assertEqual(Attendance.objects.get(session=target, enrollment=self.enrollments[0]).status, "UNSET")
        self.assertEqual(Attendance.objects.get(session=target, enrollment=self.enrollments[1]).status, "SECESSION")

    def test_copy_omits_retained_withdrawn_source_after_another_session_reopens(self):
        self.configure()
        withdrawn, active, unassigned = self.enrollments
        reopened = Session.objects.create(lecture=self.lecture, order=2, title="복구할 차시", date=date(2026, 4, 15))
        SessionEnrollment.objects.create(tenant=self.tenant, session=reopened, enrollment=withdrawn)
        restored = Attendance.objects.create(tenant=self.tenant, session=reopened, enrollment=withdrawn)
        source = Attendance.objects.get(session=self.session, enrollment=withdrawn)
        edit = AttendanceViewSet.as_view({"patch": "partial_update"})
        response = self.request("patch", edit, {
            "status": "SECESSION", "confirm_secession": True, "secession_scope": "lecture",
        }, pk=source.pk)
        self.assertEqual(response.status_code, 200, response.data)
        response = self.request("patch", edit, {"status": "ONLINE", "restore_scope": "lecture"}, pk=restored.pk)
        self.assertEqual(response.status_code, 200, response.data)
        withdrawn.refresh_from_db()
        self.assertEqual(withdrawn.status, "ACTIVE")
        self.assertTrue(SessionEnrollment.objects.filter(session=self.session, enrollment=withdrawn).exists())
        before = self.schedules().data
        self.assertEqual(before["schedules"][0]["enrollment_ids"], [withdrawn.pk])

        target = Session.objects.create(lecture=self.lecture, order=3, title="다음 차시", date=date(2026, 4, 22))
        payload = {"version": schedule_state(target)["version"], "source_session": self.session.pk}
        with patch("apps.domains.lectures.services.schedules.lock_attendance_parent_rows",
                   wraps=lock_attendance_parent_rows) as lock:
            response = self.schedules("post", payload, target)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(SessionEnrollment.objects.filter(session=target, enrollment=withdrawn).exists())
        self.assertFalse(Attendance.objects.filter(session=target, enrollment=withdrawn).exists())
        self.assertNotIn(withdrawn.pk, lock.call_args.kwargs["enrollment_ids"])
        self.assertNotIn(withdrawn.student_id, lock.call_args.kwargs["student_ids"])
        copied = self.schedules(session=target).data
        self.assertEqual([s["enrollment_ids"] for s in copied["schedules"]], [[], [active.pk]])
        self.assertEqual(copied["unassigned_enrollment_ids"], [unassigned.pk])
        self.assertEqual(Attendance.objects.get(session=target, enrollment=active).status, "UNSET")
        self.assertEqual(self.schedules().data, before)
        source.refresh_from_db()
        restored.refresh_from_db()
        self.assertEqual((source.status, restored.status), ("SECESSION", "ONLINE"))

    def test_copy_rechecks_source_withdrawal_after_waiting_for_parent_locks(self):
        self.configure()
        withdrawn = self.enrollments[0]
        target = Session.objects.create(lecture=self.lecture, order=2, title="다음 차시", date=date(2026, 4, 15))
        payload = {"version": schedule_state(target)["version"], "source_session": self.session.pk}

        def withdraw_before_lock(**kwargs):
            self.assertIn(withdrawn.pk, kwargs["enrollment_ids"])
            Attendance.objects.filter(session=self.session, enrollment=withdrawn).update(status="SECESSION")
            return lock_attendance_parent_rows(**kwargs)

        with patch("apps.domains.lectures.services.schedules.lock_attendance_parent_rows",
                   side_effect=withdraw_before_lock):
            response = self.schedules("post", payload, target)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["schedules"][0]["enrollment_ids"], [])
        self.assertEqual(response.data["schedules"][1]["enrollment_ids"], [self.enrollments[1].pk])
        self.assertFalse(SessionEnrollment.objects.filter(session=target, enrollment=withdrawn).exists())
        self.assertFalse(Attendance.objects.filter(session=target, enrollment=withdrawn).exists())

    def test_cross_tenant_denied_and_legacy_date_unchanged(self):
        foreign_tenant = Tenant.objects.create(code="other-schedule", name="다른 학원")
        foreign_lecture = Lecture.objects.create(tenant=foreign_tenant, title="외부", name="외부")
        foreign = Session.objects.create(lecture=foreign_lecture, order=1, title="외부")
        self.assertEqual(self.schedules(session=foreign).status_code, 404)
        self.assertEqual(self.schedules("post", {"version": schedule_state(self.session)["version"], "source_session": foreign.pk}).status_code, 400)
        session = Session.objects.annotate(**student_schedule_annotations(tenant=self.tenant, student=self.students[0])).get(pk=self.session.pk)
        self.assertEqual(session.effective_date, date(2026, 4, 8))
        self.assertFalse(session.schedule_configured)

    def test_version_is_bound_to_the_lesson_and_its_reference_date(self):
        first = schedule_state(self.session)["version"]
        target = Session.objects.create(lecture=self.lecture, order=2, title="다음 차시", date=self.session.date)
        for enrollment in self.enrollments:
            SessionEnrollment.objects.create(tenant=self.tenant, session=target, enrollment=enrollment)
        response = self.schedules("put", {"version": first, "schedules": []}, target)
        self.assertEqual(response.status_code, 409)
        Session.objects.filter(pk=self.session.pk).update(date=date(2026, 4, 10))
        self.assertEqual(self.schedules("put", {"version": first, "schedules": []}).status_code, 409)

    def test_explicit_teaching_date_remains_visible_after_nominal_lecture_end(self):
        state = self.configure()
        state["schedules"][1]["date"] = "2026-05-01"
        self.assertEqual(self.schedules("put", state).status_code, 200)
        student = self.students[1]
        self.assertTrue(today_lecture_sessions_for_dashboard(tenant=self.tenant, student=student, today=date(2026, 5, 1)).exists())
        with patch("apps.support.student_app.session_dependencies.timezone.localdate", return_value=date(2026, 4, 1)):
            rows = get_student_lecture_sessions(session_ids=[self.session.pk], tenant=self.tenant, student=student, hidden_before=None, hidden_session_ids=set())
        self.assertEqual(rows[0].effective_date, date(2026, 5, 1))
        self.lecture.is_active = False
        self.lecture.save(update_fields=["is_active"])
        self.assertFalse(today_lecture_sessions_for_dashboard(tenant=self.tenant, student=student, today=date(2026, 5, 1)).exists())


class TestSessionScheduleConcurrencyPostgres(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        if connection.vendor != "postgresql":
            raise unittest.SkipTest("Actual schedule write locks require PostgreSQL")
        super().setUpClass()

    def test_work_roster_two_editors_only_one_fills_the_same_unset_mark(self):
        from concurrent.futures import ThreadPoolExecutor
        from rest_framework.test import APIRequestFactory

        tenant = Tenant.objects.create(code="work-concurrent", name="동시 출결")
        teacher = User.objects.create_user(username="unset-teacher", tenant=tenant, is_staff=True)
        TenantMembership.ensure_active(tenant=tenant, user=teacher, role="teacher")
        lecture = Lecture.objects.create(tenant=tenant, title="강의", name="강의")
        session = Session.objects.create(lecture=lecture, order=1, title="차시")
        student = Student.objects.create(
            tenant=tenant, user=User.objects.create_user(username="unset-student", tenant=tenant),
            name="학생", ps_number="UNSET", omr_code="88882222",
        )
        enrollment = Enrollment.objects.create(tenant=tenant, student=student, lecture=lecture)
        mark = Attendance.objects.create(tenant=tenant, enrollment=enrollment, session=session, status="UNSET")
        path = f"/api/v1/lectures/attendance/{mark.pk}/"
        url = f"{path}?work_unset=1&work_session={session.pk}&work_enrollment={enrollment.pk}"
        match = resolve(path)
        barrier = threading.Barrier(2, timeout=10)

        def save(status):
            close_old_connections()
            try:
                req = APIRequestFactory().patch(url, {"status": status}, format="json")
                req.tenant = tenant
                force_authenticate(req, user=teacher)
                barrier.wait()
                response = match.func(req, **match.kwargs)
                return response.status_code, status
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = dict(pool.map(save, ("PRESENT", "LATE")))
        self.assertEqual(set(outcomes), {200, 409})
        mark.refresh_from_db()
        self.assertEqual(mark.status, outcomes[200])

    def test_only_one_editor_can_save_the_same_version(self):
        tenant = Tenant.objects.create(code="schedule-concurrency", name="동시 수정")
        lecture = Lecture.objects.create(tenant=tenant, title="강의", name="강의")
        session = Session.objects.create(lecture=lecture, order=1, title="차시")
        version = schedule_state(session)["version"]
        barrier = threading.Barrier(2, timeout=10)
        saved, errors = [], []

        def edit(label):
            close_old_connections()
            try:
                barrier.wait()
                saved.append(save_schedules(session=session, actor_id=None, data={
                    "version": version,
                    "schedules": [{"label": label, "date": "2026-04-08", "enrollment_ids": []}],
                }))
            except BaseException as error:
                errors.append(error)
            finally:
                close_old_connections()

        threads = [threading.Thread(target=edit, args=(label,)) for label in ("수요일", "목요일")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertFalse(any(thread.is_alive() for thread in threads), "schedule save deadlock")
        self.assertEqual(len(saved), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ScheduleConflict)
        self.assertEqual(schedule_state(session), saved[0])
        self.assertEqual(SessionScheduleChange.objects.filter(session=session).count(), 1)

    def test_copy_waits_for_lifecycle_parents_before_locking_target_session(self):
        tenant = Tenant.objects.create(code="schedule-copy-lock", name="복사 잠금")
        lecture = Lecture.objects.create(tenant=tenant, title="강의", name="강의")
        source = Session.objects.create(lecture=lecture, order=1, title="이전 차시", date=date(2026, 4, 8))
        target = Session.objects.create(lecture=lecture, order=2, title="다음 차시", date=date(2026, 4, 15))
        user = User.objects.create_user(tenant=tenant, username="copy-lock-student")
        student = Student.objects.create(tenant=tenant, user=user, name="학생", ps_number="COPY", omr_code="12345678", parent_phone="01000000000")
        enrollment = Enrollment.objects.create(tenant=tenant, lecture=lecture, student=student)
        SessionEnrollment.objects.create(tenant=tenant, session=source, enrollment=enrollment)
        save_schedules(session=source, actor_id=None, data={"version": schedule_state(source)["version"], "schedules": [
            {"label": "수요일", "date": "2026-04-08", "enrollment_ids": [enrollment.pk]},
        ]})
        version = schedule_state(target)["version"]
        attempting = threading.Event()
        results, errors = [], []

        def lock_parents(**kwargs):
            attempting.set()
            return lock_attendance_parent_rows(**kwargs)

        def copy():
            close_old_connections()
            try:
                results.append(save_schedules(session=target, actor_id=None, source_session=source.pk, data={"version": version}))
            except BaseException as error:
                errors.append(error)
            finally:
                close_old_connections()

        thread = threading.Thread(target=copy)
        with patch("apps.domains.lectures.services.schedules.lock_attendance_parent_rows", side_effect=lock_parents):
            try:
                with transaction.atomic():
                    Student.objects.select_for_update().get(pk=student.pk)
                    thread.start()
                    self.assertTrue(attempting.wait(timeout=10))
                    Session.objects.select_for_update(nowait=True).get(pk=target.pk)
            finally:
                thread.join(timeout=20)
        self.assertFalse(thread.is_alive(), "copy lock order deadlock")
        self.assertEqual(errors, [])
        self.assertEqual(results[0]["schedules"][0]["enrollment_ids"], [enrollment.pk])

    def test_copy_holds_source_lock_until_labels_and_memberships_are_read(self):
        tenant = Tenant.objects.create(code="schedule-source-lock", name="원본 잠금")
        lecture = Lecture.objects.create(tenant=tenant, title="강의", name="강의")
        source = Session.objects.create(lecture=lecture, order=1, title="원본", date=date(2026, 4, 8))
        target = Session.objects.create(lecture=lecture, order=2, title="다음", date=date(2026, 4, 15))
        user = User.objects.create_user(tenant=tenant, username="source-lock-student")
        student = Student.objects.create(tenant=tenant, user=user, name="학생", ps_number="SOURCE", omr_code="12345678", parent_phone="01000000000")
        enrollment = Enrollment.objects.create(tenant=tenant, lecture=lecture, student=student)
        SessionEnrollment.objects.create(tenant=tenant, session=source, enrollment=enrollment)
        save_schedules(session=source, actor_id=None, data={"version": schedule_state(source)["version"], "schedules": [
            {"label": "수요일", "date": "2026-04-08", "enrollment_ids": [enrollment.pk]},
        ]})
        version = schedule_state(target)["version"]
        reading, proceed = threading.Event(), threading.Event()
        saved, errors = [], []
        original_filter = SessionScheduleMembership.objects.filter

        def source_memberships(*args, **kwargs):
            if getattr(kwargs.get("schedule__session"), "pk", None) == source.pk:
                reading.set()
                if not proceed.wait(timeout=10):
                    raise AssertionError("source snapshot was not resumed")
            return original_filter(*args, **kwargs)

        def copy():
            close_old_connections()
            try:
                saved.append(save_schedules(session=target, actor_id=None, source_session=source.pk, data={"version": version}))
            except BaseException as error:
                errors.append(error)
            finally:
                close_old_connections()

        thread = threading.Thread(target=copy)
        with patch.object(SessionScheduleMembership.objects, "filter", side_effect=source_memberships):
            try:
                thread.start()
                self.assertTrue(reading.wait(timeout=10))
                with self.assertRaises(OperationalError), transaction.atomic():
                    Session.objects.select_for_update(nowait=True).get(pk=source.pk)
            finally:
                proceed.set()
                thread.join(timeout=20)
        self.assertFalse(thread.is_alive(), "source copy lock deadlock")
        self.assertEqual(errors, [])
        self.assertEqual(saved[0]["schedules"][0]["enrollment_ids"], [enrollment.pk])
