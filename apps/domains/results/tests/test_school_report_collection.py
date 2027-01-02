from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.results.models import StudentReportedScore


User = get_user_model()
TERM = {"academic_year": 2026, "semester": 1, "exam_round": "first"}
MOCK = {"academic_year": 2026, "source": "national_mock", "exam_month": 3}
MATH = {"subject": "수학", "score": "89.25", "max_score": 100}
KOREAN = {"subject": "국어", "score": 95, "max_score": 100}


class SchoolReportCollectionTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.tenant = Tenant.objects.create(code="qa-school-reports", name="학교 성적 QA")
        self.other = Tenant.objects.create(code="qa-other-reports", name="다른 학원 QA")
        self.teacher = self.user(self.tenant, "teacher", "teacher")
        self.outside_teacher = self.user(self.other, "outside-teacher", "teacher")
        self.student = self.make_student(self.tenant, "own", "가학생")
        self.second = self.make_student(self.tenant, "second", "나학생")
        self.disabled = self.make_student(self.tenant, "disabled", "다학생")
        self.disabled.user.is_active = False
        self.disabled.user.save(update_fields=["is_active"])
        self.outside = self.make_student(self.other, "outside", "외부학생")

    def user(self, tenant, key, role):
        user = User.objects.create_user(username=f"qa-school-{key}", tenant=tenant)
        TenantMembership.ensure_active(tenant=tenant, user=user, role=role)
        return user

    def make_student(self, tenant, key, name):
        student = apps.get_model("students", "Student").objects.create(
            tenant=tenant, user=self.user(tenant, key, "student"), name=name,
            ps_number=f"QA{key}", omr_code={"own": "11111111", "second": "22222222",
                                            "disabled": "33333333", "outside": "44444444"}[key],
            school_type="HIGH", high_school="가고", grade=2, phone="01000001234",
        )
        return student

    def call(self, route, user, *, method="get", query=None, body=None, kwargs=None, tenant=None, support=False):
        path = reverse(route, kwargs=kwargs)
        path_with_query = f"{path}?{urlencode(query, doseq=True)}" if query else path
        request = getattr(self.factory, method)(path_with_query, body, format="json")
        request.tenant = tenant or self.tenant
        if support:
            request.student_support_session = object()
        force_authenticate(request, user=user)
        matched = resolve(path)
        return matched.func(request, **matched.kwargs)

    def get_own(self, student=None, query=None):
        return self.call("school-report-me", (student or self.student).user, query=query or TERM)

    def put(self, subjects, query=None):
        return self.call(
            "school-report-me", self.student.user, method="put", query=query or TERM, body={"subjects": subjects},
        )

    def staff_detail(self, student=None, query=None):
        return self.call(
            "school-report-detail", self.teacher, query=query or TERM,
            kwargs={"student_id": (student or self.student).id},
        )

    def request_scores(self, *students, user=None, term=None):
        return self.call(
            "school-report-requests", user or self.teacher, method="post",
            body={**(term or TERM), "student_ids": [student.id for student in students]},
        )

    def evidence_score(self, *, term=TERM, subject="수학", score=80, status="verified", **metrics):
        evidence = apps.get_model("inventory", "InventoryFile").objects.create(
            tenant=self.tenant, scope="student", student_ps=self.student.ps_number,
            display_name="성적표.jpg", original_name="score.jpg",
            r2_key=f"tenants/{self.tenant.pk}/students/{self.student.ps_number}/inventory/score-{uuid4()}.jpg",
            content_type="image/jpeg",
        )
        return StudentReportedScore.objects.create(
            tenant=self.tenant, student=self.student, submitted_by=self.student.user,
            evidence_file=evidence, subject=subject, score=score, max_score=100, status=status,
            **{"source": "school_exam", **term, **metrics},
        )

    def test_level_change_never_selects_a_student_by_an_older_school_or_class(self):
        student = self.student
        student.school_type, student.high_school, student.high_school_class = "MIDDLE", "이전고", "구반"
        student.save(update_fields=["school_type", "high_school", "high_school_class"])

        def roster(**filters):
            return self.call("school-report-roster", self.teacher, query={**TERM, **filters}).data

        self.assertEqual(self.get_own().data["school"], "")
        for filters in (dict(search="이전고"), dict(school="이전고"), dict(school_class="구반")):
            self.assertEqual(roster(**filters)["results"], [])
        student.middle_school = "현재중"
        student.save(update_fields=["middle_school"])
        self.assertEqual(self.get_own().data["school"], "현재중")
        entry, = roster(search="현재중")["results"]
        self.assertEqual((entry["school"], entry["school_class"]), ("현재중", ""))

    def test_student_save_reload_staff_detail_and_legacy_evidence_preserved(self):
        legacy = self.evidence_score()
        saved = self.put([{**MATH, "grade_rank": 3, "grade_scale": "five"}, KOREAN])
        self.assertEqual(saved.status_code, 200, saved.data)
        first = saved.data["direct_scores"][0]
        self.assertEqual(first["score"], 89.25)
        self.assertEqual(first["status"], "pending")
        self.assertTrue(first["direct_entry"])
        self.assertEqual(self.get_own().data, saved.data)
        self.assertEqual(self.staff_detail().data, saved.data)
        self.assertEqual(saved.data["school"], "가고")
        self.assertEqual(saved.data["grade"], 2)
        self.assertEqual(self.get_own(query={**TERM, "semester": 2}).data["status"], "missing")

        updated = self.put([{**MATH, "score": 90}])
        row = updated.data["direct_scores"][0]
        self.assertEqual((row["id"], row["score"], row["grade_rank"]), (first["id"], 90, 3))
        self.assertEqual(len(updated.data["scores"]), 1)
        self.assertEqual(self.put([{**MATH, "score": 90}]).data, updated.data)
        self.assertEqual(
            StudentReportedScore.objects.filter(direct_entry=True, status="self_removed").count(), 1,
        )
        legacy.refresh_from_db()
        self.assertEqual((legacy.status, legacy.score), ("verified", 80))
        self.assertIsNotNone(legacy.evidence_file_id)
        self.assertEqual(
            self.call(
                "admin-student-reported-score-review", self.teacher, method="patch", body={"action": "verify"},
                kwargs={"score_id": first["id"]},
            ).status_code,
            409,
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            StudentReportedScore.objects.filter(pk=first["id"]).update(status="verified")

    def test_invalid_entries_rollback_and_never_use_target_override(self):
        self.assertEqual(self.put([MATH]).status_code, 200)
        for invalid in ([{**MATH, "score": 91}, {**KOREAN, "score": 120}], [MATH, MATH], [], [{**MATH, "score": "1.005"}]):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.put(invalid).status_code, 400)
        self.assertEqual(self.get_own().data["scores"][0]["score"], 89.25)
        self.assertEqual(self.call(
            "school-report-me", self.student.user, method="put", query=TERM, body={"subjects": [KOREAN]},
            support=True,
        ).status_code, 403)
        self.assertEqual(self.get_own().data["scores"][0]["subject"], "수학")
        self.assertEqual(self.put([MATH], query={**TERM, "exam_round": "performance"}).status_code, 400)
        self.assertEqual(self.get_own(self.outside).status_code, 403)
        self.assertEqual(self.staff_detail(self.outside).status_code, 404)
        self.assertEqual(self.get_own(self.disabled).status_code, 403)
        self.assertEqual(
            self.call("school-report-roster", self.student.user, query=TERM).status_code, 403,
        )
        self.assertEqual(
            self.call("school-report-roster", self.outside_teacher, query=TERM).status_code, 403,
        )

    def test_roster_status_count_search_lecture_and_recipients(self):
        self.evidence_score()
        lecture = apps.get_model("lectures", "Lecture").objects.create(
            tenant=self.tenant, title="QA 강의", name="QA 강의", subject="수학",
        )
        apps.get_model("enrollment", "Enrollment").objects.create(
            tenant=self.tenant, lecture=lecture, student=self.student, status="ACTIVE",
        )
        result = self.call("school-report-roster", self.teacher, query={**TERM, "status": "missing", "page_size": 1})
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data["count"], 2)
        self.assertEqual(
            [result.data[key] for key in ("total_count", "submitted_count", "missing_count")], [3, 1, 2],
        )
        self.assertEqual(result.data["results"][0]["student_id"], self.second.id)
        self.assertTrue(result.data["results"][0]["can_request"])
        search = self.call("school-report-roster", self.teacher, query={**TERM, "search": "다학생"})
        self.assertEqual(search.data["count"], 1)
        self.assertFalse(search.data["results"][0]["can_request"])
        filtered = self.call(
            "school-report-roster", self.teacher, query={**TERM, "lecture_id": lecture.id},
        )
        self.assertEqual(
            [filtered.data[key] for key in ("total_count", "submitted_count", "missing_count")], [1, 1, 0],
        )
        self.assertEqual(filtered.data["results"][0]["score_count"], 1)

    def test_manual_inbox_request_is_missing_only_idempotent_and_never_enqueued(self):
        self.evidence_score()
        with patch("apps.domains.messaging.services.queue_service.enqueue_alimtalk") as enqueue:
            rejected = self.request_scores(self.second, self.outside)
            self.assertEqual(rejected.status_code, 400)
            self.assertEqual(self.request_scores(self.second, user=self.student.user).status_code, 403)
            created = self.request_scores(self.student, self.second, self.second, self.disabled)
            self.assertEqual(created.status_code, 200, created.data)
            self.assertEqual(created.data, {"requested": 1, "skipped": 2})
            self.assertEqual(self.request_scores(self.second).data, {"requested": 0, "skipped": 1})
            enqueue.assert_not_called()
        notification = apps.get_model("community", "CommunityNotification").objects.get()
        self.assertEqual(notification.recipient_id, self.second.user_id)
        self.assertEqual(notification.payload, TERM)
        self.assertEqual(self.get_own(self.second).data["requested_at"], notification.created_at.isoformat())
        self.assertEqual(self.staff_detail(self.second).data["requested_at"], notification.created_at.isoformat())
        self.assertIsNone(self.get_own(self.second, query={**TERM, "exam_round": "second"}).data["requested_at"])
        inbox = self.call(
            "community-notification-list", self.second.user, query={"kind": "school_report_request"},
        )
        self.assertEqual(inbox.data["count"], 1)
        self.assertEqual(inbox.data["results"][0]["payload"], TERM)
        first_inbox = self.call(
            "community-notification-list", self.student.user, query={"kind": "school_report_request"},
        )
        self.assertEqual(first_inbox.data["count"], 0)
        self.assertEqual(self.call(
            "community-notification-list", self.second.user, query={"kind": "wrong"},
        ).status_code, 400)

    def test_verified_first_newer_difference_and_periods_exclude_inactive_rows(self):
        self.put([MATH])
        verified = self.evidence_score()
        first = self.staff_detail().data
        self.assertEqual(first["scores"][0]["id"], verified.id)
        self.assertEqual(first["newer_scores"], [])
        changed = self.put([{**MATH, "score": 96}]).data
        self.assertEqual(changed["scores"][0]["id"], verified.id)
        self.assertEqual(changed["newer_scores"][0]["verified_score_id"], verified.id)
        self.assertTrue(changed["newer_scores"][0]["direct_entry"])
        self.assertEqual(changed["newer_scores"][0]["score"], 96)
        self.assertEqual(changed, self.get_own().data)
        self.assertEqual(changed, self.staff_detail().data)
        # The latest differing input is no longer a conflict when corrected to match.
        self.assertEqual(self.put([{**MATH, "score": 80}]).data["newer_scores"], [])
        self.evidence_score(term={**TERM, "semester": 2}, status="voided")
        self.evidence_score(term={**TERM, "exam_round": "performance"})
        self.evidence_score(term={**MOCK, "exam_month": 4}, status="rejected")
        bad = self.evidence_score(term={**MOCK, "exam_month": 5})
        bad.evidence_file.student_ps = self.second.ps_number
        bad.evidence_file.save(update_fields=["student_ps"])
        previous = {**TERM, "academic_year": 2025}
        self.put([KOREAN], query=previous)
        self.evidence_score(term=MOCK)
        self.evidence_score(term=MOCK, subject="한국사")
        self.assertEqual(self.staff_detail().data["available_periods"], [TERM, MOCK, previous])
        self.assertEqual(self.staff_detail(self.second).data["available_periods"], [])

    def test_mock_source_month_no_direct_input_or_alimtalk(self):
        kice = {**MOCK, "source": "kice_mock"}
        verified = self.evidence_score(term=MOCK, subject="English", standard_score=115, percentile=86)
        self.evidence_score(term=MOCK, subject="ENGLISH", status="pending", standard_score=114, percentile=85)
        newer = self.evidence_score(term=MOCK, subject="english", status="pending", standard_score=120, percentile=90)
        detail = self.staff_detail(query=MOCK)
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data, self.get_own(query=MOCK).data)
        self.assertNotIn("semester", detail.data)
        self.assertEqual(detail.data["source"], MOCK["source"])
        self.assertEqual(detail.data["direct_scores"], [])
        self.assertEqual([row["id"] for row in detail.data["scores"]], [verified.id])
        self.assertEqual([(row["id"], row["verified_score_id"]) for row in detail.data["newer_scores"]],
                         [(newer.id, verified.id)])
        self.assertEqual(self.get_own(query=kice).data["status"], "missing")
        for alternate in (kice, {**MOCK, "exam_month": 4}, {**MOCK, "academic_year": 2027}):
            self.assertEqual(self.staff_detail(query=alternate).data["scores"], [])
        with patch("apps.domains.results.views.school_report_views.school_report_alimtalk_available") as available:
            roster = self.call("school-report-roster", self.teacher, query=MOCK)
            available.assert_not_called()
        self.assertEqual(roster.data["submitted_count"], 1)
        self.assertEqual(roster.data["results"][0]["score_count"], 1)
        self.assertFalse(roster.data["alimtalk_available"])
        self.assertFalse(any(row["can_request_alimtalk"] for row in roster.data["results"]))
        self.assertEqual(self.put([MATH], query=MOCK).status_code, 400)
        self.assertEqual(self.staff_detail(self.outside, query=MOCK).status_code, 404)
        for invalid in (
            {**MOCK, "source": "other"}, {**MOCK, "exam_month": 13}, {**MOCK, "exam_month": 0},
            {**MOCK, "exam_round": "first"}, {**MOCK, "semester": 1}, {**TERM, "exam_month": 4},
            {"academic_year": 2026, "source": "kice_mock"}, {"academic_year": 2026},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.get_own(query=invalid).status_code, 400)
                self.assertEqual(self.request_scores(self.second, term=invalid).status_code, 400)

    def test_reminders_repeat_safely_outstanding_survives_read_until_submission(self):
        def outstanding():
            response = self.call("school-report-outstanding", self.student.user)
            self.assertEqual(response.status_code, 200, response.data)
            return response.data["results"]

        notification = apps.get_model("community", "CommunityNotification")
        reminder = {**TERM, "reminder_key": str(uuid4())}
        self.assertEqual(self.request_scores(self.student, term=reminder).data, {"requested": 0, "skipped": 1})
        self.assertEqual(self.request_scores(self.student).data["requested"], 1)
        self.assertEqual(self.request_scores(self.student, term=MOCK).data["requested"], 1)
        self.assertEqual(outstanding(), [MOCK, TERM])
        self.assertEqual(self.request_scores(self.student, self.second, term=reminder).data,
                         {"requested": 1, "skipped": 1})
        self.assertEqual(self.request_scores(self.student, term=reminder).data["requested"], 0)
        self.assertEqual(self.request_scores(self.student).data["requested"], 0)
        self.assertEqual(notification.objects.count(), 3)
        latest = notification.objects.order_by("-id").first()
        self.assertEqual(latest.payload, reminder)
        self.assertEqual(self.staff_detail().data["requested_at"], latest.created_at.isoformat())
        notification.objects.update(read_at=timezone.now())
        self.assertEqual(outstanding(), [TERM, MOCK])
        self.assertEqual(self.call("school-report-outstanding", self.second.user).data["results"], [])
        self.assertEqual(self.call("school-report-outstanding", self.teacher).status_code, 403)
        self.assertEqual(self.call("school-report-outstanding", self.outside.user).status_code, 403)
        self.assertEqual(self.request_scores(self.student, term={**TERM, "reminder_key": "bad"}).status_code, 400)
        self.assertEqual(self.put([MATH]).status_code, 200)
        self.assertEqual(outstanding(), [MOCK])
        self.assertEqual(self.request_scores(self.student, term={**TERM, "reminder_key": str(uuid4())}).data,
                         {"requested": 0, "skipped": 1})
        pending = self.evidence_score(term=MOCK, status="pending")
        self.assertEqual(outstanding(), [])
        pending.status = "rejected"
        pending.save(update_fields=["status"])
        self.assertEqual(outstanding(), [MOCK])

    def test_outstanding_all_years_ignores_invalid_and_unrelated_requests(self):
        notification = apps.get_model("community", "CommunityNotification")
        kind = notification.KIND_SCHOOL_REPORT_REQUEST
        periods = [{**MOCK, "academic_year": year, "exam_month": month}
                   for year in range(2016, 2026) for month in range(1, 13)]
        notification.objects.bulk_create([
            notification(tenant=self.tenant, recipient=self.student.user, kind=kind, payload=period)
            for period in [*periods, *periods[-3:], {"academic_year": 2026}, {**MOCK, "exam_month": 13}]
        ])
        notification.objects.create(tenant=self.other, recipient=self.student.user, kind=kind, payload=TERM)
        response = self.call("school-report-outstanding", self.student.user)
        self.assertEqual(response.data["results"], list(reversed(periods)))

    def test_upgrade_score_only_to_evidence_and_recover_after_review(self):
        required = {**TERM, "require_evidence": True}

        def outstanding():
            return self.call("school-report-outstanding", self.student.user).data["results"]

        def roster(query):
            data = self.call("school-report-roster", self.teacher, query=query).data
            self.assertEqual(data["total_count"], data["submitted_count"] + data["missing_count"])
            self.assertEqual(data["missing_count"], (
                len(data["eligible_ids"]) + len(data["remindable_ids"]) + data["unavailable_count"]
            ))
            return data

        self.assertEqual(self.request_scores(self.student).data["requested"], 1)
        direct = self.put([MATH]).data["direct_scores"]
        self.assertEqual(outstanding(), [])
        self.assertEqual(roster(TERM)["submitted_count"], 1)
        before = roster(required)
        self.assertFalse(before["alimtalk_available"])
        self.assertEqual(before["submitted_count"], 0)
        self.assertEqual(before["score_only_count"], 1)
        self.assertEqual(before["evidence_missing_count"], 3)
        self.assertEqual(before["eligible_ids"], [self.student.id, self.second.id])
        self.assertTrue(before["results"][0]["can_request"])
        self.assertFalse(before["results"][0]["require_evidence"])
        self.assertEqual(self.request_scores(self.student, self.outside, term=required).status_code, 400)
        self.assertEqual(self.request_scores(self.student, term={**TERM, "require_evidence": "bad"}).status_code, 400)
        self.assertEqual(self.request_scores(self.student, term={**required, "reminder_key": str(uuid4())}).data,
                         {"requested": 0, "skipped": 1})
        self.assertEqual(self.request_scores(self.student, self.disabled, term=required).data,
                         {"requested": 1, "skipped": 1})
        self.assertEqual(self.request_scores(self.student, term=required).data["requested"], 0)
        self.assertEqual(self.request_scores(self.student).data["requested"], 0)
        ordinary_reminder = {**TERM, "reminder_key": str(uuid4())}
        self.assertEqual(self.request_scores(self.student, term=ordinary_reminder).data["requested"], 1)
        self.assertEqual(self.request_scores(self.student, term=ordinary_reminder).data["requested"], 0)
        self.assertEqual(self.request_scores(self.student, term={**ordinary_reminder, **required}).data["requested"], 0)
        notification = apps.get_model("community", "CommunityNotification")
        self.assertEqual(notification.objects.order_by("-id").first().payload, {**ordinary_reminder, **required})
        notification.objects.update(read_at=timezone.now())
        self.assertEqual(outstanding(), [required])
        for query in (TERM, required):
            current = roster(query)
            self.assertEqual(current["remindable_ids"], [self.student.id])
            self.assertTrue(current["results"][0]["can_remind"])
            self.assertEqual(current["submitted_count"], 0)
        saved = self.put([MATH]).data
        self.assertTrue(saved["require_evidence"])
        self.assertEqual(saved["status"], "missing")
        self.assertEqual(saved["direct_scores"], direct)
        self.assertEqual(saved, self.staff_detail().data)
        self.assertEqual(outstanding(), [required])

        row = self.evidence_score(status="pending", subject_rank=10, school_rank=73)
        self.assertEqual(outstanding(), [])
        uploaded = roster(required)
        self.assertEqual(uploaded["submitted_count"], 1)
        self.assertEqual(uploaded["evidence_count"], 1)
        self.assertEqual(uploaded["score_only_count"], 0)
        self.assertTrue(uploaded["results"][0]["has_evidence"])
        self.assertEqual(self.get_own().data["scores"][0]["subject_rank"], 10)
        self.assertEqual(self.get_own().data["direct_scores"], direct)
        self.assertEqual(self.request_scores(
            self.student, term={**required, "reminder_key": str(uuid4())},
        ).data["requested"], 0)
        for action in ("verify", "void"):
            review = self.call(
                "admin-student-reported-score-review", self.teacher, method="patch",
                body={"action": action, "review_note": "정정 필요"}, kwargs={"score_id": row.pk},
            )
            self.assertEqual(review.status_code, 200, review.data)
            self.assertEqual(review.data["school_rank"], 73)
            self.assertEqual(outstanding(), [] if action == "verify" else [required])
        self.assertFalse(roster(TERM)["results"][0]["has_evidence"])
        self.assertEqual(self.get_own().data["direct_scores"], direct)
        reminder = {**required, "reminder_key": str(uuid4())}
        for expected in (1, 0):
            self.assertEqual(self.request_scores(self.student, term=reminder).data["requested"], expected)

    def test_roster_page_lists_each_active_file_once_in_constant_queries(self):
        from apps.support.results.school_reports import SchoolReportTerm, roster_entries, roster_page, roster_query

        verified = self.evidence_score(subject_rank=8, school_rank=30)
        pending = self.evidence_score(status="pending", subject_rank=7, school_rank=30)
        StudentReportedScore.objects.create(
            tenant=self.tenant, student=self.student, submitted_by=self.student.user,
            evidence_file=verified.evidence_file, subject="영어", source="school_exam",
            score=90, max_score=100, status="pending", **TERM,
        )
        self.evidence_score(status="rejected")
        self.evidence_score(status="voided")
        self.evidence_score(term=MOCK)
        for changes in (
            {"tenant": self.other}, {"student_ps": self.second.ps_number}, {"scope": "admin"},
            {"r2_key": f"tenants/{self.other.pk}/students/unrelated/inventory/wrong.jpg"},
        ):
            wrong = self.evidence_score()
            type(wrong.evidence_file).objects.filter(pk=wrong.evidence_file_id).update(**changes)
        term = SchoolReportTerm.from_values(TERM)
        roster, _ = roster_query(self.tenant, term, {})
        page = list(roster_page(self.tenant, term, roster))
        with self.assertNumQueries(1):
            entries = roster_entries(self.tenant, term, page)
        files = entries[0]["evidence_files"]
        self.assertCountEqual([file["id"] for file in files], [verified.evidence_file_id, pending.evidence_file_id])
        self.assertEqual({file["status"] for file in files}, {"pending"})
        self.assertEqual(entries[1]["evidence_files"], [])
        detail = self.staff_detail().data
        self.assertEqual(detail["evidence_files"], files)
        self.assertEqual(detail["newer_scores"][0]["subject_rank"], 7)
        second_page = self.call("school-report-roster", self.teacher, query={**TERM, "page": 2, "page_size": 1})
        self.assertEqual(second_page.data["results"][0]["evidence_files"], [])

    def test_roster_composable_filters_missing_fields_and_whole_selection(self):
        self.student.high_school_class = "1반"
        self.student.save(update_fields=["high_school_class"])
        self.second.high_school_class = "2반"
        self.second.high_school = "나고"
        self.second.grade = 3
        self.second.save(update_fields=["high_school_class", "high_school", "grade"])
        self.disabled.grade = self.disabled.high_school = None
        self.disabled.save(update_fields=["grade", "high_school"])
        lecture_model = apps.get_model("lectures", "Lecture")
        enrollment = apps.get_model("enrollment", "Enrollment")
        tag_model = apps.get_model("students", "Tag")
        tags, lectures = [], []
        for row in (self.student, self.second, self.outside):
            lecture = lecture_model.objects.create(tenant=row.tenant, title=row.name, name=row.name, subject="수학")
            enrollment.objects.create(tenant=row.tenant, lecture=lecture, student=row, status="ACTIVE")
            lectures.append(lecture.id)
            tag = tag_model.objects.create(tenant=row.tenant, name=row.name)
            row.tags.add(tag)
            tags.append(tag.id)

        def roster(**filters):
            return self.call("school-report-roster", self.teacher, query={**TERM, "page_size": 1, **filters})

        both = {
            "school": ["가고", "나고"], "grade": [2, 3], "school_class": ["1반", "2반"],
            "lecture_id": lectures[:2], "tag_id": tags[:2],
        }
        first = roster(**both)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data["total_count"], 2)
        self.assertEqual(first.data["eligible_ids"], [self.student.id, self.second.id])
        self.assertEqual(len(first.data["results"]), 1)
        self.assertEqual(first.data["results"][0]["school_class"], "1반")
        options = first.data["filter_options"]
        self.assertEqual(options["schools"], ["", "가고", "나고"])
        self.assertEqual(options["grades"], [0, 2, 3])
        self.assertEqual(options["classes"], ["", "1반", "2반"])
        self.assertEqual([tag["id"] for tag in options["tags"]], tags[:2])
        self.assertEqual([lecture["id"] for lecture in options["lectures"]], lectures[:2])
        self.assertEqual(roster(grade=2, school="나고").data["count"], 0)
        self.assertEqual(roster(tag_id=tags[0], lecture_id=lectures[1]).data["count"], 0)
        self.assertEqual(roster(school_class="1반").data["eligible_ids"], [self.student.id])
        self.assertEqual(roster(school="", school_class="", grade=0).data["unavailable_count"], 1)
        self.assertEqual(roster(lecture_id=lectures).status_code, 404)
        self.assertEqual(roster(tag_id=tags).status_code, 404)
        self.assertEqual(self.request_scores(self.second).data["requested"], 1)
        filtered = roster(**both, search="나고").data
        self.assertEqual(filtered["missing_count"], 2)
        self.assertEqual(filtered["already_requested_count"], 1)
        self.assertEqual(filtered["eligible_ids"], [])
        self.assertEqual(filtered["remindable_ids"], [self.second.id])
        self.assertTrue(filtered["results"][0]["can_remind"])
        self.assertFalse(filtered["results"][0]["can_request"])
        self.assertEqual(roster(status="submitted").data["remindable_ids"], [])
        self.evidence_score()
        # A stale selection cannot reach a now-submitted or a previously requested student.
        self.assertEqual(self.request_scores(self.student, self.second).data, {"requested": 0, "skipped": 2})

    def test_legacy_insert_without_direct_column_is_visible_to_new_reader(self):
        legacy = self.evidence_score()
        with connection.cursor() as cursor:
            cursor.execute(
                """INSERT INTO results_student_reported_score (
                    tenant_id, student_id, submitted_by_id, evidence_file_id, source, academic_year,
                    semester, exam_round, exam_name, subject, score, max_score, status, review_note,
                    grade_scale, achievement_level, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                [
                    self.tenant.id, self.student.id, self.student.user_id, legacy.evidence_file_id,
                    "school_exam", 2026, 1, "first", "", "영어", 88, 100, "pending", "", "", "",
                    timezone.now(), timezone.now(),
                ],
            )
            cursor.execute(
                "SELECT subject, status FROM results_student_reported_score WHERE student_id = %s AND subject = %s",
                [self.student.id, "영어"],
            )
            self.assertEqual(cursor.fetchone(), ("영어", "pending"))
        result = self.staff_detail()
        self.assertEqual(result.status_code, 200)
        english = next(row for row in result.data["scores"] if row["subject"] == "영어")
        self.assertFalse(english["direct_entry"])
        self.assertEqual(english["evidence_file_id"], legacy.evidence_file_id)

    @override_settings(
        SOLAPI_KAKAO_PF_ID="TEST-PF", SOLAPI_API_KEY="test-key",
        SOLAPI_API_SECRET="test-secret", SOLAPI_SENDER="01000000000",
    )
    def test_explicit_grade_memo_preserves_student_term_channel_and_confirmation(self):
        self.tenant.domains.update_or_create(is_primary=True, defaults={"host": "school.example.test"})
        template = apps.get_model("messaging", "MessageTemplate").objects.create(
            tenant=self.tenant, name="QA request", solapi_status="APPROVED",
            solapi_template_id="QA-CARD", body="#{시험명} 성적표 제출 안내\n#{사이트링크}",
        )
        trigger = "school_report_request"
        apps.get_model("messaging", "AutoSendConfig").objects.create(
            tenant=self.tenant, trigger=trigger, template=template, enabled=False,
        )
        self.assertEqual(self.request_scores(self.student).data["requested"], 1)
        note = "기말고사까지 고생 많았어요.\n성적표 사진을 아래 링크로 제출해 주세요."

        def preview(text=note, *, kind="school_report_memo", target="student", student=None, reviewed=None):
            return self.call("manual-notification-preview", self.teacher, method="post", body={
                "trigger": trigger, "send_to": target,
                "context_source": {"type": kind, **TERM, "student_ids": [(student or self.student).pk],
                                   "teacher_memo": text, "reviewed_today_ids": reviewed or []},
            })

        with override_settings(OWNER_TENANT_ID=self.tenant.pk), patch(
            "apps.domains.messaging.scheduled.process_due_notifications"
        ) as dispatch:
            roster = self.call("school-report-roster", self.teacher, query={**TERM, "page_size": 1})
            self.assertTrue(roster.data["alimtalk_memo_available"])
            self.assertCountEqual(roster.data["alimtalk_eligible_ids"], [self.student.pk, self.second.pk])
            self.assertIn(self.student.pk, roster.data["remindable_ids"])
            self.assertEqual(preview(kind=trigger).status_code, 400)
            self.assertEqual(preview(target="parent").status_code, 400)
            self.assertEqual(preview(student=self.outside).status_code, 400)
            for invalid in (None, " ", "가" * 801, "#{학원명}", "https://other.example"):
                self.assertEqual(preview(invalid).status_code, 400)
            stale = preview(student=self.second)
            self.assertEqual(stale.status_code, 200, stale.data)
            self.second.phone = "01000000000"
            self.second.save(update_fields=["phone"])
            self.assertEqual(self.confirm_alimtalk(stale.data["preview_token"]).status_code, 409)
            self.assertEqual(self.call("school-report-roster", self.teacher, query=TERM).data["alimtalk_eligible_ids"],
                             [self.student.pk])
            valid = preview()
            self.assertEqual(valid.status_code, 200, valid.data)
            token = valid.data["preview_token"]
            shown = valid.data["recipients"][0]["full_message_body"]
            self.assertIn(note, shown)
            self.assertIn("2026학년도 1학기 중간고사", shown)
            self.assertIn("https://school.example.test/student/submit/school-report?" + urlencode(TERM), shown)
            with patch("apps.support.messaging.school_report_requests.memo_route", return_value=None):
                self.assertEqual(self.confirm_alimtalk(token).status_code, 409)
                self.assertEqual(preview().status_code, 400)
                self.assertEqual(self.preview_alimtalk().status_code, 200)
            dispatch.assert_not_called()
            competing = preview().data["preview_token"]
            result = self.confirm_alimtalk(token)
            self.assertEqual(result.status_code, 200, result.data)
            refreshed = self.call("school-report-roster", self.teacher, query=TERM)
            self.assertEqual(refreshed.data["alimtalk_requested_today_ids"], [self.student.pk])
            self.assertEqual(self.confirm_alimtalk(competing).status_code, 409)
            self.assertEqual(preview().status_code, 400)
            self.assertEqual(preview(reviewed=[self.student.pk]).status_code, 200)
            self.assertEqual(self.confirm_alimtalk(token).data, result.data)
            dispatch.assert_called_once()
            row = apps.get_model("messaging", "ScheduledNotification").objects.get(tenant=self.tenant, trigger=trigger)
            payload = row.payload
            self.assertEqual(row.origin_id, "2026:1:first")
            self.assertEqual(payload["event_type"], "school_report_memo")
            self.assertNotEqual(payload["template_id"], template.solapi_template_id)
            self.assertEqual(payload["target_type"], "student")
            variables = {row["key"]: row["value"] for row in payload["alimtalk_replacements"]}
            self.assertEqual(variables["선생님메모"], note)
            self.assertEqual(variables["사이트링크"], shown.splitlines()[-1])
            self.assertEqual(variables["차시명"], "2026학년도 1학기 중간고사")
            self.assertEqual(shown, payload["text"])

    def preview_alimtalk(self, *, user=None, students=None, send_to="student", context=None):
        return self.call(
            "manual-notification-preview", user or self.teacher, method="post",
            body={
                "trigger": "school_report_request", "send_to": send_to, "context": context,
                "context_source": {
                    "type": "school_report_request", **TERM,
                    "student_ids": [row.id for row in (students or [self.student])],
                },
            },
        )

    def confirm_alimtalk(self, token, *, user=None):
        return self.call(
            "manual-notification-confirm", user or self.teacher, method="post", body={"preview_token": token},
        )

    @override_settings(
        SOLAPI_KAKAO_PF_ID="TEST-PF", SOLAPI_API_KEY="test-key",
        SOLAPI_API_SECRET="test-secret", SOLAPI_SENDER="01000000000",
    )
    def test_kakao_exact_approval_and_manual_confirmation_without_external_dispatch(self):
        settings_context = override_settings(OWNER_TENANT_ID=self.tenant.id)
        with settings_context, patch("apps.domains.messaging.scheduled.process_due_notifications") as dispatch:
            self.tenant.domains.update_or_create(is_primary=True, defaults={"host": "school-qa.example.test"})
            result = self.call("school-report-roster", self.teacher, query=TERM)
            self.assertFalse(result.data["alimtalk_available"])
            self.assertEqual(self.preview_alimtalk().status_code, 409)
            template = apps.get_model("messaging", "MessageTemplate").objects.create(
                tenant=self.tenant, name="QA school submission", solapi_status="PENDING",
                solapi_template_id="QA-DEDICATED-SCHOOL-REPORT",
                body="#{학생이름}님, #{시험명} 학교 성적을 제출해 주세요. #{사이트링크}",
            )
            config = apps.get_model("messaging", "AutoSendConfig").objects.create(
                tenant=self.tenant, trigger="school_report_request", template=template, enabled=False,
            )
            self.assertEqual(self.preview_alimtalk().status_code, 409)
            template.solapi_status = "APPROVED"
            template.save(update_fields=["solapi_status"])
            owner = self.user(self.tenant, "owner", "owner")
            self.call(
                "messaging-auto-send", owner, method="patch",
                body={"configs": [{"trigger": "school_report_request", "enabled": True}]},
            )
            config.refresh_from_db()
            self.assertFalse(config.enabled)
            with override_settings(SOLAPI_SENDER=""):
                self.assertFalse(self.call("school-report-roster", self.teacher, query=TERM).data["alimtalk_available"])
                self.assertEqual(self.preview_alimtalk().status_code, 409)
            self.assertEqual(self.preview_alimtalk(send_to="parent").status_code, 400)
            self.assertEqual(self.preview_alimtalk(students=[self.outside]).status_code, 400)
            self.assertEqual(self.preview_alimtalk(context={"시험명": "잘못된 회차"}).status_code, 400)
            self.assertEqual(self.request_scores(self.student).data["requested"], 1)
            assistant = self.user(self.tenant, "assistant", "staff")
            roster = self.call("school-report-roster", assistant, query=TERM)
            self.assertTrue(roster.data["alimtalk_available"])
            self.assertFalse(roster.data["results"][0]["can_request"])
            self.assertTrue(roster.data["results"][0]["can_request_alimtalk"])
            preview = self.preview_alimtalk(user=assistant)
            self.assertEqual(preview.status_code, 200, preview.data)
            recipient = preview.data["recipients"][0]
            self.assertIn(
                "https://school-qa.example.test/student/submit/school-report?academic_year=2026&semester=1&exam_round=first",
                recipient["message_body"],
            )
            self.assertNotIn("phone_raw", recipient)
            self.assertNotIn("alimtalk_replacements", recipient)
            outboxes = apps.get_model("messaging", "ScheduledNotification").objects.filter(
                trigger="school_report_request",
            )
            self.assertEqual(outboxes.count(), 0)
            other_staff = self.user(self.tenant, "second-teacher", "teacher")
            self.assertEqual(self.confirm_alimtalk(preview.data["preview_token"], user=other_staff).status_code, 403)
            stale = self.preview_alimtalk(students=[self.second])
            self.assertEqual(stale.status_code, 200)
            self.call("school-report-me", self.second.user, method="put", query=TERM, body={"subjects": [MATH]})
            self.assertEqual(self.confirm_alimtalk(stale.data["preview_token"]).status_code, 409)
            template.solapi_status = "PENDING"
            template.save(update_fields=["solapi_status"])
            self.assertEqual(self.confirm_alimtalk(preview.data["preview_token"], user=assistant).status_code, 409)
            dispatch.assert_not_called()
            template.solapi_status = "APPROVED"
            template.save(update_fields=["solapi_status"])
            apps.get_model("messaging", "MessagingObserver").objects.create(
                tenant=self.tenant, user=self.user(self.tenant, "observer", "admin"),
            )
            observer = User.objects.get(username="qa-school-observer")
            observer.phone = "01000005678"
            observer.save(update_fields=["phone"])
            sent = self.confirm_alimtalk(preview.data["preview_token"], user=assistant)
            self.assertEqual(sent.status_code, 200, sent.data)
            self.assertEqual(sent.data["pending_count"], 1)
            self.assertEqual(self.confirm_alimtalk(preview.data["preview_token"], user=assistant).data, sent.data)
            dispatch.assert_called_once()
            self.assertEqual(outboxes.count(), 1)
            self.assertEqual(outboxes.get().payload["target_type"], "student")
            self.assertEqual(outboxes.get().origin_id, "2026:1:first")
            config.refresh_from_db()
            self.assertFalse(config.enabled)
            # A request upgraded after preview can no longer use the ordinary approved wording.
            disallowed = self.call(
                "manual-notification-preview", self.teacher, method="post", body={
                    "trigger": "school_report_request", "send_to": "student",
                    "context_source": {"type": "school_report_request", **TERM, "require_evidence": True,
                                       "student_ids": [self.student.id]},
                },
            )
            self.assertEqual(disallowed.status_code, 400)
            stale = self.preview_alimtalk()
            self.assertEqual(stale.status_code, 200)
            self.assertEqual(self.request_scores(self.student, term={**TERM, "require_evidence": True}).data["requested"], 1)
            self.assertEqual(self.confirm_alimtalk(stale.data["preview_token"]).status_code, 409)
            self.assertEqual(self.preview_alimtalk().status_code, 400)
            self.assertFalse(self.call("school-report-roster", self.teacher, query=TERM).data["results"][0]["can_request_alimtalk"])
            self.assertEqual(outboxes.count(), 1)

    @override_settings(
        SOLAPI_KAKAO_PF_ID="TEST-PF", SOLAPI_API_KEY="test-key",
        SOLAPI_API_SECRET="test-secret", SOLAPI_SENDER="01000000000",
    )
    def test_owner_report_card_button_uses_current_student_tenant_address(self):
        trigger = "school_report_request"
        # Match the registered provider fixture independently of the renderer.
        body = (
            "#{학생이름}님, #{학원명}에서 #{시험명} 성적표 제출을 요청했습니다.\n\n"
            "제출 방법\n"
            "① 아래 버튼을 눌러 학생 계정으로 로그인해 주세요.\n"
            "② 점수를 직접 입력하거나 성적표 파일을 첨부해 주세요."
        )
        configs = apps.get_model("messaging", "AutoSendConfig").objects
        outboxes = apps.get_model("messaging", "ScheduledNotification").objects.filter(trigger=trigger)
        template = apps.get_model("messaging", "MessageTemplate").objects.create(
            tenant=self.other, name="QA school report card", category="grades", subject="내신 성적표 제출 안내",
            body=body, is_system=True, solapi_status="APPROVED", solapi_template_id="QA-SCHOOL-BUTTON",
        )
        configs.create(tenant=self.other, trigger=trigger, template=template, enabled=False)
        self.tenant.domains.update_or_create(is_primary=True, defaults={"host": "old.example.test"})
        with override_settings(OWNER_TENANT_ID=self.other.id), patch(
            "apps.domains.messaging.scheduled.process_due_notifications"
        ) as dispatch:
            self.assertEqual(self.preview_alimtalk().status_code, 409)
            configs.create(tenant=self.tenant, trigger=trigger, enabled=False)
            self.assertEqual(self.preview_alimtalk(context={"성적표제출주소": "wrong.example.test"}).status_code, 400)
            stale = self.preview_alimtalk()
            self.assertEqual(stale.status_code, 200, stale.data)
            self.tenant.domains.filter(is_primary=True).update(host="school.example.test")
            self.assertEqual(self.confirm_alimtalk(stale.data["preview_token"]).status_code, 409)
            self.assertFalse(outboxes.exists())
            dispatch.assert_not_called()

            preview = self.preview_alimtalk()
            self.assertEqual(preview.status_code, 200, preview.data)
            recipient, = preview.data["recipients"]
            exam = "2026학년도 1학기 중간고사"
            address = f"school.example.test/student/submit/school-report?{urlencode(TERM)}"
            for value in (self.tenant.name, self.student.name, exam):
                self.assertIn(value, recipient["message_body"])
            self.assertNotIn("school.example.test", recipient["message_body"])
            for value in (exam, "성적표 제출하기", f"https://{address}"):
                self.assertIn(value, recipient["full_message_body"])

            token = preview.data["preview_token"]
            sent = self.confirm_alimtalk(token)
            self.assertEqual(sent.status_code, 200, sent.data)
            self.assertEqual(sent.data["pending_count"], 1)
            self.assertEqual(self.confirm_alimtalk(token).data, sent.data)
            dispatch.assert_called_once()
            payload = outboxes.get().payload
            self.assertEqual(payload["template_id"], template.solapi_template_id)
            self.assertEqual(payload["text"], recipient["message_body"])
            self.assertEqual((payload["target_type"], payload["target_id"]), ("student", self.student.id))
            self.assertCountEqual(payload["alimtalk_replacements"], [
                {"key": "학원명", "value": self.tenant.name}, {"key": "학생이름", "value": self.student.name},
                {"key": "시험명", "value": exam}, {"key": "성적표제출주소", "value": address},
            ])
            self.assertFalse(configs.filter(trigger=trigger, enabled=True).exists())
