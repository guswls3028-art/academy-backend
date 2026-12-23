from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.models import Tenant, TenantMembership
from apps.domains.enrollment.models import Enrollment, SessionEnrollment
from apps.domains.homework.models import HomeworkAssignment
from apps.domains.homework_results.models import Homework, HomeworkScore
from apps.domains.lectures.models import Lecture, Session
from apps.domains.students.models import Student


def bands(*values):
    return [{"min_percent": threshold, "label": label} for threshold, label in values]


LETTERS = bands((90, "A+"), (80, "A"), (70, "A−"), (0, "복습 1"))
STARS = bands((75, "★★★"), (0, "★☆☆"))


class HomeworkGradeScaleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(code="grade-scale", name="Scale")
        cls.staff = get_user_model().objects.create_user(username="teacher", tenant=cls.tenant, is_staff=True)
        TenantMembership.ensure_active(tenant=cls.tenant, user=cls.staff, role="admin")
        cls.lecture = Lecture.objects.create(tenant=cls.tenant, title="수학", name="수학", subject="MATH")
        cls.session = Session.objects.create(lecture=cls.lecture, order=1)
        cls.homework = Homework.objects.create(
            tenant=cls.tenant, session=cls.session, title="소수",
            meta={"default_max_score": 20, "due_date": "2026-12-21"},
        )
        cls.detail = f"/api/v1/homeworks/{cls.homework.pk}/"
        cls.url = cls.detail + "grade-scale/"
        cls.score = cls._mark(18)
        cls.user = cls.score.enrollment.student.user

    @classmethod
    def _mark(cls, value, *, status=None):
        number = Enrollment.objects.count() + 1
        user = get_user_model().objects.create_user(username=f"scale{number}", tenant=cls.tenant)
        TenantMembership.ensure_active(tenant=cls.tenant, user=user, role="student")
        student = Student.objects.create(
            tenant=cls.tenant, user=user, name=f"학생{number}",
            ps_number=f"GS{number}", omr_code=f"{number:08}",
        )
        enrollment = Enrollment.objects.create(
            tenant=cls.tenant, lecture=cls.lecture, student=student, status="ACTIVE",
        )
        SessionEnrollment.objects.create(tenant=cls.tenant, enrollment=enrollment, session=cls.session)
        HomeworkAssignment.objects.create(
            tenant=cls.tenant, enrollment=enrollment, session=cls.session, homework=cls.homework,
        )
        return HomeworkScore.objects.create(
            homework=cls.homework, session=cls.session, enrollment=enrollment, score=value,
            max_score=100, meta={"status": status} if status else None,
        )

    def _call(self, method="get", data=None, *, url=None, user=None, expected=200, **headers):
        path = url or self.url
        request = getattr(APIRequestFactory(), method)(path, data or {}, format="json", **headers)
        request.tenant = self.tenant
        force_authenticate(request, user=user or self.staff)
        match = resolve(path)
        response = match.func(request, **match.kwargs)
        self.assertEqual(response.status_code, expected, response.data)
        return response.data

    def _preview(self, scale=LETTERS):
        draft = {"scale": scale, "expected_version": self._call()["version"]}
        preview = self._call("post", draft)
        return {**draft, "preview_version": preview["preview_version"]}, preview

    def _student(self, user=None):
        return self._call(url="/api/v1/student/grades/", user=user or self.user)["homeworks"][0]

    def test_preview_apply_student_and_session_then_remove_without_regrading(self):
        baseline = list(HomeworkScore.objects.values())
        self.assertIsNone(self._call()["scale"])
        draft, preview = self._preview()
        self.assertEqual((preview["graded_count"], preview["changed_count"]), (1, 1))
        self.assertEqual(preview["examples"], [{"score": 18, "max_score": 20, "before": None, "after": "A+"}])
        self.assertIsNone(self._student()["grade_label"])
        settings = self._call("put", draft)
        self.assertEqual(settings, self._call())
        self.assertEqual(settings["scale"], LETTERS)
        detail = self._call(url=self.detail)
        self.assertEqual(detail["grade_scale"], LETTERS)
        self.assertNotIn("grade_scale", detail["meta"])
        self.assertEqual(detail["meta"]["due_date"], "2026-12-21")
        session = self._call(url=f"/api/v1/results/admin/sessions/{self.session.pk}/scores/")
        self.assertEqual(session["meta"]["homeworks"][0]["grade_scale"], LETTERS)
        self.assertEqual(session["rows"][0]["homeworks"][0]["grade_label"], "A+")
        student = self._student()
        self.assertEqual((student["grade_label"], student["grade_max_score"]), ("A+", 20))
        self.assertEqual(student["max_score"], 100)
        self.assertNotIn("grade_scale", student)
        self.assertFalse(student["passed"])
        draft, preview = self._preview(STARS)
        self.assertEqual(preview["examples"][0]["before"], "A+")
        self._call("put", draft)
        self.assertEqual(self._student()["grade_label"], "★★★")
        draft, preview = self._preview(None)
        self.assertIsNone(preview["examples"][0]["after"])
        self.assertIsNone(self._call("put", draft)["scale"])
        self.assertIsNone(self._student()["grade_max_score"])
        self.assertEqual(list(HomeworkScore.objects.values()), baseline)

    def test_admin_and_selected_parent_see_changes_on_new_marks_without_access_to_other_students(self):
        student = self.score.enrollment.student
        parent_user = get_user_model().objects.create_user(username="scale-parent", tenant=self.tenant)
        TenantMembership.ensure_active(tenant=self.tenant, user=parent_user, role="parent")
        student.parent = apps.get_model("parents", "Parent").objects.create(
            tenant=self.tenant, user=parent_user, name="Parent", phone="01033334444",
        )
        student.save(update_fields=["parent"])
        draft, _ = self._preview()
        self._call("put", draft)
        HomeworkScore.objects.filter(pk=self.score.pk).update(score=16)
        admin = self._call(url="/api/v1/results/admin/student-grades/", data={"student_id": student.pk})
        self.assertEqual(admin["homeworks"][0]["grade_label"], "A")
        parent = {"user": parent_user, "HTTP_X_STUDENT_ID": str(student.pk)}
        row = self._call(url="/api/v1/student/grades/", data={"scope": "rows"}, **parent)["homeworks"][0]
        self.assertEqual(row["grade_label"], "A")
        self.assertNotIn("grade_scale", row)
        self._call("put", draft, expected=403, **parent)
        other = self._mark(20)
        self._call(
            url="/api/v1/student/grades/", user=parent_user,
            HTTP_X_STUDENT_ID=str(other.enrollment.student_id), expected=403,
        )

    def test_boundaries_history_and_only_primary_numeric_marks_count(self):
        HomeworkScore.objects.create(
            homework=self.homework, session=self.session, enrollment=self.score.enrollment,
            score=0, max_score=20, attempt_index=2,
        )
        zero = self._mark(0)
        self._mark(17.999)
        historical = self._mark(14)
        HomeworkAssignment.objects.filter(enrollment=historical.enrollment).delete()
        self._mark(None, status="NOT_SUBMITTED")
        self._mark(None, status="VIDEO_MAKEUP")
        self._mark(None)
        draft, preview = self._preview()
        self.assertEqual(preview["graded_count"], 4)
        self.assertEqual([e["after"] for e in preview["examples"]], ["A+", "복습 1", "A", "A−"])
        self._call("put", draft)
        self.assertEqual(self._student(zero.enrollment.student.user)["grade_label"], "복습 1")
        self.assertEqual(self._student(historical.enrollment.student.user)["grade_label"], "A−")
        for _ in range(6):
            self._mark(20)
        self._mark(12)
        _, preview = self._preview(bands((90, "A+"), (0, "보완")))
        self.assertEqual((preview["graded_count"], preview["changed_count"]), (11, 4))
        self.assertEqual(len(preview["examples"]), 5)
        self.assertEqual([e["score"] for e in preview["examples"][:4]], [0, 17.999, 14, 12])

    def test_stale_grade_or_setting_or_switched_draft_requires_fresh_preview(self):
        draft, _ = self._preview()
        self._call("put", {**draft, "scale": STARS}, expected=409)
        self._call("put", {"expected_version": draft["expected_version"], "scale": LETTERS}, expected=400)
        HomeworkScore.objects.filter(pk=self.score.pk).update(score=16)
        self._call("put", draft, expected=409)
        self.assertIsNone(self._call()["scale"])
        updated, preview = self._preview()
        self.assertEqual(preview["examples"][0]["after"], "A")
        self._mark(0)
        self._call("put", updated, expected=409)
        last, _ = self._preview()
        self._call("put", last)
        self._call("put", updated, expected=409)
        self._call("post", updated, expected=409)
        self.assertEqual(self._call()["scale"], LETTERS)

    def test_configuration_is_local_and_generic_writes_cannot_replace_it(self):
        draft, _ = self._preview()
        self._call("put", draft)
        self._call("patch", {"meta": {"grade_scale": STARS}}, url=self.detail, expected=400)
        self._call("patch", {"meta": {"grade_scale": None}}, url=self.detail, expected=400)
        self._call("patch", {"meta": {"due_date": "2027-01-12"}}, url=self.detail)
        self.assertEqual(self._call()["scale"], LETTERS)
        self.assertEqual(self._call(url=self.detail)["max_score"], 20)
        self._call("post", url=self.detail + "save-as-template/")
        template = Homework.objects.get(homework_type="template")
        self.assertNotIn("grade_scale", template.meta)
        self._call(url=f"/api/v1/homeworks/{template.pk}/grade-scale/", expected=404)
        self._call("patch", {"meta": None}, url=self.detail)
        self.assertEqual(self._call()["scale"], LETTERS)

    def test_unavailable_tasks_permissions_and_foreign_collections(self):
        draft, _ = self._preview()
        for method in ("get", "post", "put"):
            self._call(method, draft if method != "get" else {}, user=self.user, expected=403)
        other = Tenant.objects.create(name="Other", code="other-scale")
        other_lecture = Lecture.objects.create(tenant=other, title="Other", name="Other", subject="MATH")
        foreign_session = Session.objects.create(lecture=other_lecture, order=1)
        for tenant, session in [(other, self.session), (self.tenant, foreign_session)]:
            hw = Homework.objects.create(tenant=tenant, session=session, title="Wrong tenant")
            self._call(url=f"/api/v1/homeworks/{hw.pk}/grade-scale/", expected=404)
        fresh = Homework.objects.create(tenant=self.tenant, session=self.session, title="Another")
        self._call("put", draft, url=f"/api/v1/homeworks/{fresh.pk}/grade-scale/", expected=409)
        Homework.objects.filter(pk=self.homework.pk).update(grading_mode="COMPLETION")
        self._call(expected=400)
        self._call("put", draft, expected=400)
        Homework.objects.filter(pk=self.homework.pk).update(meta={"removed_from_session_at": "2026-01-01"})
        self._call(expected=404)

    def test_invalid_scale_and_malformed_existing_metadata(self):
        version = self._call()["version"]
        for scale in [
            [], bands((0, "A")), bands((101, "A"), (0, "B")), bands((90, "A"), (1, "B")),
            bands((90, "A"), (90, "B"), (0, "C")), bands((5, "A"), (8, "B"), (0, "C")),
            bands((True, "A"), (0, "B")), bands(("90", "A"), (0, "B")), bands((70.0, "A"), (0, "B")),
            bands((10, "A"), (0, " A ")), bands((1, "A"), (0, "<img>")), bands((1, "A"), (0, 123)),
            bands((10, "★" * 11), (0, "☆")), bands((1, "A" * 13), (0, "B")),
            bands(*[(i, str(i)) for i in range(10, -1, -1)]),
        ]:
            with self.subTest(scale=scale):
                self._call("post", {"scale": scale, "expected_version": version}, expected=400)
        self.assertIsNone(self._call()["scale"])
        Homework.objects.filter(pk=self.homework.pk).update(meta={"grade_scale": [{"bad": True}]})
        self.assertIsNone(self._student()["grade_label"])
